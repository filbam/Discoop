"""An export that is there already: reading it back, and merging newer messages into it (`messages --update DIR`).

No network and no writing here: `service` asks this module what the folder holds and from where to go on, fetches the
newer messages, merges them channel by channel (`merge`) and hands the merged channels to `export.ExportWriter`, which
puts them in place of the old ones when all of them are done.

What is read
------------
- `manifest.json`: what was asked for, how many messages there should be, and how far each channel is complete,
- `messages.jsonl`: the messages. It must hold at least what the manifest counts. More is fine: a crash in the middle
  of publishing leaves a new messages.jsonl next to an old manifest, and the next update recovers from that,
- `channels/<folder>.md`, only for an export of 1.1.0 or older (or after such a crash). messages.jsonl has everything
  messages.md shows except the name and the message count in a `[thread]` line, the header of a thread (created, last
  activity, archived, locked) and which part of a channel was cut short. Newer exports store these too
  (`started_thread` in messages.jsonl, `thread_list` and `own_truncated` in the manifest); for an older one
  `_Markdown` finds them by walking through the file next to the messages that are known. If that fails (somebody
  edited the file) they are approximated and the user is told; it is never a reason to refuse.

From where an update goes on
----------------------------
A channel or a thread that has messages in the export goes on after the last of them. One that has none is read from
the start of the export's window: that costs no request more than any later start (nothing is there in between) and
cannot miss anything. Threads are looked for from `read_to`, up to when the channel AND its threads are known to be
complete. An export of 1.1.0 or older does not record it: then it is the end of the export, `end`.
`read_to` comes from the clock of the computer, which may have been wrong. The IDs of the messages carry Discord's own
time, so the newest message of the channel tells up to when it was read for sure: threads are looked for from the
earlier of the two (`SavedChannel.known_to`).
"""

import json
import re
import zipfile
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta, tzinfo
from pathlib import Path
from typing import Any

from discoop import export, tokens
from discoop.errors import DiscoopError, ExitCode
from discoop.models import (
    Attachment,
    Author,
    Channel,
    ChannelMessages,
    ForumTag,
    Link,
    Message,
    Reaction,
    ReplyTo,
    Server,
    StartedThread,
    Thread,
)
from discoop.render import text
from discoop.snowflake import Window, from_time, localize, to_local, to_time

# Threads are looked for from a little before the moment up to which they are known: the thread list comes from a search
# index that may lag behind [ASSUMPTION]. Without the margin a reply of that moment would never be found: the thread
# would not count as active since then.
SEARCH_MARGIN = timedelta(hours=1)
_PUBLIC_THREAD = 11
_TAG = "name:"  # the ID of a forum tag of which the export only has the name

Warn = Callable[[str], None]


@dataclass(frozen=True)
class SavedChannel:
    """A channel as the export holds it, with its threads, ready to be written again exactly as it is."""

    result: ChannelMessages
    folder: str | None  # the name in files/<folder> and channels/<folder>.md; None: the manifest does not know it
    read_to: datetime | None  # the channel and its threads are complete up to then; None: not even from the start

    def thread(self, thread_id: str) -> ChannelMessages | None:
        return next((t for t in self.result.threads if t.channel.id == thread_id), None)

    @property
    def newest(self) -> datetime | None:
        """The time of the newest message of the channel and its threads, by Discord's clock (from its ID)."""
        ids = [int(part.messages[-1].id) for part in self.result.parts() if part.messages]
        return to_time(max(ids)) if ids else None

    @property
    def known_to(self) -> datetime | None:
        """Up to when the channel and its threads are complete for sure: `read_to`, but not after the newest message.

        `read_to` comes from the clock of the computer. If that was ahead of Discord's at the last run, the replies
        between the real time and that clock would never be looked for. Where the clock was right the difference costs
        next to nothing: no thread was active between the two. None: nothing is certain, not even from the start.
        """
        newest = self.newest
        return None if self.read_to is None or newest is None else min(self.read_to, newest)


@dataclass(frozen=True)
class ExistingExport:
    path: Path
    channels: Mapping[str, SavedChannel]  # by ID, those the export holds
    targets: tuple[str, ...]  # IDs of all channels it was made of, in order, also of those that were skipped
    servers: tuple[str, ...]
    start: datetime | None  # None: the whole history
    end: datetime  # up to when the export reaches
    max_messages: int | None
    include_system: bool
    files: bool
    max_file_size: int | None  # bytes; None: no limit
    threads: bool
    max_tokens: int | None  # the size of its parts/, None without them
    max_tokens_guessed: bool  # an older export does not record it: it is the size of the largest part
    first_created: str
    updates: tuple[Mapping[str, Any], ...]
    digest: str  # SHA-256 of manifest.json
    records_reading: bool  # False: made by 1.1.0 or older, which did not record threads that could not be read
    since_last: bool  # made with --since-last and not updated yet

    @property
    def message_count(self) -> int:
        return sum(channel.result.total_messages for channel in self.channels.values())

    def update(self, overlap: timedelta | None) -> export.Update:
        """What the writer has to know to continue this export."""
        folders = {i: channel.folder for i, channel in self.channels.items() if channel.folder is not None}
        messages = frozenset(
            (channel_id, None if part is channel.result else part.channel.id, message.id)
            for channel_id, channel in self.channels.items()
            for part in channel.result.parts()
            for message in part.messages
        )
        return export.Update(
            self.digest, self.end, self.first_created, self.updates, folders, self.servers, overlap, messages
        )


