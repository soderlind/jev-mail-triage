from __future__ import annotations

import logging
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field, replace
from typing import Protocol

from .classifier import JevAssessor
from .config import Config
from .errors import (
    ConfigurationError,
    InputTooLargeError,
    PermanentMessageError,
    RetryableError,
    TriageError,
)
from .gate import (
    CORRECTION_WEIGHT,
    JEV_CLEAN_MAX_SCORE,
    USER_RESTORED,
    LocalGate,
    address_hash,
    replaces_jev,
    verdict_assessment,
)
from .imap_client import FetchedMessage
from .message import prepare_message, recipient_addresses
from .models import (
    Assessment,
    Decision,
    LocalLabel,
    LocalVerdict,
    MailItem,
    Outcome,
    PreparedMessage,
)
from .policy import decide
from .state import StateStore

logger = logging.getLogger("jev_mail_triage")


class MailboxSession(Protocol):
    capabilities: frozenset[str]

    def list_mailboxes(self) -> list[str]: ...

    def resolve_mailbox(self, configured_name: str) -> str: ...

    def select(self, mailbox: str, *, readonly: bool = True) -> tuple[int, int]: ...

    def search_uids(self, start_uid: int | None = None) -> list[int]: ...

    def search_unseen_uids(self) -> list[int]: ...

    def fetch_uid(self, uid: int) -> FetchedMessage | None: ...

    def ensure_review_folder(self, folder: str) -> None: ...

    def ensure_movable_source(self, mailbox: str) -> None: ...

    def move_uid(self, uid: int, target_folder: str) -> int | None: ...

    def copy_uid(self, uid: int, target_folder: str) -> int: ...

    def delete_uid_and_expunge(self, uid: int) -> None: ...

    def new_matching_messages(
        self,
        folder: str,
        baseline: str,
        expected_fingerprint: str,
        *,
        max_input_bytes: int,
    ) -> list[tuple[int, FetchedMessage]]: ...


@dataclass(frozen=True)
class CycleResult:
    baseline: str
    discovered: int
    assessed: int
    moved: int
    attention: int


@dataclass
class TrainingResult:
    spam: int = 0
    ham: int = 0
    corrections: int = 0
    correspondents: int = 0
    skipped: int = 0
    missing_folders: list[str] = field(default_factory=list)
    interrupted: bool = False


LAST_TRAINED_KEY = "last_trained_at"
MIN_SHORTENED_INPUT_BYTES = 4096


def run_cycle(
    config: Config,
    store: StateStore,
    mailbox: MailboxSession,
    assessor: JevAssessor,
    *,
    force_dry_run: bool = False,
    gate: LocalGate | None = None,
    stop: Callable[[], bool] | None = None,
) -> CycleResult:
    """Run one triage cycle. ``stop`` is checked between messages, never mid-move."""
    should_stop = stop or (lambda: False)
    bridge = config.bridge
    inbox = mailbox.resolve_mailbox(bridge.mailbox)
    uid_validity, uid_next = mailbox.select(inbox, readonly=True)
    baseline_result = store.synchronize_mailbox(bridge.account_id, inbox, uid_validity, uid_next)
    if baseline_result != "steady":
        logger.info(
            "Mailbox baseline established (%s); existing messages left untouched.", baseline_result
        )
        return CycleResult(baseline_result, 0, 0, 0, 0)

    move_enabled = config.policy.move_enabled and not force_dry_run
    if move_enabled:
        _prepare_moves(config, mailbox, inbox)

    before_attention = store.counts(bridge.account_id, inbox).get("needs_attention", 0)
    moved_before = store.counts(bridge.account_id, inbox).get("moved", 0)

    for item in store.moving_items(bridge.account_id, inbox, uid_validity, 20):
        if should_stop():
            break
        _recover_move(config, store, mailbox, item, move_enabled=move_enabled)

    cursor = store.cursor(bridge.account_id, inbox)
    new_uids = [uid for uid in mailbox.search_uids(cursor + 1) if uid > cursor]
    discovered = store.discover(
        bridge.account_id, inbox, uid_validity, new_uids[: config.service.batch_size]
    )
    processed = 0
    for item in store.due_items(bridge.account_id, inbox, uid_validity, config.service.batch_size):
        if processed >= config.service.batch_size or should_stop():
            break
        _process_item(config, store, mailbox, assessor, item, move_enabled=move_enabled, gate=gate)
        processed += 1

    if move_enabled and processed < config.service.batch_size and not should_stop():
        for item in store.assessed_candidates(
            bridge.account_id,
            inbox,
            uid_validity,
            config.policy.spam_threshold,
            config.policy.scam_threshold,
            config.service.batch_size - processed,
        ):
            if should_stop():
                break
            _apply_assessed(config, store, mailbox, item)
            processed += 1

    counts = store.counts(bridge.account_id, inbox)
    return CycleResult(
        baseline=baseline_result,
        discovered=discovered,
        assessed=processed,
        moved=max(0, counts.get("moved", 0) - moved_before),
        attention=max(0, counts.get("needs_attention", 0) - before_attention),
    )


