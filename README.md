# Jev Mail Triage for Proton Mail

Find spam and phishing in your Proton Mail inbox — locally, safely, and without
touching your mail until you say so.

*An independent tool; not affiliated with or endorsed by Proton AG or TypeSafe.*

<figure>
  <img src="assets/stats.png" alt="Jev Mail Triage statistics view">
  <figcaption>Statistics view in Jev Mail Triage</figcaption>
</figure>

<hr>

Jev Mail Triage runs on your Mac, reads new messages through
[Proton Mail Bridge](https://proton.me/mail/bridge), and asks
[TypeSafe.ai's Jev model](https://docs.typesafe.ai/) two questions about each one:

1. **Is this unsolicited spam?**
2. **Is this a scam or phishing attempt?**

By default it only **records** the answers (dry-run). Messages are moved to a
`Jev Review` folder only if you explicitly turn that on. Nothing is ever deleted.
Apple Mail shows any moves automatically, because it is connected to the same
Bridge account.

An optional [local gate](#local-gate) decides the obvious cases on your Mac, so
fewer messages need to be sent to TypeSafe.

> [!IMPORTANT]
> **Privacy:** for each message assessed by Jev, the sender, subject, a shortened
> text body, and link addresses are sent to TypeSafe. That data leaves Proton's
> end-to-end encrypted environment. Use this tool only if you are comfortable
> with that. Messages the local gate marks as spam in `enforce` mode are not sent.

## What you need

- A Mac with **Proton Mail Bridge** installed, signed in, and running.
- **Python 3.11** or later.
- A **TypeSafe API key** with access to a Jev model.

Your Mac and Bridge must stay running for the service to check mail.

## Quick start

### 1. Install

```sh
git clone https://github.com/soderlind/jev-mail-triage.git
cd jev-mail-triage
python3 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -e '.[dev]'
```

### 2. Create your config file

```sh
mkdir -p ~/.config/jev-mail-triage
cp config.example.toml ~/.config/jev-mail-triage/config.toml
```

### 3. Copy your settings from Bridge

Open **Proton Mail Bridge**, select your account, and open
**Mailbox details → IMAP**. You will see a host, port, security mode, username,
and password.

Edit `~/.config/jev-mail-triage/config.toml` and fill in the `[bridge]` section:

| Config setting  | Where to find it in Bridge                      |
| --------------- | ----------------------------------------------- |
| `host`          | IMAP host (usually `127.0.0.1`)                 |
| `port`          | IMAP port (often `1143`)                        |
| `security_mode` | `starttls` or `implicit_tls`, exactly as shown  |
| `username`      | IMAP username (usually your email address)      |

Do **not** put the password in the config file. You will store it in Keychain
in the next step.

### 4. Store your secrets in macOS Keychain

```sh
.venv/bin/jev-mail-triage secret set bridge-password
.venv/bin/jev-mail-triage secret set typesafe-api-key
```

Each command asks you to paste the secret. Nothing is shown on screen.

- **Bridge password:** copy it from **Mailbox details → IMAP → Password** in
  Bridge. This is a Bridge-generated password, **not your Proton account
  password**.
- **TypeSafe API key:** copy it from your TypeSafe account.

Never share these in screenshots or chat. If one leaks, rotate it (see
[Troubleshooting](#troubleshooting)).

> [!TIP]
> The commands use `~/.config/jev-mail-triage/config.toml` by default. To use
> another file, add `--config /path/to/config.toml` before the command, for
> example `jev-mail-triage --config my.toml poll`.

### 5. Check that it connects

```sh
.venv/bin/jev-mail-triage poll
```

The first run records a **baseline**: it notes where your Inbox currently ends
and skips existing messages. From then on, only new arrivals are assessed.
`poll` never moves mail.

### 6. (Optional) Assess some existing messages

```sh
.venv/bin/jev-mail-triage backfill --limit 25 --dry-run
```

This assesses up to 25 of your newest existing messages without moving them.
Each assessed message is sent to TypeSafe and may use API credits.

### 7. Run it continuously

```sh
.venv/bin/jev-mail-triage serve
```

This checks for new mail every 60 seconds. Press `Ctrl+C` to stop. To run it in
the background at login, see [Run in the background](#run-in-the-background).

### 8. Review the results

```sh
.venv/bin/jev-mail-triage status
.venv/bin/jev-mail-triage candidates --headers
```

`status` shows counts. `candidates --headers` lists the messages Jev considers
spam or phishing, with subject, sender, and date, so you can check whether it
got them right.

## Everyday commands

| Command                           | What it does                                                  | Changes mail?               |
| --------------------------------- | ------------------------------------------------------------- | --------------------------- |
| `poll`                            | Checks for new mail once                                      | Never                       |
| `serve`                           | Checks for new mail every 60 seconds                          | Only if moves are enabled   |
| `status`                          | Shows counts per status; no message content                   | No                          |
| `stats`                           | Totals: spam, scam/phishing, moved, and who decided           | No                          |
| `candidates`                      | Lists the 20 newest spam/phishing decisions (scores and IDs)  | No                          |
| `candidates --headers`            | Same, plus subject, sender, and date fetched from Bridge      | No                          |
| `backfill --limit N`              | Assesses up to N existing messages, newest first (max 1,000)  | Only if moves are enabled   |
| `backfill --limit N --dry-run`    | Same, but never moves anything                                | Never                       |
| `apply --limit N`                 | Moves stored move decisions now, without TypeSafe calls (default 100) | Yes; needs moves enabled |
| `rescan --limit N`                | Assesses unread Inbox messages again, ignoring stored scores (default 100) | Only if moves are enabled |
| `rescan --limit N --dry-run`      | Same, but never moves anything                                | Never                       |
| `skip-backlog`                    | Marks Inbox mail not yet assessed as seen; only new arrivals are assessed | No              |
| `retry --limit N`                 | Tries failed assessments again                                | No (they are re-queued)     |
| `train --limit N`                 | Trains the local gate from your folders (default 500 per folder) | Never (read-only)        |
| `evaluate --labels FILE.csv`      | Measures accuracy against labelled test emails                | No                          |
| `secret set NAME`                 | Stores a secret in Keychain                                   | No                          |

Prefix each command with `.venv/bin/jev-mail-triage`, or activate the virtual
environment first (`source .venv/bin/activate`) and run `jev-mail-triage`.

Useful options:

- `stats`, `status`, `candidates`, `train`, and `evaluate` print tables, with
  colour in a terminal. Set `NO_COLOR=1` to turn colour off.
- `status --json`, `stats --json`, and `candidates --json` print
  machine-readable output.
- `stats --days 7` limits the totals to mail found in the last 7 days.
- `candidates --limit 100` shows more results (maximum 1,000).
- `rescan` only looks at unread messages, newest first (maximum 1,000). It
  never changes read/unread flags. Messages you moved back from the review
  folder stay in the Inbox, and interrupted moves are left alone.

> [!NOTE]
> `--dry-run` prevents mailbox changes, but messages are **still sent to
> TypeSafe** for assessment.

### Understanding the output

- **`assessed`** — the message was checked.
- **`move_decision`** — Jev scored it at or above a threshold. In dry-run mode
  this means "would have moved", **not** that it was moved.
- **`local_spam` / `local_clean`** (in `status`) — the local gate's verdicts.
  **`local_disagree`** counts messages where the local gate and the final
  decision disagreed; watch it while in shadow mode.
- **`baseline` / `rebaseline`** — the service recorded a new starting point and
  skipped existing mail. A rebaseline happens when the mailbox identity changes,
  for example after removing and re-adding the account in Bridge.

`candidates` reads only the local database and can run while `serve` is running.
Only `--headers` contacts Bridge. It opens the Inbox read-only, so messages stay
unread. Headers are printed on your screen only; they are not stored or sent to
TypeSafe.

## Turning on automatic moves

Start in dry-run mode, review `candidates --headers` for a while, and only enable
moves once you trust the results.

1. Review the thresholds in the `[policy]` section of your config:

   ```toml
   move_enabled = false
   spam_threshold = 0.98
   scam_threshold = 0.95
   ```

   A message is a candidate when either score is **at or above** its threshold.
   Lower values catch more messages but increase the risk of false positives.
   These defaults are **provisional**, not validated guarantees. Calibrate them
   with [labelled test emails](#measuring-accuracy) if you can.

2. Set `move_enabled = true`.
3. Restart `serve`.

When moves are enabled:

- Only high-scoring messages are moved, into a `Jev Review` folder (configurable
  with `review_folder`). Apple Mail shows it under your Proton account.
  Bridge only allows new folders under `Folders/`, so set
  `review_folder = "Folders/Jev Review"` (as in `config.example.toml`); the
  folder is created on the first run.
- Uncertain and clean messages stay where they are.
- Messages whose content was too large to send in full are never moved.
- **Nothing is ever deleted.** Check `Jev Review` and move any mistakes back.
  A message you move back to the Inbox is recognised and left alone; it is not
  assessed or moved again. If the local gate is on, it also learns from this.

> [!NOTE]
> Changing thresholds affects future assessments only. Messages that were
> already assessed are not rescored.

## Local gate

The local gate is a small filter that runs on your Mac before Jev. It answers
only when it is confident and passes everything else to Jev. Checks run in this
order:

1. **Header checks.** With a trusted DMARC pass (see
   [Allowlist](#allowlist-advanced)), mail from your allowlist or from someone you
   have written to (a *known correspondent*, learned from your Sent folder) is
   clean.
2. **Allowed languages.** If `allowed_languages` is set, mail written mostly in
   other languages is spam. Detection runs locally with
   [Lingua](https://github.com/pemistahl/lingua-py) and checks each sentence, so
   an English mail with a German signature is still allowed. Very short messages
   are not judged. This check is skipped for people you
   have written to and for sender domains that often appear in your kept mail.
3. **Suspect sender TLDs (optional).** When the language check finds an allowed
   language, the sender address's final domain suffix is checked against
   `suspect_sender_tlds`. Enter two-letter country-code suffixes, with or without
   a leading dot. A match records `suspect_sender_tld` in the local gate
   statistics and sends the message to Jev even in enforce mode. The suffix alone
   never moves mail. The list is empty by default; unlisted suffixes, including
   `.com`, `.org`, `.net`, and `.info`, are neutral, not trusted.
4. **Near-duplicates of your junk.** Mail that is almost identical to something
   in your Spam folder is spam, unless it also matches mail you kept.
5. **Bayes filter.** A word-statistics filter trained on your Spam and Archive
   folders, corrections, and confident Jev results. It gives verdicts only after
   it has seen `min_examples` of each kind. It marks mail clean only if the
   sender's domain often appears in your kept mail, the mail does not fail
   DMARC, and every link points to a site seen in your kept mail.

Local spam verdicts are handled like Jev's: they go to `Jev Review` only when
moves are enabled.

### Modes

Set `mode` in the `[gate]` section:

- **`off`** — the gate is not used; every message goes to Jev.
- **`shadow`** (recommended start) — the gate records what it would have
  decided, but Jev still decides and every message is still sent to TypeSafe.
- **`enforce`** — local **spam** verdicts are final: the message is handled as
  spam and **not** sent to TypeSafe. Mail the gate considers clean is still
  checked by Jev, because a familiar sender or clean-looking text does not rule
  out phishing. The exception is an authenticated sender on your allowlist,
  which is left alone whatever Jev says, so it is not sent either.

Before switching to `enforce`, run `train`, let `serve` run in shadow mode for a
while, and check that `status` shows few `local_disagree`. Also check that
`evaluate` reports no local false positives.

### Training

```sh
.venv/bin/jev-mail-triage train
```

`train` reads your Spam, Archive, and Sent folders read-only (unread mail stays
unread), newest first, and remembers what it has already read. Moving a message
to Spam that was left in the Inbox counts as a correction, and so does moving a
message to Archive that was sent to review. Corrections count three times as
much as ordinary examples. `train` cannot run while `serve` is running; `serve`
retrains automatically every `train_interval_seconds`.

Folder names must match what Bridge shows; missing folders are reported and
skipped.

## Troubleshooting

**"Could not connect to Proton Mail Bridge"**
Make sure Bridge is open and signed in. Check that `host`, `port`, and
`security_mode` match **Mailbox details → IMAP** exactly.

**Login fails, or Bridge reports "no such user"**
The username or password does not match Bridge. Copy both again from
**Mailbox details → IMAP**, then run `secret set bridge-password`.

**My Bridge password was exposed**
In Bridge, remove the account (trash icon) and add it again; this creates a new
password. Run `secret set bridge-password` again. Expect a `rebaseline` on the
next run.

**Certificate or TLS errors**
Certificate checks are always on and cannot be disabled. If macOS does not trust
the Bridge certificate, export it from Bridge as a PEM file and set `tls_ca_file`
in the `[bridge]` section. Do not install a global trust bypass.

**Keychain error**
The program only stores secrets in macOS Keychain and refuses other storage
backends.

**Messages stuck as failed**
Temporary TypeSafe or Bridge errors are retried automatically with increasing
delays. If a message still fails, use **Retry** on the app's
**Needs attention** card, or stop `serve` and run `retry --limit 20`. Moves
with an unclear outcome are never retried automatically; check those messages
by hand.

**`400 Bad Request` from TypeSafe in the log**
Usually a long message: TypeSafe answers `max_tokens_exceeded` when the text is
more than the model accepts, even within `max_input_bytes`. The message is then
retried at once with half the text, which the log reports as
`Message UID … is too long for the model (… bytes); retrying with … bytes.`
A 400 followed by a 200 is therefore normal. Messages assessed from shortened
text are never moved, and appear in the review list as
**Long message, not moved**. If even 4 KiB is too long, the message is marked
`input_too_large` under **Needs attention**. Lowering `max_input_bytes` (for
example to `32768`) avoids most retries, at the cost of shortening every
message.

**`move_decision` is greater than zero, but nothing moved**
That is expected in dry-run mode. See
[Turning on automatic moves](#turning-on-automatic-moves). With moves enabled,
`serve` handles new mail first and moves earlier decisions only when a cycle has
room left, so a large backlog can delay them for hours. To catch up, stop
`serve`, then run `skip-backlog` (optional; leaves unassessed older mail alone)
and `apply --limit 1000`, and start `serve` again.

**"Bridge mailbox 'All Mail' is a virtual view"**
Bridge's **All Mail** and **Starred** show messages that live in other
folders, so nothing can be moved out of them. Set `mailbox = "INBOX"` in the
`[bridge]` section, or turn off `move_enabled` to only assess them.

**"Could not create review folder 'Jev Review'"**
Bridge rejects new top-level folders. Set
`review_folder = "Folders/Jev Review"` in the `[policy]` section and restart
`serve`. Apple Mail still shows the folder as `Jev Review`.

**`bad interpreter: No such file or directory` when running `.venv/bin/jev-mail-triage`**
A Python upgrade (for example by Homebrew) removed the interpreter the virtual
environment was built with. Rebuild it from the project folder:

```sh
python3 -m venv --clear .venv
.venv/bin/python -m pip install -e '.[dev]'
```

Your config, Keychain secrets, and state database are not affected.

## macOS app (preview)

`JevMailTriage.app` is a menu bar app that runs the same engine with its own
bundled Python, so you don't need a Python install. It needs macOS 27 or later
on Apple Silicon.

It includes:

- Guided setup with Bridge and TypeSafe connection checks.
- Start, pause and turn-off controls, and a choice of whether triage starts,
  stays paused or resumes its last state when the app opens.
- Statistics with charts for outcomes, who decided (Jev or the local gate) and
  local gate verdicts.
- A review list you can sort by date seen, spam score or scam score, with
  headers fetched on demand.
- A **Needs attention** card that explains why each message failed, with a
  **Retry** button for failed assessments. Interrupted moves are never retried
  automatically.
- A **Rescan Unread** button (menu bar and dashboard) that queues the Inbox's
  unread messages for a fresh assessment. The worker assesses them over the
  next checks, and moves follow the dry-run setting.
- Settings for Bridge, policy, local gate and service options. The mailbox and
  review folder are picked from the folders Bridge lists. Changes are saved
  together with **Save** (⌘S) or discarded with **Revert**, and the app warns
  about unsaved changes when you quit.

The background worker runs as a LaunchAgent registered with `SMAppService`.
The app detects the CLI LaunchAgent below and migrates from it only when you
choose to. Dry run stays the default.

No signed release is published yet. Build it from source with
`macos/scripts/build-app.sh`. See [docs/macos-app.md](docs/macos-app.md) for
build, signing, install, migration and the manual test checklist.

## Run in the background

The best way to keep the service running is a macOS LaunchAgent. It starts
`jev-mail-triage serve` when you log in, restarts it if it exits, and runs in
your login session, so it can read your Keychain secrets. A sample is included
at `launchd/com.soderlind.jev-mail-triage.plist`. This project never installs or
activates it for you.

Only do this after you have reviewed the dry-run results.

1. **Install the LaunchAgent with your paths filled in.** Run this from the
   project folder. The log-path substitutions must come before the executable
   path substitution.

   ```sh
   mkdir -p ~/Library/LaunchAgents ~/Library/Logs
   sed -e "s#/absolute/path/to/jev-mail-triage.log#$HOME/Library/Logs/jev-mail-triage.log#" \
       -e "s#/absolute/path/to/jev-mail-triage-error.log#$HOME/Library/Logs/jev-mail-triage-error.log#" \
       -e "s#/absolute/path/to/jev-mail-triage#$PWD/.venv/bin/jev-mail-triage#" \
       launchd/com.soderlind.jev-mail-triage.plist \
       > ~/Library/LaunchAgents/com.soderlind.jev-mail-triage.plist
   plutil -lint ~/Library/LaunchAgents/com.soderlind.jev-mail-triage.plist
   ```

2. **Start it:**

   ```sh
   launchctl bootstrap "gui/$(id -u)" \
     ~/Library/LaunchAgents/com.soderlind.jev-mail-triage.plist
   ```

3. **Check that it is running:**

   ```sh
   launchctl print "gui/$(id -u)/com.soderlind.jev-mail-triage" | grep -E "state|pid"
   tail -f ~/Library/Logs/jev-mail-triage*.log
   .venv/bin/jev-mail-triage status
   ```

4. **Restart it after changing the config.** The service reads `config.toml`
   only at startup, so changes to thresholds or `move_enabled` need a restart:

   ```sh
   launchctl kickstart -k "gui/$(id -u)/com.soderlind.jev-mail-triage"
   ```

5. **Stop and unload it:**

   ```sh
   launchctl bootout "gui/$(id -u)/com.soderlind.jev-mail-triage"
   ```

Things to know:

- **Bridge must be running.** Turn on "Start Bridge on startup" in Proton Mail
  Bridge settings. If Bridge is not running, the service retries with backoff.
- **Keychain prompt.** The first time the service runs in the background, macOS
  may ask whether Python can access your Keychain items. Choose
  **Always Allow**, otherwise the service cannot log in while you are away.
- **Sleep.** Nothing is checked while the Mac is asleep. Mail that arrived in
  the meantime is picked up on the first poll after it wakes.
- **Crash loops.** If the service keeps exiting, for example because of a config
  error, launchd restarts it about every 10 seconds. If `status` stops changing,
  check `~/Library/Logs/jev-mail-triage-error.log`.
- **Moving the project folder** breaks the absolute path in the LaunchAgent.
  Repeat step 1 after moving it.
- **Dry-run first.** While `move_enabled = false`, the service only records
  decisions. Let it run for a while and review `candidates` before you turn on
  moves.

## Measuring accuracy

You can measure how well Jev and your thresholds perform using labelled `.eml`
files. Create a CSV file next to them:

```csv
path,spam,scam_phishing
newsletter.eml,false,false
phishing.eml,false,true
```

Paths are relative to the CSV. Then run:

```sh
.venv/bin/jev-mail-triage evaluate --labels ./fixtures/labels.csv
```

The report shows false positives, precision, recall (for spam, scam/phishing,
and combined), and how many messages would be sent for review. It uses your
configured thresholds and model. If the local gate is on, a `local_gate` line
shows how many files it decided and any local false positives (spam verdicts on
clean files) or missed spam (clean verdicts on spam or phishing files). In
`enforce` mode, the other figures use the local spam verdicts too. `evaluate` never
trains the gate.

Each file is sent to TypeSafe and may use API credits. Use synthetic or
otherwise approved emails, not real inbox messages.

## How it protects you

**Your mail**

- Dry-run by default; moves require `move_enabled = true`.
- Never deletes mail.
- Reads messages with `BODY.PEEK`, so unread mail stays unread.
- Before moving a message, it checks that the message still exists and is
  unchanged. It prefers IMAP `UID MOVE`. Otherwise, it copies the message,
  verifies the copy, and removes only that one message. It never runs a broad
  `EXPUNGE`; if a move cannot be completed safely, it stops and flags the
  message.
- Only one worker can run at a time.

**Message content**

- Emails are parsed locally. Plain text is preferred; HTML is converted to text,
  with scripts and styles removed.
- Links are listed but never opened. Remote images and other resources are never
  loaded, and message content is never executed.
- Attachments are never sent.
- Input is limited: up to 2 MiB is read from Bridge and up to 64 KiB is sent to
  TypeSafe by default (`max_input_bytes`). If the model still finds a message too
  long, it is retried with shorter text. Truncated or shortened messages are
  never moved.
- Email content is treated as untrusted data in the Jev prompt. The criteria
  separate spam from subscribed newsletters, receipts, and genuine
  correspondence. A link alone is not considered malicious. Norwegian and
  English are supported.
- The local gate runs entirely on your Mac; language detection uses no network.

**Local storage**

- The database (`~/Library/Application Support/jev-mail-triage/state.sqlite3`)
  stores message identifiers, a content fingerprint, Message-ID, scores,
  model/policy versions, local gate verdicts, retry state, and move history. It
  **does not** store bodies, subjects, or senders.
- If the local gate is on, the database also stores its model: counts of hashed
  words and link domains, short similarity signatures of training messages, and
  hashed addresses of people you have written to. No readable text is stored,
  but someone with the file could test whether a guessed word or address
  appears in it.
- Database and lock files are readable only by your user account.
- The Bridge password and TypeSafe API key are stored only in macOS Keychain.
- Logs contain status information and message numbers only, never credentials
  or message content.

## Reference

### Configuration

| Section     | Setting                 | Default                | Meaning                                               |
| ----------- | ----------------------- | ---------------------- | ----------------------------------------------------- |
| *(top)*     | `database_path`         | Application Support    | SQLite state file                                     |
| `[bridge]`  | `account_id`            | `primary`              | Name used to find the Bridge password in Keychain     |
|             | `host`, `port`          | `127.0.0.1`, `1143`    | Bridge IMAP address                                   |
|             | `security_mode`         | `starttls`             | `starttls` or `implicit_tls`, as Bridge shows         |
|             | `username`              | —                      | Bridge IMAP username                                  |
|             | `mailbox`               | `INBOX`                | Folder to check                                       |
|             | `tls_ca_file`           | *(unset)*              | PEM certificate if macOS does not trust Bridge        |
| `[service]` | `poll_interval_seconds` | `60`                   | Time between checks                                   |
|             | `batch_size`            | `20`                   | Messages per check                                    |
|             | `max_attempts`          | `5`                    | Attempts before a message is marked as failed         |
|             | `backoff_max_seconds`   | `300`                  | Longest delay between attempts                        |
| `[policy]`  | `move_enabled`          | `false`                | Allow moves in `serve` and `backfill`                 |
|             | `spam_threshold`        | `0.98` (provisional)   | Minimum spam score for review                         |
|             | `scam_threshold`        | `0.95` (provisional)   | Minimum scam/phishing score for review                |
|             | `max_input_bytes`       | `65536`                | Maximum text sent to TypeSafe; halved automatically if the model rejects it as too long |
|             | `review_folder`         | `Jev Review`           | Destination folder for moves; use `Folders/Jev Review` with Bridge |
|             | `model`                 | `jev-latest`           | TypeSafe model                                        |
|             | `allowlist`             | `[]`                   | Trusted senders; see below                            |
|             | `trusted_authserv_id`   | *(unset)*              | Required for the allowlist                            |
| `[gate]`    | `mode`                  | `off`                  | `off`, `shadow`, or `enforce`; see [Local gate](#local-gate) |
|             | `allowed_languages`     | `[]` (no rule)         | ISO 639-1 codes; other languages are spam. `no` = `nb` + `nn` |
|             | `suspect_sender_tlds`   | `[]` (no rule)         | Two-letter ASCII suffixes to flag after an allowed-language match; Jev still decides |
|             | `spam_folders`          | `["Spam"]`             | Training folders with junk                            |
|             | `ham_folders`           | `["Archive"]`          | Training folders with mail you kept                   |
|             | `sent_folders`          | `["Sent"]`             | Source of known correspondents                        |
|             | `min_examples`          | `50`                   | Spam and kept examples needed before Bayes verdicts   |
|             | `bayes_spam_threshold`  | `0.99`                 | Bayes score for a local spam verdict                  |
|             | `bayes_clean_threshold` | `0.01`                 | Bayes score for a local clean verdict                 |
|             | `near_duplicate_similarity` | `0.85`             | Similarity to junk for a near-duplicate               |
|             | `learn_from_jev`        | `true`                 | Learn from confident Jev results                      |
|             | `train_interval_seconds`| `3600`                 | How often `serve` retrains; `0` disables              |

### Allowlist (advanced)

The allowlist prevents a move only when the sender address or domain matches
**and** a trusted `Authentication-Results` header (from `trusted_authserv_id`)
reports DMARC pass. Proton does not document that it adds or cleans these
headers, so configure this only if you have independently verified that the
named receiver is trusted and replaces forged headers. Missing or untrusted
authentication evidence never prevents a move.

The local gate's known-correspondent check uses the same trusted DMARC pass.
Without `trusted_authserv_id`, both header checks are skipped. A contact whose
account is compromised can still pass these checks.

### Mailbox resets

If the mailbox identity (IMAP UIDVALIDITY) changes, the service records a new
baseline instead of reprocessing or moving old messages. Use a bounded
`backfill` if you want to assess messages that arrived during the reset.

## Development

Tests use synthetic `.eml` files and fake IMAP/TypeSafe clients only:

```sh
python -m pytest
python -m ruff check src tests
```

The tests do not connect to Proton Mail Bridge, access a real mailbox, call
TypeSafe, move messages, or activate a LaunchAgent.

The macOS app has its own Swift tests (`cd macos && swift test`). For its build
scripts, see [docs/macos-app.md](docs/macos-app.md).

## License

[MIT](LICENSE)

## AI contribution attribution

Parts of this project were developed with AI assistance. AI-assisted commits
include a trailer in this format:

    Assisted-by: AGENT_NAME:MODEL_VERSION [TOOL1] [TOOL2]

`AGENT_NAME` is the AI tool and `MODEL_VERSION` is the specific model. The
optional tools are specialized analysis tools; basic development tools such as
git, compilers and editors are not listed.

Example: `Assisted-by: Claude:claude-3-opus coccinelle sparse`