# --- from where to go on ------------------------------------------------------------------------------


def window_after(
    saved: Sequence[Message], read_to: datetime | None, window: Window, overlap: timedelta | None
) -> Window:
    """The window of the messages an update fetches from a channel or a thread, inside `window` (the whole merged one).

    `saved` are its messages in the export: the update goes on after the last one (exclusive), with `overlap` it also
    reads that much of the export again. Without any the whole window is read (see the module docstring).
    """
    if not saved:
        return window
    lowest = int(saved[-1].id) + 1
    if overlap is not None:
        complete_to = saved[-1].time if read_to is None else max(read_to, saved[-1].time)
        lowest = min(lowest, from_time(_earlier(complete_to, overlap, window.start)))
    return Window(to_time(lowest), window.end, min_id=lowest)


def search_window(saved: SavedChannel, window: Window, overlap: timedelta | None) -> Window:
    """The window in which an update looks for active threads of a channel.

    It begins at `SavedChannel.known_to`, and with an `overlap` at least that much before `read_to`.
    """
    known_to = saved.known_to
    if saved.read_to is None or known_to is None:
        return window
    since = min(known_to, _earlier(saved.read_to, overlap or timedelta(), window.start))
    return Window(_earlier(since, SEARCH_MARGIN, window.start), window.end)


def _earlier(when: datetime, span: timedelta, floor: datetime | None) -> datetime:
    """`when` minus `span`, but not before `floor` (None: not before Discord existed)."""
    earliest = to_time(0) if floor is None else floor
    return when - span if when - earliest > span else earliest


# --- merging ------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Merged:
    result: ChannelMessages
    new: int  # messages the export did not have
    replaced: int  # messages it had, taken in the version read now


def merge(saved: SavedChannel, fetched: ChannelMessages, listed: Sequence[Thread]) -> Merged:
    """The channel as the export holds it, together with what was fetched now.

    Messages are merged by ID, the version read now wins, and nothing is ever dropped: a message Discord does not
    return any more stays. `listed` are the threads Discord listed now, also those without a new message: they bring
    fresh metadata, and the `[thread]` line of the message that started them. Threads keep their order; a new one goes
    before the first that was created later, where a full export has it.
    """
    before = saved.result
    fresh = {thread.id: thread for thread in listed}
    messages, new, replaced = _merge_messages(before.messages, fetched.messages, fresh)
    read = {thread.channel.id: thread for thread in fetched.threads}
    threads: list[ChannelMessages] = []
    for old in before.threads:
        found = read.pop(old.channel.id, None)
        items, added, again = _merge_messages(old.messages, found.messages if found else (), {})
        new, replaced = new + added, replaced + again
        thread = replace(old, server=fetched.server, messages=items)
        info = fresh.get(old.channel.id)
        if info is not None:
            thread = replace(thread, channel=info.as_channel(fetched.server.id), thread=info)
        threads.append(thread)
    for added_thread in sorted(read.values(), key=_age):
        new += len(added_thread.messages)
        later = (n for n, other in enumerate(threads) if _age(other) > _age(added_thread))
        threads.insert(next(later, len(threads)), added_thread)
    # The tags of a thread that was not listed now are only known by name, as tags of the saved channel.
    tags = (*fetched.channel.available_tags, *before.channel.available_tags)
    result = ChannelMessages(
        fetched.server,
        replace(fetched.channel, available_tags=tags),
        messages,
        before.truncated or fetched.truncated,
        threads=tuple(threads),
    )
    return Merged(result, new, replaced)


def _merge_messages(
    old: Sequence[Message], fetched: Sequence[Message], listed: Mapping[str, Thread]
) -> tuple[tuple[Message, ...], int, int]:
    """Both by ID, the fetched version first; how many are new, and how many of the old ones were replaced."""
    messages = {m.id: _refresh_started(m, listed.get(m.id)) for m in old}
    known = len(messages)
    messages |= {m.id: m for m in fetched}
    new = len(messages) - known
    return tuple(sorted(messages.values(), key=lambda m: int(m.id))), new, len(fetched) - new


def _refresh_started(message: Message, thread: Thread | None) -> Message:
    """A thread started from a message has the ID of the message: its name and size may have changed, or it was only
    opened after the message had been exported."""
    if thread is None:
        return message
    count = thread.message_count
    if count is None and message.thread is not None:
        count = message.thread.message_count
    return replace(message, thread=StartedThread(thread.id, thread.name, count))


