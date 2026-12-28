# 0027: Update an export in place (`messages --update DIR`)

- **Status:** Accepted
- **Date:** 2026-12-28
- **Decided by:** the user (the behaviour, P37); the details were delegated to Claude

## Context

The user keeps several exports in their own folders and wants to add only what is new to each of them, so that every folder stays one continuous export. Discoop up to 1.1.0 could not do that `[VERIFIED]` (tests against the old code):

1. An export into a folder that already holds one replaces `messages.md`, `messages.jsonl`, `channels/*.md` and `manifest.json` with the messages of that run. Only `files/` stays.
2. `--since-last --out <existing export>` lost data without a word: the history was replaced by the news, the file of a channel without news was deleted, and without any news the export became empty. `discoop agent-guide` recommended exactly that command.
3. A normal export saves no sync state, so the first `--since-last` after it fetched only 24 hours and left a gap.
4. The state of `--since-last` ([ADR 0020](0020-since-last.md)) belongs to an account and a channel, not to a folder. Two folders with the same channel make gaps in each other.

The only safe way was to download the whole period again.

## Options

1. **Update in place from what the export itself holds (`--update DIR`).** Chosen.
2. **Let `--since-last --out` append.** Rejected: its state does not belong to the folder (point 4), and the exports made before have none (point 3).
3. **Let a normal export create `sync-state.json` too.** Rejected: the state would still not belong to a folder, a folder that is copied, restored or moved to another computer would not match it, and existing exports would have none.
4. **Append only the new text to the files.** Rejected: threads are nested in their channel, so new messages belong into the middle of the files, and headers, counts and parts change anyway.
5. **Skip channels by `last_message_id`, as `--since-last` does.** Rejected: it saves one request per channel, but a stale value would leave a gap in a channel nobody would notice.

## Decision

**The command.** `discoop messages --update DIR [--overlap SPAN]`. Channels, start and options (threads, files, system messages, size limits) come from the export. Options that would contradict it are refused with exit code 8 before the first request.

**The export is the state.** `messages.jsonl` and `manifest.json` say how far each channel and thread reaches. Therefore a normal export still creates no `sync-state.json`, and exports of 1.0.0 and 1.1.0 can be updated too; what their `messages.jsonl` lacks (tags, thread names and times) is read from their Markdown.

**What is read:**
- Every channel, always. A channel and a thread continue from their last message ID + 1; one without any message in the export is read from the start of the window.
- Threads are looked for from the last moment up to which the channel is known to be complete, minus one hour. That moment is `read_to` of the manifest, but never later than the newest message the export has of the channel: `read_to` comes from the clock of the computer, message IDs carry the time of Discord. A clock that was ahead would otherwise hide replies for good.
- If something could not be read, `read_to` does not move, the exit code is 9, and the next update looks for it again.

**Merging.** By message ID, the version read now wins, nothing is ever dropped. The result is the export a full download of the whole period would give, apart from what is said under "Known limits".

**`--overlap SPAN` is optional.** A plain update does not see later edits, reactions, pins and renamed authors of messages it already has. With an overlap the last SPAN of the export is read again and replaced. Messages deleted on Discord stay in the export in both cases.

**Never a silent gap:**
- `--max-messages` protects against a run that never ends. If an update reaches it, it stops with exit code 1 and changes nothing, because the messages before the limit would be missing. A higher limit continues.
- A channel that cannot be read any more keeps its content (exit code 9).
- If Discord returns nothing at all where there must be something (as it does without the Read Message History permission), that is a warning and exit code 9, not "nothing new".
- Before an update is published, the export must still be the one that was read (another computer may have changed a shared folder), and the finished `messages.jsonl` is read back from the disk: every message the export had must be there and none twice. Otherwise the export stays as it is.
- Only one run at a time can write to a target. A lock of the operating system (`src/discoop/lock.py`) refuses the second one.

**What is refused:** a zip (files inside cannot be replaced safely in place; unpack it and update the folder), an export made with `--last` (it has no fixed start), an unfinished or damaged export, an export without any channel, and an export that a normal one was just replacing when it was interrupted (its messages and its manifest do not belong together).

**`--since-last` into an existing export is refused** (exit code 8, before the first request) and points to `--update`. With a new target it works as before.

**A normal export into an existing one still replaces it, with a warning** before the first request if something would be left out: an earlier start or a later end, channels, threads, system messages, more messages than `--max-messages` allows. A second warning comes if a channel of the old export could not be read this time. It warns instead of failing because replacing is a legitimate wish and scripts rely on it.

**Deviations from the first design,** made while implementing and reviewing it, all towards the safer side:
- A channel or thread without a message in the export is read from the start of the window instead of from `read_to`: no more requests, and it also finds what a lost permission had hidden.
- Threads are looked for from the newest known message, not only from `read_to` (see above).
- Overlap counts from the later of `read_to` and the last message, so an old problem does not make it read everything again.
- An explicit `--threads` on an export made with `--no-threads` is refused instead of ignored: with `--plain` nobody would see a note.
- A normal export with a thread problem says `partial: true` in its manifest too.

## Consequences

- New manifest fields: `channels[].read_to`, `channels[].own_truncated`, `channels[].thread_list`, `query.max_tokens`, `first_created` and `updates`; `messages.jsonl` has `started_thread` ([design.md, section 6.3](../design.md#63-where-output-goes-console-folder-zip)). Older exports without them are accepted.
- An update costs at least one request per text channel and two per channel with threads (the lists of active and of archived threads), plus the threads with something new.
- **Known limits:**
  - Later changes of old messages are only seen with `--overlap`, deletions never.
  - With `--no-threads`, a thread opened later on an old message is only seen with an `--overlap` that reaches that message.
  - An old thread keeps its old name and tags until it is active again.
  - 1.0.0 and 1.1.0 did not record threads they could not read. If such a run ended with exit code 9, one update with an `--overlap` back to its start finds them.
  - An export made with `--since-last` lacks the channels that had no news then. The first update says which it has.
  - A channel or thread whose messages were all deleted on Discord looks like one without permission: exit code 9 on each update. The same for an attachment that is gone for good.
  - An update that continues an interrupted one reaches only until that one began, and says so. Run it once more.
  - The lock holds on one computer. If two computers update a shared folder at once, the check before publishing finds it unless both publish in the same moment.
  - An export of 1.0.0 or 1.1.0 does not say how large its `parts/` may be. The size of the largest part is taken; `--max-tokens` sets another one.
  - If an update with `--overlap` of such an export is interrupted while it is being published, the next one may only approximate names, tags and times of threads (one warning). No message is lost.
  - An interrupted normal export that was replacing an export is recognised by its `<DIR>.partial` folder. If that folder is deleted by hand, the mix of old and new files cannot be noticed.
  - A thread for which Discord gives no last message is only found by the time it was created. `[ASSUMPTION]` Discord gives it for every thread that has messages.
  - With `--plain` and `--agent` notes are hidden, warnings are not: "No new messages" is only said in the human mode, there it is `new_messages: 0`.
  - The TUI has no `--update`.
- `[ASSUMPTION]` Never tried on real Discord, a real export of the user, a synchronized folder (Google Drive), Windows or macOS. Verified with a fake server on Linux only.
