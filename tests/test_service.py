import logging
from dataclasses import replace
from pathlib import Path

import pytest

from jev_mail_triage.config import BridgeConfig, Config, GateConfig, PolicyConfig, ServiceConfig
from jev_mail_triage.errors import ConfigurationError, InputTooLargeError
from jev_mail_triage.gate import LocalGate
from jev_mail_triage.imap_client import FetchedMessage
from jev_mail_triage.message import prepare_message
from jev_mail_triage.models import (
    Assessment,
    Decision,
    LocalLabel,
    LocalVerdict,
    MailItem,
    Outcome,
    PreparedMessage,
)
from jev_mail_triage.service import (
    _apply_assessed,
    run_apply,
    run_cycle,
    run_rescan,
    run_skip_backlog,
    run_training,
    training_due,
)
from jev_mail_triage.state import StateStore

MESSAGE = (
    b"From: offer@bulk.example.test\r\n"
    b"Subject: Unrequested offer\r\n"
    b"Message-ID: <synthetic@example.test>\r\n"
    b"Content-Type: text/plain; charset=utf-8\r\n\r\n"
    b"Claim the unexpected reward."
)


def _config(path: Path, *, moves: bool, gate: GateConfig | None = None) -> Config:
    return Config(
        bridge=BridgeConfig(
            account_id="test",
            host="127.0.0.1",
            port=1143,
            security_mode="starttls",
            username="synthetic",
            mailbox="INBOX",
            tls_ca_file=None,
        ),
        policy=PolicyConfig(
            move_enabled=moves,
            spam_threshold=0.98,
            scam_threshold=0.95,
            max_input_bytes=4096,
            review_folder="Jev Review",
            trusted_authserv_id=None,
            allowlist=(),
            model="jev-latest",
        ),
        service=ServiceConfig(
            poll_interval_seconds=60,
            batch_size=20,
            max_attempts=5,
            backoff_max_seconds=300,
        ),
        database_path=path,
        gate=gate or GateConfig(),
    )


class _FakeAssessor:
    def assess(self, prepared: object) -> Assessment:
        return Assessment(0.99, 0.1, "jev-latest", "email-v1")


class _FakeMailbox:
    def __init__(self, capabilities: frozenset[str]) -> None:
        self.capabilities = capabilities
        self.boxes: dict[str, dict[int, tuple[bytes, bool]]] = {"INBOX": {}}
        self.selected = "INBOX"
        self.readonly = True
        self.validity = {"INBOX": 77}

    def resolve_mailbox(self, configured_name: str) -> str:
        return "INBOX"

    def list_mailboxes(self) -> list[str]:
        return sorted(self.boxes)

    def select(self, mailbox: str, *, readonly: bool = True) -> tuple[int, int]:
        self.selected = mailbox
        self.readonly = readonly
        return self.validity.setdefault(mailbox, 1), max(self.boxes.get(mailbox, {}), default=0) + 1

    def search_uids(self, start_uid: int | None = None) -> list[int]:
        uids = sorted(self.boxes.get(self.selected, {}))
        return uids if start_uid is None else [uid for uid in uids if uid >= start_uid]

    def search_unseen_uids(self) -> list[int]:
        return sorted(
            uid for uid, (_, read) in self.boxes.get(self.selected, {}).items() if not read
        )

    def fetch_uid(self, uid: int) -> FetchedMessage | None:
        entry = self.boxes.get(self.selected, {}).get(uid)
        return FetchedMessage(entry[0], False) if entry else None

    def ensure_review_folder(self, folder: str) -> None:
        self.boxes.setdefault(folder, {})
        self.validity.setdefault(folder, 88)

    def ensure_movable_source(self, mailbox: str) -> None:
        pass

    def move_uid(self, uid: int, target_folder: str) -> int | None:
        assert not self.readonly
        message = self.boxes[self.selected].pop(uid)
        target = self.boxes.setdefault(target_folder, {})
        new_uid = max(target, default=0) + 1
        target[new_uid] = message
        return new_uid

    def copy_uid(self, uid: int, target_folder: str) -> int:
        assert not self.readonly
        message = self.boxes[self.selected][uid]
        target = self.boxes.setdefault(target_folder, {})
        new_uid = max(target, default=0) + 1
        target[new_uid] = message
        return new_uid

    def delete_uid_and_expunge(self, uid: int) -> None:
        assert not self.readonly
        del self.boxes[self.selected][uid]

    def new_matching_messages(
        self,
        folder: str,
        baseline: str,
        expected_fingerprint: str,
        *,
        max_input_bytes: int,
    ) -> list[tuple[int, FetchedMessage]]:
        from jev_mail_triage.message import prepare_message

        validity_text, uid_next_text = baseline.split(":")
        if int(validity_text) != self.validity[folder]:
            return []
        matches = []
        for uid, (raw, _) in self.boxes.get(folder, {}).items():
            if uid < int(uid_next_text):
                continue
            fetched = FetchedMessage(raw, False)
            prepared = prepare_message(raw, max_input_bytes=max_input_bytes)
            if prepared.fingerprint == expected_fingerprint:
                matches.append((uid, fetched))
        return matches