def _age(thread: ChannelMessages) -> tuple[datetime, int]:
    """Threads are in the order of this key in an export (`service`)."""
    created = thread.thread.created if thread.thread is not None else to_time(thread.channel.id)
    return created, int(thread.channel.id)


# --- reading an export ---------------------------------------------------------------------------------


def holds_export(path: Path, as_zip: bool) -> bool:
    """True if an export (complete or not) is at the target of `--out` or `--zip`."""
    return _manifest_at(path, as_zip) is not None


def read(path: Path, *, tz: tzinfo | None = None, on_warning: Warn | None = None) -> ExistingExport:
    """The export in the folder `path`. Raises DiscoopError (BAD_ARGS) if it cannot be updated, with the reason."""
    raw = _manifest_bytes(path)
    data = json.loads(raw)
    if path.name.endswith(export.STAGING_SUFFIX) or data.get("complete") is not True:
        raise _refusal(
            f"{path} is an unfinished export.",
            "Run the command that began it again, it continues there. Only a finished export can be updated.",
        )
    try:
        request, query = data["request"], data["query"]
        if request["last"] is not None:
            raise _refusal(
                f"{path} was made with --last {request['last']}: it has no fixed start, so it cannot be continued.",
                "Export again with --from (for example --from 30d), then update that export.",
            )
        created = _time(data["created"])
        end = min(_time(request["to"]), created)
        start = None if request["from"] is None else _time(request["from"])
        entries = {_id(item["channel"]["id"]): _Entry.parse(item, end) for item in data["channels"]}
        targets = [_id(i) for i in request["channels"]]
        if not targets and not entries:
            raise _refusal(
                f"The export in {path} has no channel, so there is nothing to continue.",
                "--since-last leaves out the channels without news. Export the channels with --from to a new folder.",
            )
        _refuse_half_replaced(path)
        found = _read_messages(path)
        channels = _saved_channels(path, entries, found, tz, on_warning)
        since_last = _flag(request["since_last"])
        if since_last and start is not None:  # each channel began after its last sync, not at `from`
            times = [m.time for channel in channels.values() for part in channel.result.parts() for m in part.messages]
            start = min([start, *times, *(channel.read_to for channel in channels.values() if channel.read_to)])
        max_tokens, guessed = _parts_size(path, query)
        return ExistingExport(
            path=path,
            channels=channels,
            targets=tuple(dict.fromkeys([*targets, *channels])),
            servers=tuple(_id(i) for i in request["servers"]),
            start=start,
            end=end,
            max_messages=_number_or_none(request["max_messages"]),
            include_system=_flag(request["include_system"]),
            files=_flag(request["files"]),
            max_file_size=_number_or_none(request["max_file_size"]),
            threads=_flag(request["threads"]),
            max_tokens=max_tokens,
            max_tokens_guessed=guessed,
            first_created=_text(data.get("first_created", data["created"])),
            updates=tuple(dict(item) for item in data.get("updates", ())),
            digest=export.digest(raw),
            records_reading=all("read_to" in item for item in data["channels"]),
            since_last=since_last,
        )
    except (KeyError, TypeError, ValueError, AttributeError) as e:
        raise _damaged(path, f"manifest.json does not say what an update needs ({type(e).__name__}: {e})") from e


def _manifest_bytes(path: Path) -> bytes:
    """manifest.json of a folder that is an export; anything else is refused."""
    staging = export.staging_path(path)
    if not path.exists():
        if _manifest_at(staging, False) is not None:
            raise _refusal(
                f"There is no finished export in {path}, only an unfinished one in {staging}.",
                "Run the command that began it again, it continues there. Only a finished export can be updated.",
            )
        raise _refusal(f"{path} does not exist.", "Give --update the folder of an export made with --out.")
    if not path.is_dir():
        if zipfile.is_zipfile(path):
            raise _refusal(
                f"--update works on a folder export only, and {path} is a zip.",
                "Export again with --zip, or unpack the zip and update the folder.",
            )
        raise _refusal(f"{path} is a file.", "Give --update the folder of an export made with --out.")
    if _manifest_at(path, False) is None:
        raise _refusal(
            f"{path} is not a discoop export: it has no manifest.json of one.",
            "Give --update the folder of an export made with --out.",
        )
    return (path / export.MANIFEST).read_bytes()


def _half_replaced_by(path: Path) -> dict[str, Any] | None:
    """The manifest of a run that was interrupted while it replaced the export in `path`, if messages.jsonl there is
    the one of that run already (it is gone from the staging folder) while manifest.json is still the old one."""
    staging = export.staging_path(path)
    data = _manifest_at(staging, False)
    if data is None or data.get("complete") is not False or not isinstance(data.get("offsets"), dict):
        return None
    moved = data["offsets"].get(export.MESSAGES_JSONL) and not (staging / export.MESSAGES_JSONL).exists()
    return data if moved else None