def run_backfill(
    config: Config,
    store: StateStore,
    mailbox: MailboxSession,
    assessor: JevAssessor,
    limit: int,
    *,
    force_dry_run: bool = False,
    gate: LocalGate | None = None,
) -> CycleResult:
    if not 1 <= limit <= 1000:
        raise ConfigurationError("Backfill limit must be between 1 and 1000.")
    bridge = config.bridge
    inbox = mailbox.resolve_mailbox(bridge.mailbox)
    uid_validity, uid_next = mailbox.select(inbox, readonly=True)
    baseline_result = store.synchronize_mailbox(bridge.account_id, inbox, uid_validity, uid_next)
    move_enabled = config.policy.move_enabled and not force_dry_run
    if move_enabled:
        _prepare_moves(config, mailbox, inbox)
    all_uids = mailbox.search_uids()
    selected = sorted((uid for uid in all_uids if uid < uid_next), reverse=True)[:limit]
    discovered = store.discover(bridge.account_id, inbox, uid_validity, selected)
    assessed = 0
    for item in store.due_items(bridge.account_id, inbox, uid_validity, limit):
        _process_item(config, store, mailbox, assessor, item, move_enabled=move_enabled, gate=gate)
        assessed += 1
    if move_enabled:
        remaining = max(0, limit - assessed)
        for item in store.assessed_candidates(
            bridge.account_id,
            inbox,
            uid_validity,
            config.policy.spam_threshold,
            config.policy.scam_threshold,
            remaining,
        ):
            _apply_assessed(config, store, mailbox, item)
            assessed += 1
    counts = store.counts(bridge.account_id, inbox)
    return CycleResult(
        baseline=baseline_result,
        discovered=discovered,
        assessed=assessed,
        moved=counts.get("moved", 0),
        attention=counts.get("needs_attention", 0),
    )


def run_apply(
    config: Config, store: StateStore, mailbox: MailboxSession, limit: int
) -> CycleResult:
    """Move stored move decisions to the review folder without new TypeSafe calls."""
    if not 1 <= limit <= 1000:
        raise ConfigurationError("Apply limit must be between 1 and 1000.")
    if not config.policy.move_enabled:
        raise ConfigurationError("apply moves mail; set move_enabled = true first.")
    bridge = config.bridge
    inbox = mailbox.resolve_mailbox(bridge.mailbox)
    uid_validity, uid_next = mailbox.select(inbox, readonly=True)
    baseline_result = store.synchronize_mailbox(bridge.account_id, inbox, uid_validity, uid_next)
    if baseline_result != "steady":
        return CycleResult(baseline_result, 0, 0, 0, 0)
    _prepare_moves(config, mailbox, inbox)

    before = store.counts(bridge.account_id, inbox)
    recovering = store.moving_items(bridge.account_id, inbox, uid_validity, min(20, limit))
    for item in recovering:
        _recover_move(config, store, mailbox, item, move_enabled=True)
    applied = 0
    remaining = limit - len(recovering)
    candidates = (
        store.assessed_candidates(
            bridge.account_id,
            inbox,
            uid_validity,
            config.policy.spam_threshold,
            config.policy.scam_threshold,
            remaining,
        )
        if remaining > 0
        else []
    )
    for item in candidates:
        _apply_assessed(config, store, mailbox, item)
        applied += 1
    after = store.counts(bridge.account_id, inbox)
    return CycleResult(
        baseline=baseline_result,
        discovered=0,
        assessed=applied,
        moved=max(0, after.get("moved", 0) - before.get("moved", 0)),
        attention=max(0, after.get("needs_attention", 0) - before.get("needs_attention", 0)),
    )