def _add_message(mailbox: _FakeMailbox, uid: int, *, read: bool = False) -> None:
    mailbox.boxes["INBOX"][uid] = (MESSAGE, read)


def test_poll_baselines_existing_mail_then_dry_run_preserves_flags_and_location(
    tmp_path: Path,
) -> None:
    config = _config(tmp_path / "state.sqlite3", moves=False)
    store = StateStore(config.database_path)
    mailbox = _FakeMailbox(frozenset({"MOVE"}))
    _add_message(mailbox, 1, read=True)
    first = run_cycle(config, store, mailbox, _FakeAssessor())
    assert first.baseline == "baseline"
    assert first.assessed == 0

    _add_message(mailbox, 2, read=False)
    result = run_cycle(config, store, mailbox, _FakeAssessor())
    assert result.discovered == 1
    assert result.assessed == 1
    assert result.moved == 0
    assert 2 in mailbox.boxes["INBOX"]
    assert mailbox.boxes["INBOX"][2][1] is False
    assessed = store.get_item("test", "INBOX", 77, 2)
    assert assessed is not None
    assert assessed.status == "assessed"


def test_restart_reconciles_completed_uid_move_without_repeating_it(
    tmp_path: Path,
) -> None:
    config = _config(tmp_path / "state.sqlite3", moves=True)
    store = StateStore(config.database_path)
    mailbox = _FakeMailbox(frozenset({"MOVE"}))
    mailbox.ensure_review_folder("Jev Review")
    run_cycle(config, store, mailbox, _FakeAssessor())
    _add_message(mailbox, 1)
    mailbox.select("INBOX", readonly=True)
    validity, uid_next = mailbox.select("INBOX", readonly=True)
    store.synchronize_mailbox("test", "INBOX", validity, uid_next)
    store.discover("test", "INBOX", validity, [1])
    item = store.get_item("test", "INBOX", validity, 1)
    assert item is not None
    prepared = prepare_message(MESSAGE, max_input_bytes=4096)
    store.record_assessment(
        item,
        message_id=prepared.message_id,
        fingerprint=prepared.fingerprint,
        assessment=Assessment(0.99, 0.0, "jev-latest", "email-v1"),
        decision=Decision(Outcome.MOVE, "spam_threshold"),
        truncated=False,
    )
    assessed = store.get_item("test", "INBOX", validity, 1)
    assert assessed is not None
    store.begin_move(assessed, destination_before="88:1")
    mailbox.select("INBOX", readonly=False)
    mailbox.move_uid(1, "Jev Review")

    result = run_cycle(config, store, mailbox, _FakeAssessor())
    recovered = store.get_item("test", "INBOX", validity, 1)
    assert result.moved == 1
    assert recovered is not None and recovered.status == "moved"
    assert len(mailbox.boxes["Jev Review"]) == 1


def test_interrupted_copy_is_marked_ambiguous_without_deleting_source(
    tmp_path: Path,
) -> None:
    config = _config(tmp_path / "state.sqlite3", moves=True)
    store = StateStore(config.database_path)
    mailbox = _FakeMailbox(frozenset({"UIDPLUS"}))
    mailbox.ensure_review_folder("Jev Review")
    run_cycle(config, store, mailbox, _FakeAssessor())
    _add_message(mailbox, 1)
    validity, uid_next = mailbox.select("INBOX", readonly=True)
    store.synchronize_mailbox("test", "INBOX", validity, uid_next)
    store.discover("test", "INBOX", validity, [1])
    item = store.get_item("test", "INBOX", validity, 1)
    assert item is not None
    prepared = prepare_message(MESSAGE, max_input_bytes=4096)
    store.record_assessment(
        item,
        message_id=prepared.message_id,
        fingerprint=prepared.fingerprint,
        assessment=Assessment(0.99, 0.0, "jev-latest", "email-v1"),
        decision=Decision(Outcome.MOVE, "spam_threshold"),
        truncated=False,
    )
    assessed = store.get_item("test", "INBOX", validity, 1)
    assert assessed is not None
    store.begin_move(assessed, phase="copy_intent", destination_before="88:1")
    mailbox.select("INBOX", readonly=False)
    mailbox.copy_uid(1, "Jev Review")

    run_cycle(config, store, mailbox, _FakeAssessor())
    unresolved = store.get_item("test", "INBOX", validity, 1)
    assert unresolved is not None and unresolved.status == "needs_attention"
    assert unresolved.last_error == "copy_outcome_ambiguous"
    assert 1 in mailbox.boxes["INBOX"]
    assert len(mailbox.boxes["Jev Review"]) == 1
    assert assessed.decision_outcome == "move"
    assert assessed.decision_reason == "spam_threshold"
    assert store.status_counts("test")["INBOX"]["move_decision"] == 1