def _refuse_half_replaced(path: Path) -> None:
    """Refuse an export a normal one was just replacing. The counts cannot tell: the new run may have more messages
    but begin later. An update that stopped there is fine: it has everything the export had."""
    data = _half_replaced_by(path)
    if data is not None and "first_created" not in data:
        raise _refusal(
            f"{path} is half replaced: a normal export into it was interrupted at the very end, so its messages and"
            " its manifest.json do not belong together.",
            "Run that export (messages ... --out) again to finish it, then update it.",
        )


def _refusal(message: str, hint: str) -> DiscoopError:
    return DiscoopError(ExitCode.BAD_ARGS, message, hint)


def _damaged(path: Path, reason: str) -> DiscoopError:
    return _refusal(
        f"The export in {path} is damaged: {reason}.",
        "It cannot be updated without a risk of losing messages. Restore it from a copy, or export again to a new"
        " folder.",
    )


@dataclass(frozen=True)
class _Entry:
    """A channel in `channels` of the manifest."""

    server: Server
    channel: Channel
    messages: int
    thread_messages: int
    truncated: bool  # the channel or one of its threads
    own_truncated: bool | None  # None: not recorded
    folder: str
    read_to: datetime | None
    threads: Mapping[str, tuple[Thread, bool]]  # by ID, with `truncated`; without tags

    @classmethod
    def parse(cls, item: Mapping[str, Any], end: datetime) -> "_Entry":
        server = Server(_id(item["server"]["id"]), _text(item["server"]["name"]))
        channel = Channel(_id(item["channel"]["id"]), server.id, _text(item["channel"]["name"]), 0)
        folder = _text(item["folder"]).removeprefix(f"{export.FILES_DIR}/")
        if folder in ("", ".", "..") or "/" in folder or "\\" in folder:
            raise ValueError(f"{folder!r} is no folder name")
        read_to = end
        if "read_to" in item:
            read_to = None if item["read_to"] is None else _time(item["read_to"])
        truncated = _flag(item["truncated"])
        own = _flag(item["own_truncated"]) if "own_truncated" in item else None
        if own is None and (not truncated or not item.get("threads")):
            own = truncated
        threads: dict[str, tuple[Thread, bool]] = {}
        for entry in item.get("thread_list", ()):
            if entry["created"] is None or entry["last_activity"] is None:
                continue
            thread = Thread(
                _id(entry["id"]),
                channel.id,
                _text(entry["name"]),
                _number(entry["type"]),
                _time(entry["created"]),
                _time(entry["last_activity"]),
                archived=_flag(entry["archived"]),
                locked=_flag(entry["locked"]),
                message_count=_number_or_none(entry["message_count"]),
            )
            threads[thread.id] = (thread, _flag(entry["truncated"]))
        return cls(
            server,
            channel,
            _number(item["messages"]),
            _number(item.get("thread_messages", 0)),
            truncated,
            own,
            folder,
            read_to,
            threads,
        )


def _parts_size(path: Path, query: Mapping[str, Any]) -> tuple[int | None, bool]:
    """`--max-tokens` of the export, and whether it had to be guessed from its parts (1.1.0 and older)."""
    if "max_tokens" in query:
        return _number_or_none(query["max_tokens"]), False
    parts = sorted((path / export.PARTS_DIR).glob("part-*.md"))
    sizes = [tokens.estimate_tokens(part.read_bytes().decode("utf-8", errors="replace")) for part in parts]
    return (max(1, *sizes), True) if sizes else (None, False)


# --- messages.jsonl ------------------------------------------------------------------------------------


@dataclass
class _Place:
    """The messages of a channel or a thread as they stand in messages.jsonl."""

    name: str
    messages: dict[str, Message] = field(default_factory=dict)
    tags: tuple[str, ...] = ()

    def sorted(self) -> tuple[Message, ...]:
        return tuple(sorted(self.messages.values(), key=lambda m: int(m.id)))


@dataclass
class _Found:
    """A channel in messages.jsonl."""

    server: Server
    own: _Place
    threads: dict[str, _Place] = field(default_factory=dict)  # in the order of the file
    unnamed: set[str] = field(default_factory=set)  # own messages that started a thread the file does not name


def _read_messages(path: Path) -> dict[str, _Found]:
    file = path / export.MESSAGES_JSONL
    try:
        raw = file.read_bytes()
    except OSError as e:
        raise _damaged(path, f"messages.jsonl cannot be read ({type(e).__name__})") from e
    found: dict[str, _Found] = {}
    for number, line in enumerate(raw.split(b"\n"), 1):  # only \n: a message may hold other line separators
        if not line.strip():
            continue
        try:
            _add_line(found, json.loads(line.decode("utf-8")))
        except (KeyError, TypeError, ValueError, AttributeError) as e:
            raise _damaged(path, f"line {number} of messages.jsonl is not a message") from e
    return found