def run_skip_backlog(config: Config, store: StateStore, mailbox: MailboxSession) -> int:
    """Mark every Inbox message not yet discovered as seen; return how many were skipped."""
    bridge = config.bridge
    inbox = mailbox.resolve_mailbox(bridge.mailbox)
    uid_validity, uid_next = mailbox.select(inbox, readonly=True)
    if store.synchronize_mailbox(bridge.account_id, inbox, uid_validity, uid_next) != "steady":
        return 0
    cursor = store.cursor(bridge.account_id, inbox)
    skipped = [uid for uid in mailbox.search_uids(cursor + 1) if uid > cursor]
    retired = store.skip_backlog(
        bridge.account_id, inbox, uid_validity, max(skipped, default=cursor)
    )
    return len(skipped) + retired


def queue_rescan(config: Config, store: StateStore, mailbox: MailboxSession, limit: int) -> int:
    """Re-queue up to ``limit`` unread Inbox messages, newest first. Read-only on the mailbox.

    Unread mail newer than the cursor is left for the normal cycle to discover.
    """
    return len(_queue_unread(config, store, mailbox, limit)[2])


def _queue_unread(
    config: Config,
    store: StateStore,
    mailbox: MailboxSession,
    limit: int,
    *,
    include_new: bool = False,
) -> tuple[str, int, list[int]]:
    if not 1 <= limit <= 1000:
        raise ConfigurationError("Rescan limit must be between 1 and 1000.")
    bridge = config.bridge
    inbox = mailbox.resolve_mailbox(bridge.mailbox)
    uid_validity, uid_next = mailbox.select(inbox, readonly=True)
    store.synchronize_mailbox(bridge.account_id, inbox, uid_validity, uid_next)
    cursor = store.cursor(bridge.account_id, inbox)
    unread = sorted(
        (uid for uid in mailbox.search_unseen_uids() if include_new or uid <= cursor),
        reverse=True,
    )
    queued = store.requeue_for_rescan(bridge.account_id, inbox, uid_validity, unread[:limit])
    return inbox, uid_validity, queued


def run_rescan(
    config: Config,
    store: StateStore,
    mailbox: MailboxSession,
    assessor: JevAssessor,
    limit: int,
    *,
    force_dry_run: bool = False,
    gate: LocalGate | None = None,
) -> CycleResult:
    """Assess unread Inbox messages again, ignoring stored scores; moves follow the policy."""
    inbox, uid_validity, queued_uids = _queue_unread(
        config, store, mailbox, limit, include_new=True
    )
    account = config.bridge.account_id
    move_enabled = config.policy.move_enabled and not force_dry_run
    if move_enabled:
        _prepare_moves(config, mailbox, inbox)
    before = store.counts(account, inbox)
    assessed = 0
    for uid in sorted(queued_uids, reverse=True):
        item = store.get_item(account, inbox, uid_validity, uid)
        if item is None:
            continue
        _process_item(config, store, mailbox, assessor, item, move_enabled=move_enabled, gate=gate)
        assessed += 1
    after = store.counts(account, inbox)
    return CycleResult(
        baseline="steady",
        discovered=len(queued_uids),
        assessed=assessed,
        moved=max(0, after.get("moved", 0) - before.get("moved", 0)),
        attention=max(0, after.get("needs_attention", 0) - before.get("needs_attention", 0)),
    )