def test_move_mode_moves_only_scored_message_to_review_folder(tmp_path: Path) -> None:
    config = _config(tmp_path / "state.sqlite3", moves=True)
    store = StateStore(config.database_path)
    mailbox = _FakeMailbox(frozenset({"MOVE"}))
    run_cycle(config, store, mailbox, _FakeAssessor())
    _add_message(mailbox, 1, read=True)
    result = run_cycle(config, store, mailbox, _FakeAssessor())
    assert result.moved == 1
    assert not mailbox.boxes["INBOX"]
    assert len(mailbox.boxes["Jev Review"]) == 1
    assert store.counts("test", "INBOX")["moved"] == 1


def test_apply_moves_stored_decisions_without_assessing(tmp_path: Path) -> None:
    config = _config(tmp_path / "state.sqlite3", moves=True)
    store = StateStore(config.database_path)
    mailbox = _FakeMailbox(frozenset({"MOVE"}))
    run_cycle(config, store, mailbox, _FakeAssessor())
    _add_message(mailbox, 1)
    _add_message(mailbox, 2)
    run_cycle(config, store, mailbox, _FakeAssessor(), force_dry_run=True)
    assert len(mailbox.boxes["INBOX"]) == 2

    result = run_apply(config, store, mailbox, limit=1)
    assert (result.assessed, result.moved) == (1, 1)
    assert list(mailbox.boxes["INBOX"]) == [2]
    assert run_apply(config, store, mailbox, limit=10).moved == 1
    assert not mailbox.boxes["INBOX"]


def test_apply_refuses_when_moves_are_disabled(tmp_path: Path) -> None:
    config = _config(tmp_path / "state.sqlite3", moves=False)
    with pytest.raises(ConfigurationError, match="move_enabled"):
        run_apply(config, StateStore(config.database_path), _FakeMailbox(frozenset()), limit=1)


def test_apply_counts_recovered_moves_against_limit(tmp_path: Path) -> None:
    config = _config(tmp_path / "state.sqlite3", moves=True)
    store = StateStore(config.database_path)
    mailbox = _FakeMailbox(frozenset({"MOVE"}))
    run_cycle(config, store, mailbox, _FakeAssessor())
    _add_message(mailbox, 1)
    _add_message(mailbox, 2)
    run_cycle(config, store, mailbox, _FakeAssessor(), force_dry_run=True)
    interrupted = store.get_item("test", "INBOX", 77, 1)
    assert interrupted is not None
    store.begin_move(interrupted, destination_before="88:1")

    run_apply(config, store, mailbox, limit=1)
    assert list(mailbox.boxes["INBOX"]) == [2]


def test_stop_request_leaves_interrupted_moves_for_the_next_cycle(tmp_path: Path) -> None:
    config = _config(tmp_path / "state.sqlite3", moves=True)
    store = StateStore(config.database_path)
    mailbox = _FakeMailbox(frozenset({"MOVE"}))
    run_cycle(config, store, mailbox, _FakeAssessor())
    _add_message(mailbox, 1)
    run_cycle(config, store, mailbox, _FakeAssessor(), force_dry_run=True)
    interrupted = store.get_item("test", "INBOX", 77, 1)
    assert interrupted is not None
    store.begin_move(interrupted, destination_before="88:1")

    run_cycle(config, store, mailbox, _FakeAssessor(), stop=lambda: True)
    assert list(mailbox.boxes["INBOX"]) == [1]
    assert store.get_item("test", "INBOX", 77, 1).status == "moving"