def _add_line(found: dict[str, _Found], item: Mapping[str, Any]) -> None:
    message = _message(item)
    channel_id, name = _id(item["channel"]["id"]), _text(item["channel"]["name"])
    server = Server(_id(item["server"]["id"]), _text(item["server"]["name"]))
    channel = found.setdefault(channel_id, _Found(server, _Place(name)))
    place = channel.own
    if item["thread"] is not None:
        thread = item["thread"]
        tags = tuple(_text(tag) for tag in thread["tags"])
        place = channel.threads.setdefault(_id(thread["id"]), _Place(_text(thread["name"]), tags=tags))
    elif message.thread is not None and "started_thread" not in item:
        channel.unnamed.add(message.id)
    place.messages[message.id] = message


def _message(item: Mapping[str, Any]) -> Message:
    """The reverse of `render.jsonout.message`. An export of 1.1.0 or older only says that a thread was started."""
    author, reply = item["author"], item["reply_to"]
    started = item["started_thread"] if "started_thread" in item else {"id": item["id"], "name": ""}
    return Message(
        id=_id(item["id"]),
        type=_number(item["type"]),
        time=_time(item["time"]),
        edited=None if item["edited"] is None else _time(item["edited"]),
        author=Author(_text(author["id"]), _text(author["name"]), _text(author["username"]), _flag(author["bot"])),
        text=_text(item["text"]),
        reply_to=None
        if reply is None
        else ReplyTo(_text(reply["id"]), _text_or_none(reply["author"]), _text_or_none(reply["text"])),
        attachments=tuple(
            Attachment(
                _text(a["id"]),
                _text(a["filename"]),
                _text_or_none(a["type"]),
                _number(a["size"]),
                _text(a["url"]),
                _text_or_none(a["path"]),
            )
            for a in item["attachments"]
        ),
        links=tuple(
            Link(
                _text(link["kind"]),
                _text_or_none(link["url"]),
                _text_or_none(link["title"]),
                _text_or_none(link["description"]),
            )
            for link in item["links"]
        ),
        reactions=tuple(
            Reaction(_text(r["emoji"]), _number(r["count"]), _number(r["super"])) for r in item["reactions"]
        ),
        stickers=tuple(_text(sticker) for sticker in item["stickers"]),
        pinned=_flag(item["pinned"]),
        forwarded=_flag(item["forwarded"]),
        thread=StartedThread(_id(started["id"]), _text(started["name"]), _number_or_none(started.get("message_count")))
        if _flag(item["has_thread"])
        else None,
    )


def _text(value: Any) -> str:
    if not isinstance(value, str):
        raise TypeError(f"{value!r} is not a text")
    return value


def _text_or_none(value: Any) -> str | None:
    return None if value is None else _text(value)


def _id(value: Any) -> str:
    if not (_text(value).isascii() and value.isdigit()):
        raise ValueError(f"{value!r} is not an ID")
    return value


def _number(value: Any) -> int:
    if not isinstance(value, int) or isinstance(value, bool):
        raise TypeError(f"{value!r} is not a number")
    return value


def _number_or_none(value: Any) -> int | None:
    return None if value is None else _number(value)


def _flag(value: Any) -> bool:
    if not isinstance(value, bool):
        raise TypeError(f"{value!r} is not true or false")
    return value


def _time(value: Any) -> datetime:
    when = datetime.fromisoformat(_text(value))
    if when.tzinfo is None:
        raise ValueError(f"{value!r} has no time zone")
    return when


# --- both together -------------------------------------------------------------------------------------


def _saved_channels(
    path: Path,
    entries: Mapping[str, _Entry],
    found: Mapping[str, _Found],
    tz: tzinfo | None,
    on_warning: Warn | None,
) -> dict[str, SavedChannel]:
    """The channels of the manifest, then those only messages.jsonl has (a crash before the manifest was replaced)."""
    zone = _Zone(tz, [m.time for item in found.values() for m in _all_messages(item)])
    channels: dict[str, SavedChannel] = {}
    for channel_id in dict.fromkeys([*entries, *found]):
        entry, item = entries.get(channel_id), found.get(channel_id)
        if entry is not None:
            own = len(item.own.messages) if item else 0
            nested = sum(len(place.messages) for place in item.threads.values()) if item else 0
            if own < entry.messages or nested < entry.thread_messages:
                raise _damaged(
                    path,
                    f"messages.jsonl has {own + nested} messages of #{entry.channel.name}, manifest.json counts"
                    f" {entry.messages + entry.thread_messages}",
                )
        if item is None:
            assert entry is not None
            result = ChannelMessages(entry.server, entry.channel, (), truncated=entry.truncated)
            channels[channel_id] = SavedChannel(result, entry.folder, entry.read_to)
            continue
        result = _rebuild(path, channel_id, item, entry, zone, on_warning)
        channels[channel_id] = SavedChannel(result, entry.folder if entry else None, entry.read_to if entry else None)
    return channels