def _process_item(
    config: Config,
    store: StateStore,
    mailbox: MailboxSession,
    assessor: JevAssessor,
    item: MailItem,
    *,
    move_enabled: bool,
    gate: LocalGate | None = None,
) -> None:
    current = store.get_item(item.account_id, item.mailbox, item.uid_validity, item.uid)
    if current is None:
        return
    if current.spam_score is not None and current.scam_score is not None:
        if move_enabled:
            _apply_assessed(config, store, mailbox, current)
        else:
            store.restore_assessed(current)
        return

    attempts = store.start_attempt(current)
    try:
        fetched = mailbox.fetch_uid(current.uid)
        if fetched is None:
            store.mark_needs_attention(current, "source_message_missing")
            return
        prepared = _prepare(config, fetched)
        verdict = _local_verdict(store, gate, current, prepared)
        use_local = replaces_jev(verdict, config.gate)
        # ``assessed`` may be a shortened copy; ``prepared`` keeps the message identity.
        assessed = prepared
        if use_local:
            assessment = verdict_assessment(verdict)
        else:
            assessed, assessment = _assess_within_limit(
                config, assessor, fetched, prepared, uid=current.uid
            )
        decision = decide(assessed, assessment, config.policy)
        store.record_assessment(
            current,
            message_id=prepared.message_id,
            fingerprint=prepared.fingerprint,
            assessment=assessment,
            decision=decision,
            truncated=assessed.truncated,
            local_verdict=verdict,
        )
        if gate is not None:
            _learn_after_assessment(
                config, gate, prepared, assessment, decision, verdict, used_local=use_local
            )
        if move_enabled:
            updated = store.get_item(
                current.account_id, current.mailbox, current.uid_validity, current.uid
            )
            if updated is not None:
                _apply_assessed(config, store, mailbox, updated)
    except PermanentMessageError:
        store.mark_needs_attention(current, "malformed_message")
    except InputTooLargeError:
        store.mark_needs_attention(current, "input_too_large")
        logger.warning("Message UID %s is too large for the model, even shortened.", current.uid)
    except RetryableError as exc:
        _record_retry(config, store, current, attempts, exc)
    except TriageError:
        store.mark_needs_attention(current, "message_processing_error")


def _local_verdict(
    store: StateStore, gate: LocalGate | None, item: MailItem, prepared: PreparedMessage
) -> LocalVerdict | None:
    # A message the service moved earlier is back in the monitored mailbox: the user
    # restored it. Re-assessing it would move it straight back again. This applies
    # even when the gate is off.
    if store.was_moved(item.account_id, prepared.fingerprint):
        return LocalVerdict(LocalLabel.CLEAN, USER_RESTORED)
    return gate.evaluate(prepared) if gate is not None else None


def _learn_after_assessment(
    config: Config,
    gate: LocalGate,
    prepared: PreparedMessage,
    assessment: Assessment,
    decision: Decision,
    verdict: LocalVerdict | None,
    *,
    used_local: bool,
) -> None:
    if verdict is not None and verdict.reason == USER_RESTORED:
        gate.learn(prepared, LocalLabel.CLEAN, weight=CORRECTION_WEIGHT, source=USER_RESTORED)
        return
    # Local verdicts are never fed back as training data, to avoid self-reinforcement.
    if used_local or not config.gate.learn_from_jev or prepared.truncated:
        return
    if decision.outcome == Outcome.MOVE:
        gate.learn(prepared, LocalLabel.SPAM, weight=1.0, source="jev")
    elif max(assessment.spam_score, assessment.scam_score) <= JEV_CLEAN_MAX_SCORE:
        gate.learn(prepared, LocalLabel.CLEAN, weight=1.0, source="jev")


def run_training(
    config: Config,
    store: StateStore,
    mailbox: MailboxSession,
    gate: LocalGate,
    limit: int,
    *,
    stop: Callable[[], bool] | None = None,
) -> TrainingResult:
    """Learn from the user's own folders. Read-only: folders are selected with EXAMINE.

    ``stop`` is checked after each message, before the next is fetched. An interrupted
    run leaves the training time unchanged, so the next run continues where it stopped.
    """
    should_stop = stop or (lambda: False)
    if not 1 <= limit <= 5000:
        raise ConfigurationError("Training limit must be between 1 and 5000.")
    account = config.bridge.account_id
    available = set(mailbox.list_mailboxes())
    result = TrainingResult()
    sources = [(LocalLabel.SPAM, folder) for folder in config.gate.spam_folders]
    sources += [(LocalLabel.CLEAN, folder) for folder in config.gate.ham_folders]
    for label, folder in sources:
        if folder not in available:
            result.missing_folders.append(folder)
            continue
        for uid_validity, uid, fetched in _unseen_messages(store, mailbox, account, folder, limit):
            try:
                prepared = _prepare(config, fetched)
            except PermanentMessageError:
                result.skipped += 1
            else:
                previous = store.latest_decision(account, prepared.fingerprint)
                corrected = (label == LocalLabel.SPAM and previous == Outcome.LEAVE.value) or (
                    label == LocalLabel.CLEAN and previous == Outcome.MOVE.value
                )
                outcome = gate.learn(
                    prepared,
                    label,
                    weight=CORRECTION_WEIGHT if corrected else 1.0,
                    source="correction" if corrected else "folder",
                )
                if corrected or outcome == "relabelled":
                    result.corrections += 1
                if label == LocalLabel.SPAM:
                    result.spam += 1
                else:
                    result.ham += 1
            store.mark_training_seen(account, folder, uid_validity, uid)
            if should_stop():
                result.interrupted = True
                return result
    for folder in config.gate.sent_folders:
        if folder not in available:
            result.missing_folders.append(folder)
            continue
        for uid_validity, uid, fetched in _unseen_messages(store, mailbox, account, folder, limit):
            try:
                addresses = recipient_addresses(fetched.raw)
            except PermanentMessageError:
                result.skipped += 1
            else:
                result.correspondents += store.add_correspondents(
                    address_hash(address) for address in addresses
                )
            store.mark_training_seen(account, folder, uid_validity, uid)
            if should_stop():
                result.interrupted = True
                return result
    store.set_gate_meta(LAST_TRAINED_KEY, time.time())
    return result