def test_apply_reselects_inbox_before_each_recheck(tmp_path: Path) -> None:
    config = _config(tmp_path / "state.sqlite3", moves=True)
    store = StateStore(config.database_path)
    mailbox = _FakeMailbox(frozenset({"MOVE"}))
    run_cycle(config, store, mailbox, _FakeAssessor())
    _add_message(mailbox, 1)
    run_cycle(config, store, mailbox, _FakeAssessor(), force_dry_run=True)
    ensure = mailbox.ensure_review_folder

    def ensure_and_leave_selected(folder: str) -> None:
        ensure(folder)
        mailbox.select(folder, readonly=True)

    mailbox.ensure_review_folder = ensure_and_leave_selected  # type: ignore[method-assign]
    assert run_apply(config, store, mailbox, limit=5).moved == 1
    assert not mailbox.boxes["INBOX"]


def test_skip_backlog_leaves_old_mail_and_assesses_only_new_arrivals(tmp_path: Path) -> None:
    config = _config(tmp_path / "state.sqlite3", moves=False)
    store = StateStore(config.database_path)
    mailbox = _FakeMailbox(frozenset({"MOVE"}))
    run_cycle(config, store, mailbox, _FakeAssessor())
    _add_message(mailbox, 1)
    _add_message(mailbox, 2)

    assert run_skip_backlog(config, store, mailbox) == 2
    assert run_skip_backlog(config, store, mailbox) == 0
    _add_message(mailbox, 3)
    result = run_cycle(config, store, mailbox, _FakeAssessor())
    assert (result.discovered, result.assessed) == (1, 1)
    assert store.get_item("test", "INBOX", 77, 1) is None


def test_skip_backlog_retires_queued_mail_that_was_never_assessed(tmp_path: Path) -> None:
    config = _config(tmp_path / "state.sqlite3", moves=False)
    store = StateStore(config.database_path)
    mailbox = _FakeMailbox(frozenset({"MOVE"}))
    run_cycle(config, store, mailbox, _FakeAssessor())
    _add_message(mailbox, 1)
    _add_message(mailbox, 2)
    store.discover("test", "INBOX", 77, [1, 2])

    assert run_skip_backlog(config, store, mailbox) == 2
    assert run_cycle(config, store, mailbox, _FakeAssessor()).assessed == 0
    retired = store.get_item("test", "INBOX", 77, 1)
    assert retired is not None and retired.status == "superseded"


def test_uidplus_fallback_copies_verifies_then_expunge_source(tmp_path: Path) -> None:
    config = _config(tmp_path / "state.sqlite3", moves=True)
    store = StateStore(config.database_path)
    mailbox = _FakeMailbox(frozenset({"UIDPLUS"}))
    run_cycle(config, store, mailbox, _FakeAssessor())
    _add_message(mailbox, 1, read=True)
    result = run_cycle(config, store, mailbox, _FakeAssessor())
    assert result.moved == 1
    assert not mailbox.boxes["INBOX"]
    assert mailbox.boxes["Jev Review"][1][1] is True


def test_move_without_uid_move_or_uidplus_fails_without_changing_mail(
    tmp_path: Path,
) -> None:
    config = _config(tmp_path / "state.sqlite3", moves=True)
    store = StateStore(config.database_path)
    mailbox = _FakeMailbox(frozenset())
    run_cycle(config, store, mailbox, _FakeAssessor())
    _add_message(mailbox, 1)
    result = run_cycle(config, store, mailbox, _FakeAssessor())
    assert result.moved == 0
    assert result.attention == 1
    assert 1 in mailbox.boxes["INBOX"]


def test_one_malformed_message_does_not_block_later_queue_items(tmp_path: Path) -> None:
    config = _config(tmp_path / "state.sqlite3", moves=False)
    store = StateStore(config.database_path)
    mailbox = _FakeMailbox(frozenset())
    run_cycle(config, store, mailbox, _FakeAssessor())
    malformed = (
        b"From: broken@example.test\r\n"
        b"Content-Type: text/plain; charset=x-no-such-charset\r\n\r\nbody"
    )
    mailbox.boxes["INBOX"][1] = (
        malformed,
        False,
    )
    _add_message(mailbox, 2)
    result = run_cycle(config, store, mailbox, _FakeAssessor())
    assert result.assessed == 2
    assert store.get_item("test", "INBOX", 77, 1).status == "needs_attention"
    assert store.get_item("test", "INBOX", 77, 2).status == "assessed"