def _all_messages(item: _Found) -> Iterable[Message]:
    for place in (item.own, *item.threads.values()):
        yield from place.messages.values()


def _rebuild(
    path: Path, channel_id: str, item: _Found, entry: _Entry | None, zone: "_Zone", on_warning: Warn | None
) -> ChannelMessages:
    """A channel with its threads, as it was handed to the writer of the export."""
    known = dict(entry.threads) if entry else {}
    own_truncated = entry.own_truncated if entry else False
    messages = item.own.sorted()
    lost = None
    if item.unnamed or own_truncated is None or any(thread_id not in known for thread_id in item.threads):
        lost = _from_markdown(path, item, entry, messages)
        if lost is None and on_warning is not None:
            on_warning(
                f"{export.CHANNELS_DIR}/ and {export.MESSAGES_MD} do not show #{item.own.name} the way discoop wrote it"
                " (edited or missing?). All messages are kept, but some details of its threads (names in [thread]"
                " lines, times, archived, locked) are not known any more and are written as well as possible."
            )
    if item.unnamed:
        messages = tuple(_name_started(m, item, lost) if m.id in item.unnamed else m for m in messages)
    threads = []
    for thread_id, place in item.threads.items():
        posts = place.sorted()
        if thread_id in known:
            thread, truncated = known[thread_id]
        else:
            thread, truncated = _thread_of(channel_id, thread_id, place, posts, lost, zone)
        thread = replace(thread, applied_tags=tuple(_TAG + name for name in place.tags), last_message_id=posts[-1].id)
        nested = replace(thread, name=place.name).as_channel(item.server.id)
        threads.append(ChannelMessages(item.server, nested, posts, truncated, thread=replace(thread, name=place.name)))
    if own_truncated is None:  # `entry.truncated` says that something was cut short, not what
        own_truncated = lost.own_truncated if lost else True
    names = dict.fromkeys(name for place in item.threads.values() for name in place.tags)
    channel = Channel(
        channel_id,
        item.server.id,
        item.own.name,
        0,
        available_tags=tuple(ForumTag(_TAG + name, name) for name in names),
    )
    return ChannelMessages(item.server, channel, messages, own_truncated, threads=tuple(threads))


def _name_started(message: Message, item: _Found, lost: "_Markdown | None") -> Message:
    name, count = "", None
    if lost is not None:
        name, count = lost.started[message.id]
    elif message.id in item.threads:  # the thread itself is in the export
        name = item.threads[message.id].name
    return replace(message, thread=StartedThread(message.id, name, count))


def _thread_of(
    channel_id: str, thread_id: str, place: _Place, posts: Sequence[Message], lost: "_Markdown | None", zone: "_Zone"
) -> tuple[Thread, bool]:
    """The metadata of a thread the manifest does not have: from its header, else from the IDs and the messages."""
    first, last = to_time(thread_id), to_time(posts[-1].id)
    header = lost.headers[thread_id] if lost is not None else None
    if header is None or header.created is None or header.last_activity is None:
        created = min(first, to_time(posts[0].id))
        thread = Thread(thread_id, channel_id, place.name, _PUBLIC_THREAD, created, max(created, last))
        return thread, header is not None and header.truncated
    thread = Thread(
        thread_id,
        channel_id,
        place.name,
        _PUBLIC_THREAD,
        zone.time(header.created, first),
        zone.time(header.last_activity, last),
        archived=header.archived,
        locked=header.locked,
    )
    return thread, header.truncated


class _Zone:
    """Turns the times shown in a thread header (minutes, no zone) back into real ones."""

    def __init__(self, tz: tzinfo | None, known: Sequence[datetime]) -> None:
        self.tz = tz
        self.known = known  # times in the zone the export was written in, from messages.jsonl
        self.same = all(to_local(when, tz).utcoffset() == when.utcoffset() for when in known)

    def time(self, shown: datetime, likely: datetime) -> datetime:
        """`likely` is what the time was made from in most cases (the ID of the thread, its last message): it is
        exact, so it is taken if it shows the same minute."""
        if self.same:
            zone, when = self.tz, localize(shown, self.tz)
        else:  # the export was written in another zone: its offset at the message next to that time
            zone = min(self.known, key=lambda when: abs(when.replace(tzinfo=None) - shown)).tzinfo
            when = shown.replace(tzinfo=zone)
        matches = to_local(likely, zone).replace(second=0, microsecond=0, tzinfo=None) == shown
        return likely if matches else when.astimezone(UTC)


# --- what only the Markdown has ------------------------------------------------------------------------