def training_due(config: Config, store: StateStore, now: float | None = None) -> bool:
    if not config.gate.enabled or config.gate.train_interval_seconds == 0:
        return False
    last = store.gate_meta(LAST_TRAINED_KEY)
    current = time.time() if now is None else now
    return last is None or current - last >= config.gate.train_interval_seconds


def _unseen_messages(
    store: StateStore, mailbox: MailboxSession, account: str, folder: str, limit: int
) -> Iterator[tuple[int, int, FetchedMessage]]:
    uid_validity, _ = mailbox.select(folder, readonly=True)
    newest_first = sorted(mailbox.search_uids(), reverse=True)
    for uid in store.unseen_training_uids(account, folder, uid_validity, newest_first)[:limit]:
        fetched = mailbox.fetch_uid(uid)
        if fetched is None:
            store.mark_training_seen(account, folder, uid_validity, uid)
            continue
        yield uid_validity, uid, fetched


def _apply_assessed(
    config: Config, store: StateStore, mailbox: MailboxSession, item: MailItem
) -> None:
    if item.fingerprint is None or item.spam_score is None or item.scam_score is None:
        return
    attempts = store.start_attempt(item)
    try:
        # Earlier moves or recoveries may have left another folder selected.
        source_validity, _ = mailbox.select(item.mailbox, readonly=True)
        if source_validity != item.uid_validity:
            store.mark_needs_attention(item, "uidvalidity_changed_before_recheck")
            return
        fetched = mailbox.fetch_uid(item.uid)
        if fetched is None:
            _reconcile_missing_source(config, store, mailbox, item)
            return
        prepared = _prepare(config, fetched)
        if prepared.fingerprint != item.fingerprint:
            store.mark_needs_attention(item, "message_fingerprint_changed")
            return
        assessment = Assessment(
            spam_score=item.spam_score,
            scam_score=item.scam_score,
            model_version=item.model_version or config.policy.model,
            policy_version=item.policy_version or "unknown",
        )
        # A score from shortened input never justifies a move.
        checked = replace(prepared, truncated=True) if item.truncated else prepared
        if decide(checked, assessment, config.policy).outcome.value != "move":
            store.restore_assessed(item)
            return
        _move_with_recovery(config, store, mailbox, item, prepared)
    except PermanentMessageError:
        store.mark_needs_attention(item, "malformed_message_during_recheck")
    except RetryableError as exc:
        _record_retry(config, store, item, attempts, exc)
    except TriageError:
        store.mark_needs_attention(item, "unsafe_or_failed_movement")


def _prepare_moves(config: Config, mailbox: MailboxSession, source: str) -> None:
    mailbox.ensure_movable_source(source)
    mailbox.ensure_review_folder(config.policy.review_folder)