class _TokenLimitedAssessor:
    """Rejects prompts above ``limit`` bytes, like a model with a token limit."""

    def __init__(self, limit: int) -> None:
        self.limit = limit
        self.sizes: list[int] = []

    def assess(self, prepared: PreparedMessage) -> Assessment:
        self.sizes.append(prepared.input_bytes)
        if prepared.input_bytes > self.limit:
            raise InputTooLargeError("too long")
        return Assessment(0.99, 0.1, "jev-latest", "email-v1")


def _large_message_setup(tmp_path: Path) -> tuple[Config, StateStore, _FakeMailbox]:
    config = _config(tmp_path / "state.sqlite3", moves=True)
    config = replace(config, policy=replace(config.policy, max_input_bytes=65536))
    store = StateStore(config.database_path)
    mailbox = _FakeMailbox(frozenset({"MOVE"}))
    run_cycle(config, store, mailbox, _FakeAssessor())
    mailbox.boxes["INBOX"][1] = (MESSAGE + b" filler" * 5000, False)
    return config, store, mailbox


def test_oversized_message_is_shortened_until_accepted_and_left_in_inbox(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    config, store, mailbox = _large_message_setup(tmp_path)
    assessor = _TokenLimitedAssessor(limit=10000)
    with caplog.at_level(logging.INFO, logger="jev_mail_triage"):
        result = run_cycle(config, store, mailbox, assessor)
    item = store.get_item("test", "INBOX", 77, 1)
    assert result.assessed == 1 and result.moved == 0
    assert assessor.sizes[0] > 30000 and assessor.sizes[-1] <= 10000
    assert item.status == "assessed" and item.truncated
    assert item.decision_reason == "truncated_input"
    assert 1 in mailbox.boxes["INBOX"]
    assert "UID 1 is too long for the model" in caplog.text


def test_message_too_large_even_shortened_needs_attention_without_retries(
    tmp_path: Path,
) -> None:
    config, store, mailbox = _large_message_setup(tmp_path)
    run_cycle(config, store, mailbox, _TokenLimitedAssessor(limit=100))
    item = store.get_item("test", "INBOX", 77, 1)
    assert item.status == "needs_attention"
    assert item.last_error == "input_too_large"


GERMAN_SPAM = (
    "From: konto@bank.example.test\r\n"
    "Subject: Ihr Konto wurde gesperrt\r\n"
    "Content-Type: text/plain; charset=utf-8\r\n\r\n"
    "Sehr geehrter Kunde, Ihr Konto wurde vorübergehend gesperrt. Bitte bestätigen Sie "
    "Ihre Daten innerhalb von 24 Stunden, um eine Schließung zu vermeiden."
).encode()


class _CountingAssessor:
    def __init__(self, assessment: Assessment) -> None:
        self.assessment = assessment
        self.calls = 0

    def assess(self, prepared: object) -> Assessment:
        self.calls += 1
        return self.assessment


def _gate_setup(
    tmp_path: Path, mode: str, *, moves: bool = True
) -> tuple[Config, StateStore, LocalGate, _FakeMailbox]:
    gate_config = GateConfig(mode=mode, allowed_languages=("en", "nb", "nn", "da", "sv"))
    config = _config(tmp_path / "state.sqlite3", moves=moves, gate=gate_config)
    store = StateStore(config.database_path)
    gate = LocalGate(config.gate, config.policy, store)
    mailbox = _FakeMailbox(frozenset({"MOVE"}))
    run_cycle(config, store, mailbox, _FakeAssessor(), gate=gate)
    return config, store, gate, mailbox


def test_enforce_mode_decides_locally_without_calling_jev(tmp_path: Path) -> None:
    config, store, gate, mailbox = _gate_setup(tmp_path, "enforce")
    mailbox.boxes["INBOX"][1] = (GERMAN_SPAM, False)
    assessor = _CountingAssessor(Assessment(0.0, 0.0, "jev-latest", "email-v1"))
    result = run_cycle(config, store, mailbox, assessor, gate=gate)
    assert assessor.calls == 0
    assert result.moved == 1
    item = store.get_item("test", "INBOX", 77, 1)
    assert item.local_verdict == "spam"
    assert item.local_reason == "language_not_allowed"
    # Local verdicts are never fed back as training data.
    assert store.gate_totals()["spam_examples"] == 0


def test_enforce_mode_still_asks_jev_about_locally_clean_mail(tmp_path: Path) -> None:
    config, store, gate, mailbox = _gate_setup(tmp_path, "enforce")
    _add_message(mailbox, 1)
    gate.evaluate = lambda _prepared: LocalVerdict(LocalLabel.CLEAN, "local_bayes_clean")  # type: ignore[method-assign]
    assessor = _CountingAssessor(Assessment(0.99, 0.0, "jev-latest", "email-v1"))
    result = run_cycle(config, store, mailbox, assessor, gate=gate)
    assert assessor.calls == 1
    assert result.moved == 1
    item = store.get_item("test", "INBOX", 77, 1)
    assert (item.local_verdict, item.decision_outcome) == ("clean", "move")


@pytest.mark.parametrize("spam_score", [0.01, 0.99])
def test_suspect_sender_tld_is_advisory_in_enforce_mode(tmp_path: Path, spam_score: float) -> None:
    config, store, _, mailbox = _gate_setup(tmp_path, "enforce")
    config = replace(config, gate=replace(config.gate, suspect_sender_tlds=("zz",)))
    gate = LocalGate(config.gate, config.policy, store)
    raw = MESSAGE.replace(b"bulk.example.test", b"bulk.example.zz").replace(
        b"Claim the unexpected reward.",
        b"Please let me know when you have time to discuss the updated proposal.",
    )
    mailbox.boxes["INBOX"][1] = (raw, False)
    assessor = _CountingAssessor(Assessment(spam_score, 0.0, "jev-latest", "email-v1"))

    result = run_cycle(config, store, mailbox, assessor, gate=gate)

    assert assessor.calls == 1
    assert result.moved == int(spam_score >= config.policy.spam_threshold)
    item = store.get_item("test", "INBOX", 77, 1)
    assert item is not None
    assert (item.local_verdict, item.local_reason) == ("suspect", "suspect_sender_tld")
    stats = store.statistics("test")
    assert (stats["local_suspect"], stats["local_disagree"], stats["decided_by_jev"]) == (1, 0, 1)


def test_shadow_mode_records_local_verdict_but_jev_decides(tmp_path: Path) -> None:
    config, store, gate, mailbox = _gate_setup(tmp_path, "shadow")
    mailbox.boxes["INBOX"][1] = (GERMAN_SPAM, False)
    assessor = _CountingAssessor(Assessment(0.01, 0.0, "jev-latest", "email-v1"))
    result = run_cycle(config, store, mailbox, assessor, gate=gate)
    assert assessor.calls == 1
    assert result.moved == 0
    item = store.get_item("test", "INBOX", 77, 1)
    assert (item.local_verdict, item.local_reason) == ("spam", "language_not_allowed")
    assert store.status_counts("test")["INBOX"]["local_disagree"] == 1
    # A confidently clean Jev result is learned as ham.
    assert store.gate_totals()["ham_examples"] == 1


def test_jev_move_decision_is_learned_as_spam(tmp_path: Path) -> None:
    config, store, gate, mailbox = _gate_setup(tmp_path, "shadow")
    _add_message(mailbox, 1)
    run_cycle(config, store, mailbox, _FakeAssessor(), gate=gate)
    assert store.gate_totals()["spam_examples"] == 1


def test_learning_from_jev_can_be_disabled(tmp_path: Path) -> None:
    config, store, gate, mailbox = _gate_setup(tmp_path, "shadow")
    config = replace(config, gate=replace(config.gate, learn_from_jev=False))
    _add_message(mailbox, 1)
    run_cycle(config, store, mailbox, _FakeAssessor(), gate=gate)
    assert store.gate_totals()["spam_examples"] == 0


def test_message_restored_by_user_is_not_moved_again_even_with_gate_off(
    tmp_path: Path,
) -> None:
    config = _config(tmp_path / "state.sqlite3", moves=True)
    store = StateStore(config.database_path)
    mailbox = _FakeMailbox(frozenset({"MOVE"}))
    run_cycle(config, store, mailbox, _FakeAssessor())
    _add_message(mailbox, 1)
    assert run_cycle(config, store, mailbox, _FakeAssessor()).moved == 1

    # The user drags the message from Jev Review back to the inbox: it gets a new UID.
    mailbox.boxes["INBOX"][2] = mailbox.boxes["Jev Review"].pop(1)
    assessor = _CountingAssessor(Assessment(0.99, 0.1, "jev-latest", "email-v1"))
    result = run_cycle(config, store, mailbox, assessor)
    assert assessor.calls == 0
    assert result.moved == 0
    assert 2 in mailbox.boxes["INBOX"]
    item = store.get_item("test", "INBOX", 77, 2)
    assert (item.local_verdict, item.local_reason) == ("clean", "user_restored")


def _raw(sender: str, subject: str, body: str, to: str = "me@example.test") -> bytes:
    return (
        f"From: {sender}\r\nTo: {to}\r\nSubject: {subject}\r\n"
        f"Content-Type: text/plain; charset=utf-8\r\n\r\n{body}"
    ).encode()


def test_training_reads_folders_once_and_counts_corrections(tmp_path: Path) -> None:
    config, store, gate, mailbox = _gate_setup(tmp_path, "shadow", moves=False)
    _add_message(mailbox, 1)
    # Jev leaves this message alone, then the user files it as junk: a correction.
    run_cycle(config, store, mailbox, _CountingAssessor(Assessment(0.2, 0.0, "j", "e")), gate=gate)
    mailbox.boxes["Spam"] = {1: (MESSAGE, False), 2: (_raw("x@y.test", "Win", "big prize"), False)}
    mailbox.boxes["Archive"] = {1: (_raw("boss@work.test", "Plan", "see agenda"), False)}
    mailbox.boxes["Sent"] = {
        1: (_raw("me@example.test", "Re", "ok", to="Pal <Pal@Example.test>, b@c.test"), False)
    }

    result = run_training(config, store, mailbox, gate, 100)
    assert (result.spam, result.ham, result.corrections) == (2, 1, 1)
    assert result.correspondents == 2
    assert result.missing_folders == []
    assert all(mailbox.selected != folder or mailbox.readonly for folder in mailbox.boxes)
    assert not training_due(config, store)

    again = run_training(config, store, mailbox, gate, 100)
    assert (again.spam, again.ham, again.correspondents) == (0, 0, 0)


def test_training_stops_between_messages_and_stays_due(tmp_path: Path) -> None:
    config, store, gate, mailbox = _gate_setup(tmp_path, "shadow", moves=False)
    mailbox.boxes["Spam"] = {1: (MESSAGE, False), 2: (_raw("x@y.test", "Win", "big prize"), False)}

    result = run_training(config, store, mailbox, gate, 100, stop=lambda: True)
    assert result.interrupted
    assert result.spam == 1
    assert training_due(config, store)


def test_training_reports_missing_folders_and_validates_limit(tmp_path: Path) -> None:
    config, store, gate, mailbox = _gate_setup(tmp_path, "shadow", moves=False)
    result = run_training(config, store, mailbox, gate, 10)
    assert result.missing_folders == ["Spam", "Archive", "Sent"]
    with pytest.raises(ConfigurationError):
        run_training(config, store, mailbox, gate, 0)


def test_training_is_due_only_when_gate_enabled(tmp_path: Path) -> None:
    config = _config(tmp_path / "state.sqlite3", moves=False)
    store = StateStore(config.database_path)
    assert not training_due(config, store)
    enabled = replace(config, gate=GateConfig(mode="shadow", train_interval_seconds=60))
    assert training_due(enabled, store, now=1000.0)
    store.set_gate_meta("last_trained_at", 990.0)
    assert not training_due(enabled, store, now=1000.0)
    assert training_due(enabled, store, now=1050.0)


def test_stop_request_ends_cycle_between_messages(tmp_path: Path) -> None:
    config = _config(tmp_path / "state.sqlite3", moves=False)
    store = StateStore(config.database_path)
    mailbox = _FakeMailbox(frozenset({"MOVE"}))
    run_cycle(config, store, mailbox, _FakeAssessor())
    for uid in (1, 2, 3):
        _add_message(mailbox, uid)
    checks: list[int] = []

    def stop() -> bool:
        checks.append(1)
        return len(checks) > 1

    result = run_cycle(config, store, mailbox, _FakeAssessor(), stop=stop)
    assert result.assessed == 1
    resumed = run_cycle(config, store, mailbox, _FakeAssessor())
    assert resumed.assessed == 2


def test_rescan_reassesses_only_unread_mail_ignoring_stored_scores(tmp_path: Path) -> None:
    config = _config(tmp_path / "state.sqlite3", moves=False)
    store = StateStore(config.database_path)
    mailbox = _FakeMailbox(frozenset({"MOVE"}))
    _add_message(mailbox, 1, read=False)
    _add_message(mailbox, 2, read=True)
    run_cycle(config, store, mailbox, _FakeAssessor())  # baseline: both left unassessed
    _add_message(mailbox, 3, read=False)
    run_cycle(config, store, mailbox, _FakeAssessor())
    assert store.get_item("test", "INBOX", 77, 3).spam_score == 0.99  # type: ignore[union-attr]

    assessor = _CountingAssessor(Assessment(0.2, 0.1, "jev-latest", "email-v1"))
    result = run_rescan(config, store, mailbox, assessor, 100)

    assert (result.discovered, result.assessed, assessor.calls) == (2, 2, 2)
    assert store.get_item("test", "INBOX", 77, 2) is None
    for uid in (1, 3):
        item = store.get_item("test", "INBOX", 77, uid)
        assert item is not None
        assert (item.status, item.spam_score) == ("assessed", 0.2)
    assert mailbox.boxes["INBOX"][1][1] is False


def test_rescan_moves_by_policy_and_never_touches_moves_in_progress(tmp_path: Path) -> None:
    config = _config(tmp_path / "state.sqlite3", moves=True)
    store = StateStore(config.database_path)
    mailbox = _FakeMailbox(frozenset({"MOVE"}))
    _add_message(mailbox, 1)
    _add_message(mailbox, 2)
    run_cycle(config, store, mailbox, _FakeAssessor())
    store.discover("test", "INBOX", 77, [2])
    in_progress = store.get_item("test", "INBOX", 77, 2)
    assert in_progress is not None
    store.begin_move(in_progress)

    result = run_rescan(config, store, mailbox, _FakeAssessor(), 10)

    assert (result.discovered, result.moved) == (1, 1)
    assert 1 not in mailbox.boxes["INBOX"]
    assert store.get_item("test", "INBOX", 77, 2).status == "moving"  # type: ignore[union-attr]
    with pytest.raises(ConfigurationError):
        run_rescan(config, store, mailbox, _FakeAssessor(), 0)


def test_rescan_includes_new_unread_mail_and_only_assesses_selected_uids(
    tmp_path: Path,
) -> None:
    config = _config(tmp_path / "state.sqlite3", moves=True)
    store = StateStore(config.database_path)
    store.synchronize_mailbox("test", "INBOX", 77, 11)
    mailbox = _FakeMailbox(frozenset({"MOVE"}))
    _add_message(mailbox, 1, read=True)
    _add_message(mailbox, 11)
    store.discover("test", "INBOX", 77, [1])

    assessor = _CountingAssessor(Assessment(0.99, 0.1, "jev-latest", "email-v1"))
    result = run_rescan(config, store, mailbox, assessor, 1)

    assert (result.discovered, result.assessed, result.moved, assessor.calls) == (1, 1, 1, 1)
    assert list(mailbox.boxes["INBOX"]) == [1]
    assert store.get_item("test", "INBOX", 77, 1).status == "queued"  # type: ignore[union-attr]
    assert store.cursor("test", "INBOX") == 10


def test_rescan_winning_move_claim_prevents_moving_with_stale_scores(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _config(tmp_path / "state.sqlite3", moves=True)
    store = StateStore(config.database_path)
    mailbox = _FakeMailbox(frozenset({"MOVE"}))
    run_cycle(config, store, mailbox, _FakeAssessor())
    _add_message(mailbox, 1)
    run_cycle(config, store, mailbox, _FakeAssessor(), force_dry_run=True)
    assessed = store.get_item("test", "INBOX", 77, 1)
    assert assessed is not None

    claim_assessed_move = store.claim_assessed_move

    def rescan_before_move_claim(
        item: MailItem, *, phase: str = "move_intent", destination_before: str | None = None
    ) -> bool:
        store.requeue_for_rescan("test", "INBOX", 77, [1])
        return claim_assessed_move(item, phase=phase, destination_before=destination_before)

    monkeypatch.setattr(store, "claim_assessed_move", rescan_before_move_claim)
    _apply_assessed(config, store, mailbox, assessed)

    queued = store.get_item("test", "INBOX", 77, 1)
    assert queued is not None and queued.status == "queued"
    assert list(mailbox.boxes["INBOX"]) == [1]
    assert not mailbox.boxes.get("Jev Review")


def test_virtual_source_mailbox_blocks_moves_but_not_assessment(tmp_path: Path) -> None:
    class _VirtualMailbox(_FakeMailbox):
        def ensure_movable_source(self, mailbox: str) -> None:
            raise ConfigurationError("virtual view")

    config = _config(tmp_path / "state.sqlite3", moves=False)
    store = StateStore(config.database_path)
    mailbox = _VirtualMailbox(frozenset({"MOVE"}))
    run_cycle(config, store, mailbox, _FakeAssessor())
    _add_message(mailbox, 1)

    assert run_cycle(config, store, mailbox, _FakeAssessor()).assessed == 1

    moving = _config(tmp_path / "state.sqlite3", moves=True)
    with pytest.raises(ConfigurationError):
        run_cycle(moving, store, mailbox, _FakeAssessor())