_MINUTE = r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}"
_CUT = r"( \| truncated: yes \(--max-messages .*\))?"
_RANGE = re.compile(rf"range: .*?{_CUT}")
_HEADER = re.compile(
    rf"(?:created: ({_MINUTE}) \| last activity: ({_MINUTE}) \| )?messages: \d+ \| files: \d+(?: \| tags: .*?)?"
    rf"( \| archived: yes)?( \| locked: yes)?{_CUT}"
)
_STARTED = re.compile(r'- \[thread\] "(.*)"(?: (\d+) messages)?')
_CHANNEL_HEADING = re.compile(r"# .*")
_NEAR = 2  # how many lines further the next message starts: 1, the blank line, in a file nobody touched

_Wanted = str | re.Pattern[str]


@dataclass
class _Header:
    created: datetime | None  # as shown: local time, minutes
    last_activity: datetime | None
    archived: bool
    locked: bool
    truncated: bool


class _Markdown:
    """What the Markdown of a channel says that messages.jsonl does not (exports of 1.1.0 and older).

    The messages are known, so each is rendered again, with the UTC offset it was written with, and looked up in the
    file after the one before it. Only the `[thread]` line of a message, the header line of a thread and the one of the
    channel are not known: these are read. So a message text that looks like one of them cannot be taken for it. Other
    lines in between are skipped: after a crash in the middle of publishing the file may be newer than messages.jsonl.
    """

    def __init__(self, lines: Sequence[str], link_prefix: str) -> None:
        self.lines = lines
        self.link_prefix = link_prefix
        self.at = 0
        self.own_truncated = False
        self.started: dict[str, tuple[str, int | None]] = {}
        self.headers: dict[str, _Header] = {}

    def walk(self, heading: _Wanted, item: _Found, messages: Sequence[Message]) -> bool:
        """Read the section of a channel; False if a message or a thread is not found where it should be."""
        found = self._find([heading, _RANGE, ""])
        if found is None:
            return False
        self.own_truncated = found[1] is not None
        if not all(self._message(message) for message in messages):
            return False
        for thread_id, place in item.threads.items():
            found = self._find([*f'## thread "{place.name}"'.split("\n"), _HEADER, ""])
            if found is None:
                return False
            times = [None if shown is None else datetime.fromisoformat(shown) for shown in found.group(1, 2)]
            self.headers[thread_id] = _Header(times[0], times[1], *(flag is not None for flag in found.group(3, 4, 5)))
            if not all(self._message(message) for message in place.sorted()):
                return False
        return True

    def _message(self, message: Message) -> bool:
        """Go past a message; if it started a thread, remember what its `[thread]` line says."""
        if message.thread is not None:
            found = self._find(self._with_thread(message))
            if found is not None:
                self.started[message.id] = (found[1], None if found[2] is None else int(found[2]))
            return found is not None
        plain: list[_Wanted] = [*text.message_lines(message, message.time.tzinfo, self.link_prefix), ""]
        return bool(
            self._find(plain, limit=_NEAR)
            or self._find(self._with_thread(message), limit=_NEAR)  # a thread opened since: the file is newer
            or self._find(plain)
        )

    def _with_thread(self, message: Message) -> list[_Wanted]:
        marked = replace(message, thread=StartedThread(message.id, "", None))
        block: list[_Wanted] = [*text.message_lines(marked, message.time.tzinfo, self.link_prefix), ""]
        # The last such line: a line of the message text may look the same.
        block[max(n for n, line in enumerate(block) if line == '- [thread] ""')] = _STARTED
        return block

    def _find(self, block: Sequence[_Wanted], limit: int | None = None) -> re.Match[str] | None:
        """Go on to the next place where `block` stands, at most `limit` lines further. Returns the match of its
        pattern (without one: of its first line)."""
        last = len(self.lines) - len(block)
        if limit is not None:
            last = min(last, self.at + limit)
        for at in range(self.at, last + 1):
            found = None
            for wanted, line in zip(block, self.lines[at : at + len(block)]):
                if isinstance(wanted, str):
                    if line != wanted:
                        break
                elif (match := wanted.fullmatch(line)) is None:
                    break
                else:
                    found = match
            else:
                self.at = at + len(block) - 1  # the blank line may start the next block
                return found or _ANY.match("")
        return None


_ANY = re.compile("")


def _from_markdown(path: Path, item: _Found, entry: _Entry | None, messages: Sequence[Message]) -> _Markdown | None:
    """Walk through the Markdown file of the channel, or if that fails through its section of messages.md."""
    sources: list[tuple[Path, str, _Wanted]] = []
    if entry is not None:
        sources.append((path / export.CHANNELS_DIR / f"{entry.folder}.md", "../", _CHANNEL_HEADING))
    heading = f"# {item.server.name} / #{item.own.name}"
    sources.append((path / export.MESSAGES_MD, "", heading))
    for file, link_prefix, wanted in sources:
        try:
            lines = file.read_bytes().decode("utf-8").split("\n")
        except (OSError, ValueError):
            continue
        markdown = _Markdown(lines, link_prefix)
        if markdown.walk(wanted, item, messages):
            return markdown
    return None


# --- a normal export into an existing one ----------------------------------------------------------------