def _move_with_recovery(
    config: Config,
    store: StateStore,
    mailbox: MailboxSession,
    item: MailItem,
    prepared: PreparedMessage,
) -> None:
    if "MOVE" not in mailbox.capabilities and "UIDPLUS" not in mailbox.capabilities:
        store.mark_needs_attention(item, "safe_move_capability_unavailable")
        return
    folder = config.policy.review_folder
    target_validity, target_uid_next = mailbox.select(folder, readonly=True)
    baseline = f"{target_validity}:{target_uid_next}"
    is_uid_move = "MOVE" in mailbox.capabilities
    phase = "move_intent" if is_uid_move else "copy_intent"
    if item.status == "moving":
        store.begin_move(item, phase=phase, destination_before=baseline)
        began = True
    else:
        began = store.claim_assessed_move(item, phase=phase, destination_before=baseline)
    if not began:
        return
    inbox_validity, _ = mailbox.select(item.mailbox, readonly=False)
    if inbox_validity != item.uid_validity:
        store.mark_needs_attention(item, "uidvalidity_changed_before_move", ambiguous_action=True)
        return
    current = mailbox.fetch_uid(item.uid)
    if current is None:
        store.mark_needs_attention(item, "source_missing_before_move", ambiguous_action=True)
        return
    if _prepare(config, current).fingerprint != item.fingerprint:
        store.mark_needs_attention(item, "message_changed_before_move", ambiguous_action=True)
        return
    if is_uid_move:
        mailbox.move_uid(item.uid, folder)
        store.mark_moved(item)
        return

    destination_uid = mailbox.copy_uid(item.uid, folder)
    store.set_action_phase(item, "copied", destination_uid)
    mailbox.select(folder, readonly=True)
    copied = mailbox.fetch_uid(destination_uid)
    if copied is None or _prepare(config, copied).fingerprint != item.fingerprint:
        store.mark_needs_attention(
            item, "copied_message_verification_failed", ambiguous_action=True
        )
        return
    inbox_validity, _ = mailbox.select(item.mailbox, readonly=False)
    if inbox_validity != item.uid_validity:
        store.mark_needs_attention(
            item, "uidvalidity_changed_before_expunge", ambiguous_action=True
        )
        return
    mailbox.delete_uid_and_expunge(item.uid)
    store.mark_moved(item)


def _recover_move(
    config: Config,
    store: StateStore,
    mailbox: MailboxSession,
    item: MailItem,
    *,
    move_enabled: bool,
) -> None:
    if item.fingerprint is None or item.action_phase is None:
        store.mark_needs_attention(item, "incomplete_move_journal", ambiguous_action=True)
        return
    attempts = store.start_attempt(item)
    try:
        source_validity, _ = mailbox.select(item.mailbox, readonly=True)
        if source_validity != item.uid_validity:
            store.mark_needs_attention(
                item, "uidvalidity_changed_during_recovery", ambiguous_action=True
            )
            return
        source = mailbox.fetch_uid(item.uid)
        if item.action_phase == "copied":
            if item.destination_uid is None:
                store.mark_needs_attention(item, "copy_mapping_missing", ambiguous_action=True)
                return
            mailbox.select(config.policy.review_folder, readonly=True)
            destination = mailbox.fetch_uid(item.destination_uid)
            if destination is None or _prepare(config, destination).fingerprint != item.fingerprint:
                store.mark_needs_attention(item, "copied_message_not_found", ambiguous_action=True)
                return
            if source is None:
                store.mark_moved(item)
                return
            if _prepare(config, source).fingerprint != item.fingerprint:
                store.mark_needs_attention(item, "source_changed_after_copy", ambiguous_action=True)
                return
            if not move_enabled:
                store.mark_needs_attention(
                    item, "copy_requires_manual_completion", ambiguous_action=True
                )
                return
            inbox_validity, _ = mailbox.select(item.mailbox, readonly=False)
            if inbox_validity != item.uid_validity:
                store.mark_needs_attention(
                    item, "uidvalidity_changed_before_recovery_expunge", ambiguous_action=True
                )
                return
            mailbox.delete_uid_and_expunge(item.uid)
            store.mark_moved(item)
            return

        if source is None:
            if item.destination_before is None:
                store.mark_needs_attention(
                    item, "move_destination_baseline_missing", ambiguous_action=True
                )
                return
            matches = mailbox.new_matching_messages(
                config.policy.review_folder,
                item.destination_before,
                item.fingerprint,
                max_input_bytes=config.policy.max_input_bytes,
            )
            if len(matches) == 1:
                store.mark_moved(item)
            else:
                store.mark_needs_attention(item, "move_outcome_ambiguous", ambiguous_action=True)
            return

        if _prepare(config, source).fingerprint != item.fingerprint:
            store.mark_needs_attention(
                item, "source_changed_during_recovery", ambiguous_action=True
            )
            return
        if item.action_phase == "copy_intent":
            if item.destination_before is None:
                store.mark_needs_attention(
                    item, "copy_destination_baseline_missing", ambiguous_action=True
                )
                return
            matches = mailbox.new_matching_messages(
                config.policy.review_folder,
                item.destination_before,
                item.fingerprint,
                max_input_bytes=config.policy.max_input_bytes,
            )
            if matches:
                store.mark_needs_attention(item, "copy_outcome_ambiguous", ambiguous_action=True)
                return
        if not move_enabled:
            store.restore_assessed(item)
            return
        prepared = _prepare(config, source)
        _move_with_recovery(config, store, mailbox, item, prepared)
    except RetryableError as exc:
        _record_retry(config, store, item, attempts, exc)
    except PermanentMessageError:
        store.mark_needs_attention(item, "move_recovery_failed", ambiguous_action=True)
    except TriageError:
        store.mark_needs_attention(item, "move_recovery_unsafe", ambiguous_action=True)


def _reconcile_missing_source(
    config: Config, store: StateStore, mailbox: MailboxSession, item: MailItem
) -> None:
    if item.destination_before is None or item.fingerprint is None:
        store.mark_needs_attention(item, "source_missing_unreconciled", ambiguous_action=True)
        return
    matches = mailbox.new_matching_messages(
        config.policy.review_folder,
        item.destination_before,
        item.fingerprint,
        max_input_bytes=config.policy.max_input_bytes,
    )
    if len(matches) == 1:
        store.mark_moved(item)
    else:
        store.mark_needs_attention(item, "source_missing_unreconciled", ambiguous_action=True)


def _assess_within_limit(
    config: Config,
    assessor: JevAssessor,
    fetched: FetchedMessage,
    prepared: PreparedMessage,
    *,
    uid: int,
) -> tuple[PreparedMessage, Assessment]:
    """Halve the input until the model accepts it; shortened input is never moved."""
    budget = config.policy.max_input_bytes
    while True:
        try:
            return prepared, assessor.assess(prepared)
        except InputTooLargeError:
            budget = min(budget, prepared.input_bytes) // 2
            if budget < MIN_SHORTENED_INPUT_BYTES:
                raise
            logger.info(
                "Message UID %s is too long for the model (%d bytes); retrying with %d bytes.",
                uid,
                prepared.input_bytes,
                budget,
            )
            prepared = _prepare(config, fetched, max_input_bytes=budget)


def _prepare(
    config: Config, fetched: FetchedMessage, *, max_input_bytes: int | None = None
) -> PreparedMessage:
    return prepare_message(
        fetched.raw,
        max_input_bytes=max_input_bytes or config.policy.max_input_bytes,
        trusted_authserv_id=config.policy.trusted_authserv_id,
        raw_truncated=fetched.truncated,
    )


def _record_retry(
    config: Config, store: StateStore, item: MailItem, attempts: int, exc: RetryableError
) -> None:
    delay = min(5 * (2 ** max(0, attempts - 1)), config.service.backoff_max_seconds)
    current = store.get_item(item.account_id, item.mailbox, item.uid_validity, item.uid)
    if current is not None and current.status == "moving":
        if attempts >= config.service.max_attempts:
            store.mark_needs_attention(item, "attempt_limit_reached", ambiguous_action=True)
            logger.warning("Move for UID %s needs attention after bounded retries.", item.uid)
            return
        store.schedule_move_retry(item, delay)
        logger.warning(
            "Move for UID %s deferred after %s (%s/%s attempts).",
            item.uid,
            type(exc).__name__,
            attempts,
            config.service.max_attempts,
        )
        return
    if attempts >= config.service.max_attempts:
        store.mark_needs_attention(item, "attempt_limit_reached")
        logger.warning("Message UID %s needs attention after bounded retries.", item.uid)
        return
    store.schedule_retry(item, attempts, delay)
    logger.warning(
        "Message UID %s deferred after %s (%s/%s attempts).",
        item.uid,
        type(exc).__name__,
        attempts,
        config.service.max_attempts,
    )