def what_would_be_lost(
    path: Path,
    as_zip: bool,
    channels: Iterable[Channel],
    window: Window,
    *,
    last: int | None,
    limit: int,
    include_system: bool,
    threads: bool,
    tz: tzinfo | None = None,
) -> str | None:
    """A warning for a normal export into an existing one that would leave out something the export has; None if it
    would not. The export is judged by its manifest alone, and an odd manifest is no reason to fail (or to warn).
    `limit` is `--max-messages`: what a channel has beyond it is left out from the beginning."""
    try:
        data = _manifest_at(path, as_zip)
        if data is None or data.get("complete") is not True:
            return None
        if not as_zip:  # after an interrupted update the messages reach further than the manifest says
            data = _half_replaced_by(path) or data
        request = data["request"]
        end = min(_time(request["to"]), _time(data["created"]))
        start = None if request["from"] is None else _time(request["from"])
        unknown_start = request["since_last"] is True  # each channel began after its last sync, maybe before `from`
        wanted = {channel.id for channel in channels}
        missing = [item["channel"]["name"] for item in data["channels"] if item["channel"]["id"] not in wanted]
        losses = []
        if missing:
            losses.append("the channels " + ", ".join(f"#{name}" for name in missing))
        if last is not None:
            losses.append(f"everything but the {last} newest messages of a channel")
        elif window.start is not None and request["last"] is None:  # with --last its start is not known
            if start is None or unknown_start or window.start.replace(microsecond=0) > start:
                losses.append(f"what is older than {_shown(window.start, tz)}")
        if last is None and any(size > limit for item in data["channels"] for size in _sizes(item, wanted, threads)):
            losses.append(f"everything but the {limit} newest messages of a channel (--max-messages)")
        if request["include_system"] is True and not include_system:
            losses.append("the system messages")
        if window.end < end:
            losses.append(f"what is newer than {_shown(window.end, tz)}")
        if not threads and any(item.get("threads") for item in data["channels"]):
            losses.append("the threads")
        if not losses:
            return None
        begins = "the beginning" if start is None else "the last sync" if unknown_start else _shown(start, tz)
        covered = f"{begins} .. {_shown(end, tz)}"
        advice = (
            "A zip cannot be continued: to keep it, stop and export to a new file."
            if as_zip
            else f'To keep them and add only what is new, stop and use: discoop messages --update "{path}"'
        )
        return (
            f"{path} already holds an export ({covered}), and this run replaces its messages. It would leave out"
            f" {' and '.join(losses)}. {advice}"
        )
    except (KeyError, TypeError, ValueError, AttributeError):
        return None


def what_was_not_read(path: Path, as_zip: bool, window: Window, messages: Mapping[str, int]) -> str | None:
    """A warning for a normal export that is about to replace an existing one: channels the old one has messages of,
    but this run has none (no access any more, deleted, an empty answer). None if there are none.

    `messages` are the numbers of messages the new export has, by channel ID, 0 for a channel that was skipped. What
    was left out by the request itself is the matter of `what_would_be_lost`.
    """
    try:
        data = _manifest_at(path, as_zip)
        if data is None or data.get("complete") is not True:
            return None
        request = data["request"]
        end = min(_time(request["to"]), _time(data["created"]))
        start = None if request["from"] is None else _time(request["from"])
        if window.start is not None and (
            start is None or request["since_last"] is True or window.start.replace(microsecond=0) > start
        ):
            return None
        if window.end < end:
            return None
        lost = [
            f"#{item['channel']['name']} ({item['messages'] + item.get('thread_messages', 0)} messages)"
            for item in data["channels"]
            if messages.get(item["channel"]["id"]) == 0 and item["messages"] + item.get("thread_messages", 0) > 0
        ]
    except (KeyError, TypeError, ValueError, AttributeError):
        return None
    if not lost:
        return None
    return (
        f"The export that was in {path} had {', '.join(lost)}, and this run could read no message there, so the new"
        " export is without them. An update (--update) would have kept them."
    )


def _sizes(item: Mapping[str, Any], wanted: set[str], threads: bool) -> list[int]:
    """The numbers of messages a wanted channel and (in newer manifests) each of its threads have in an export."""
    if item["channel"]["id"] not in wanted:
        return []
    return [item["messages"], *(thread["messages"] for thread in item.get("thread_list", ()) if threads)]


def _shown(when: datetime, tz: tzinfo | None) -> str:
    return to_local(when, tz).strftime("%Y-%m-%d %H:%M")


def _manifest_at(path: Path, as_zip: bool) -> dict[str, Any] | None:
    try:
        if as_zip:
            with zipfile.ZipFile(path) as archive:
                data = json.loads(archive.read(export.MANIFEST))
        else:
            data = json.loads((path / export.MANIFEST).read_bytes())
    except (OSError, KeyError, ValueError, zipfile.BadZipFile):
        return None
    return data if isinstance(data, dict) and data.get("tool") == export.TOOL else None
