"""A fake Discord server that goes on living between two runs, for the tests of `messages --update`.

`World` answers what a download asks for (servers, channels, messages, `threads/search`, `refresh-urls`) and serves the
files of its CDN. Unlike the other fakes it is meant to change: `post` and `open_thread` add what happens next, and the
fields Discord derives follow (`last_message_id`, `message_count`, the `thread` of a message that started one).

`first_part` and `second_part` tell one story: what is on the server until END_OF_FIRST, and what happens after it. All
names and texts are made up. `tests/fixtures/make_export_1_0_0.py` exports the first part with discoop 1.0.0.
"""

import json
from collections import Counter
from collections.abc import Callable
from datetime import UTC, datetime, tzinfo
from pathlib import Path
from typing import Any

import httpx

from discoop import service
from discoop.api import DiscordAPI
from discoop.attachments import cdn_client
from discoop.cache import Cache
from discoop.directory import Directory
from fake_messages import BOT, CET, FIT, NOW, USER_A, USER_B, FakeCDN, FakeChannel, message, resign, signed_url
from fake_threads import FakeThreadSearch, thread as raw_thread

GENERAL, NEWS, FORUM = "200", "202", "210"
START = datetime(2026, 10, 20, 0, 0, tzinfo=CET)  # `--from` of the exports
END_OF_FIRST = datetime(2026, 10, 30, 18, 0, tzinfo=CET)  # the first export is made now ...
END_OF_SECOND = NOW.astimezone(CET)  # ... and the second one now (2026-11-03 12:00, more than 24 hours later)
FROM = "2026-10-20"
FAR = datetime(2036, 1, 1, tzinfo=UTC)
ERROR_CODES = {403: 50001, 404: 10003, 500: 0}


def at(month: int, day: int, hour: int, minute: int = 0, second: int = 0) -> datetime:
    """A time in 2026, given in the zone of the tests (UTC+01:00)."""
    return datetime(2026, month, day, hour, minute, second, tzinfo=CET)


def file_content(attachment_id: str) -> bytes:
    return f"test file {attachment_id}\n".encode() * 8


class World:
    def __init__(self) -> None:
        self.cache = Cache(Path(":memory:"))  # kept between runs, as on a computer
        self.server_name = "VUT FIT"
        self.channels: list[dict[str, Any]] = []
        self.messages: dict[str, list[dict[str, Any]]] = {}  # channel or thread ID -> its messages
        self.threads: dict[str, list[dict[str, Any]]] = {}  # parent channel ID -> its threads
        self.status: dict[str, int] = {}  # channel or thread ID -> forced status of its messages
        self.search_status: dict[str, int] = {}  # channel ID -> forced status of its thread list
        self.guild_status: int | None = None  # forced status of the channel list
        self.hidden: set[str] = set()  # channels Discord does not list and refuses with 403
        self.cdn = FakeCDN()
        self.api_log: list[str] = []  # the path of every API request
        self.refresh_batches: list[list[str]] = []
        self.before: Callable[[httpx.Request], None] | None = None  # called for every request, may raise
        self.transport = httpx.MockTransport(self._handle)

    def close(self) -> None:
        self.cache.close()

    # -- what happens on the server

    def channel(self, channel_id: str, name: str, kind: int = 0, **fields: Any) -> dict[str, Any]:
        raw = {"id": channel_id, "type": kind, "name": name, "position": len(self.channels), "last_message_id": None}
        self.channels.append(raw | fields)
        self.messages.setdefault(channel_id, [])
        return self.channels[-1]

    def find(self, item_id: str) -> dict[str, Any] | None:
        """A channel or a thread by ID."""
        threads = [thread for group in self.threads.values() for thread in group]
        return next((item for item in [*self.channels, *threads] if item["id"] == item_id), None)

    def post(self, place: str, when: datetime, text: str = "", **fields: Any) -> str:
        """A message in a channel or a thread; returns its ID."""
        raw = message(when, text, channel_id=place, **fields)
        self.messages.setdefault(place, []).append(raw)
        item = self.find(place)
        assert item is not None
        item["last_message_id"] = raw["id"]
        if "message_count" in item and raw["id"] != place:  # the first message of a forum post does not count
            item["message_count"] += 1
        return raw["id"]

    def open_thread(self, parent: str, when: datetime, name: str, *, on: str | None = None, **fields: Any) -> str:
        """A thread without messages yet; `on` is the message it is started from (they share the ID)."""
        raw = raw_thread(when, created=when, parent_id=parent, archived=False, name=name, message_count=0)
        raw["last_message_id"] = None
        if on is not None:
            raw["id"] = on
        raw |= fields
        self.threads.setdefault(parent, []).append(raw)
        self.messages.setdefault(raw["id"], [])
        return raw["id"]

    def set_thread(self, thread_id: str, **metadata: Any) -> None:
        """Change `thread_metadata` (`archived`, `locked`) of a thread."""
        thread = self.find(thread_id)
        assert thread is not None
        thread["thread_metadata"] |= metadata

    def file(self, attachment_id: str, name: str, kind: str, *, expires: datetime = FAR) -> dict[str, Any]:
        """An attachment the CDN serves."""
        url = signed_url(GENERAL, attachment_id, "file.bin", expires=expires)
        self.cdn.add(url, file_content(attachment_id))
        size = len(file_content(attachment_id))
        return {"id": attachment_id, "filename": name, "content_type": kind, "size": size, "url": url, "proxy_url": url}

    def delete(self, place: str, message_id: str) -> None:
        self.messages[place] = [m for m in self.messages[place] if m["id"] != message_id]

    def raw(self, place: str, message_id: str) -> dict[str, Any]:
        """A message to be changed (edited, a reaction, a pin)."""
        return next(m for m in self.messages[place] if m["id"] == message_id)

    # -- the answers

    def _handle(self, request: httpx.Request) -> httpx.Response:
        if self.before is not None:
            self.before(request)
        if request.url.host == "cdn.discordapp.com":
            return self.cdn.handle(request)
        assert request.url.host == "discord.com", f"unexpected host {request.url.host}"
        path = request.url.path.removeprefix("/api/v9")
        self.api_log.append(path)
        if path == "/users/@me":
            return httpx.Response(200, json={"id": "123456789", "username": "tester"})
        if path == "/users/@me/guilds":
            return httpx.Response(200, json=[{"id": FIT, "name": self.server_name, "approximate_member_count": 5000}])
        if path == f"/guilds/{FIT}/channels":
            if self.guild_status is not None:
                return _error(self.guild_status)
            return httpx.Response(200, json=[c for c in self.channels if c["id"] not in self.hidden])
        if path == "/attachments/refresh-urls":
            urls = json.loads(request.content)["attachment_urls"]
            self.refresh_batches.append(urls)
            pairs = [{"original": url, "refreshed": resign(url)} for url in urls]
            return httpx.Response(200, json={"refreshed_urls": pairs})
        _, kind, item_id, *rest = path.split("/")
        assert kind == "channels", f"unexpected request {path}"
        if item_id in self.hidden:
            return _error(403)
        item = self.find(item_id)
        if item is None:
            return _error(404)
        if not rest:
            return httpx.Response(200, json=item | {"guild_id": FIT})
        if rest == ["threads", "search"]:
            if item_id in self.search_status:
                return _error(self.search_status[item_id])
            newest_first = sorted(self.threads.get(item_id, []), key=_activity, reverse=True)
            return FakeThreadSearch(newest_first).respond(request)
        assert rest == ["messages"], f"unexpected request {path}"
        if item_id in self.status:
            return _error(self.status[item_id])
        started = {thread["id"]: thread for thread in self.threads.get(item_id, [])}
        shown = [m | {"thread": started[m["id"]]} if m["id"] in started else m for m in self.messages[item_id]]
        return FakeChannel(shown).respond(request)

    # -- running discoop against it

    def api(self) -> DiscordAPI:
        return DiscordAPI("token", transport=self.transport, sleep=lambda seconds: None, mode="safe", max_retries=0)

    def run(
        self,
        request: service.MessagesRequest,
        now: datetime,
        *,
        events: service.Events | None = None,
        tz: tzinfo | None = CET,
        **options: Any,
    ) -> service.MessagesOutcome:
        """`run_messages` at the time `now`; the cache of servers and channels is kept from run to run."""
        with Directory(self.cache, self.api) as directory:
            return service.run_messages(
                request,
                directory=directory,
                cdn=lambda: cdn_client(self.transport),
                now=now,
                tz=tz,
                events=events,
                **options,
            )

    def export(self, target: Path, now: datetime, *channels: str, **fields: Any) -> service.MessagesOutcome:
        """A full export of the channels (default: all) from START to `now`."""
        fields = {"from_": FROM} | fields
        wanted = channels or tuple(c["id"] for c in self.channels)
        return self.run(service.MessagesRequest(channels=wanted, out_dir=str(target), **fields), now)

    @property
    def calls(self) -> Counter:
        """API requests by path since the last `forget`."""
        return Counter(self.api_log)

    @property
    def downloads(self) -> Counter:
        """CDN requests by attachment ID since the last `forget`."""
        return Counter(r.url.path.split("/")[3] for r in self.cdn.requests)

    def forget(self) -> None:
        """Start counting the requests anew."""
        self.api_log.clear()
        self.cdn.requests.clear()
        self.refresh_batches.clear()


def _activity(thread: dict[str, Any]) -> int:
    return int(thread["last_message_id"] or thread["id"])


def _error(status: int) -> httpx.Response:
    return httpx.Response(status, json={"message": "error", "code": ERROR_CODES[status]})


# --- the story ---------------------------------------------------------------------------------------

TAGS = [{"id": "910", "name": "Solved"}, {"id": "911", "name": "Question"}]
PDF, CHART, LOG, NOTES, SLIDES, SKETCH = (f"80000000000000000{n}" for n in range(1, 7))


def first_part(world: World) -> dict[str, str]:
    """Everything until END_OF_FIRST. Returns the IDs the second part and the tests refer to."""
    ids: dict[str, str] = {}
    world.channel(GENERAL, "project-help")
    world.channel(NEWS, "news", 5)
    world.channel(FORUM, "questions", 15, available_tags=[dict(tag) for tag in TAGS])

    # The channel itself
    world.post(GENERAL, at(10, 19, 23, 0), "Before the window")
    ids["question"] = world.post(GENERAL, at(10, 20, 9, 15, 7), "When is the deadline of project 1?")
    question = world.raw(GENERAL, ids["question"])
    world.post(
        GENERAL,
        at(10, 20, 9, 20),
        f"Friday, <@{USER_A['id']}>. See <#{NEWS}>.",
        author=USER_B,
        type=19,
        message_reference={"message_id": ids["question"], "channel_id": GENERAL},
        referenced_message=question,
        mentions=[USER_A],
        edited_timestamp=at(10, 20, 9, 25).isoformat(),
        reactions=[
            {"emoji": {"id": None, "name": "✅"}, "count": 3},
            {"emoji": {"id": "77", "name": "party"}, "count": 5, "count_details": {"burst": 2, "normal": 3}},
        ],
    )
    ids["files"] = world.post(
        GENERAL,
        at(10, 21, 10, 0),
        "The assignment and a chart",
        attachments=[
            world.file(PDF, "assignment.pdf", "application/pdf"),
            world.file(CHART, "chart (1).png", "image/png"),
        ],
    )
    ids["starter"] = world.post(GENERAL, at(10, 22, 8, 30), "Let us talk about the parser here", pinned=True)
    world.post(
        GENERAL,
        at(10, 23, 11, 0),
        "Read https://www.fit.vut.cz/study/ first.",
        embeds=[
            {"type": "link", "url": "https://www.fit.vut.cz/study/", "title": "Studies"},
            {"type": "rich", "title": "Project 1", "description": "Two people\nper team", "fields": []},
        ],
        sticker_items=[{"id": "1", "name": "Thumbs up", "format_type": 1}],
    )
    world.post(
        GENERAL,
        at(10, 24, 12, 0),
        "",
        author=BOT,
        message_reference={"type": 1, "message_id": "1", "channel_id": "2"},
        message_snapshots=[{"message": {"content": "A forwarded note", "attachments": [], "embeds": []}}],
    )
    # A text that looks like the lines of the Markdown itself. The rest of it tests Unicode: accents, an emoji and
    # U+2028 (a line separator that is no line end in a file).
    world.post(
        GENERAL,
        at(10, 25, 13, 0),
        '- [thread] "not a thread" 3 messages\n\n## thread "not a heading"\n'
        "created: 2026-10-25 13:00 | last activity: 2026-10-25 13:00 | messages: 1 | files: 0\n\n"
        "[2026-10-25 13:00] Nobody (@nobody)\nžluťoučký kůň 🐎\u2028still the same line",
        author=USER_B,
    )
    for seq in (1, 2):  # twice the same, in the same minute
        world.post(GENERAL, at(10, 26, 14, 0), "ok", seq=seq, author=USER_B)

    # Its threads: a quiet old one (not in the first export), one started from a message, a finished one
    ids["old thread"] = world.open_thread(GENERAL, at(10, 1, 9, 0), "Books")
    world.post(ids["old thread"], at(10, 2, 9, 0), "Any good book?")
    ids["parser"] = world.open_thread(GENERAL, at(10, 22, 8, 40), 'Parser "v2"', on=ids["starter"])
    world.post(ids["parser"], at(10, 22, 8, 41), "Recursive descent?", author=USER_B)
    world.post(ids["parser"], at(10, 22, 9, 0), "Yes", attachments=[world.file(LOG, "build.log", "text/plain")])
    ids["closed"] = world.open_thread(GENERAL, at(10, 24, 7, 5, 30), "Room change", type=11)
    world.post(ids["closed"], at(10, 24, 7, 6), "D105 instead of E112")
    world.set_thread(ids["closed"], archived=True, locked=True)

    # A channel in which nothing happens later
    world.post(NEWS, at(10, 27, 8, 0), "The library is closed on Friday", author=USER_B)

    # A forum: posts with tags, one of them archived
    ids["solved"] = world.open_thread(FORUM, at(10, 21, 15, 0), "How to install the compiler?", applied_tags=["910"])
    world.post(ids["solved"], at(10, 21, 15, 0), "It does not start", seq=0)
    world.post(ids["solved"], at(10, 21, 15, 30), "Reinstall it", author=USER_B)
    world.set_thread(ids["solved"], archived=True)
    ids["open"] = world.open_thread(FORUM, at(10, 28, 16, 0), "Which tests are public?", applied_tags=["911"])
    notes = world.file(NOTES, "CON.txt", "text/plain")
    world.post(ids["open"], at(10, 28, 16, 0), "I see only ten", attachments=[notes])
    return ids


def second_part(world: World, ids: dict[str, str]) -> dict[str, str]:
    """What happens between END_OF_FIRST and END_OF_SECOND: in the first channel, in old threads and in new ones."""
    new: dict[str, str] = {}
    old = world.raw(GENERAL, ids["question"])
    new["gap"] = world.post(  # more than 24 hours before END_OF_SECOND
        GENERAL,
        at(10, 31, 9, 0),
        "The deadline moved to Monday",
        author=USER_B,
        type=19,
        message_reference={"message_id": ids["question"], "channel_id": GENERAL},
        referenced_message=old,
    )
    world.post(
        GENERAL,
        at(11, 2, 10, 0),
        f"Thanks <@{USER_B['id']}>, slides attached",
        mentions=[USER_B],
        attachments=[world.file(SLIDES, "slides.pdf", "application/pdf")],
        reactions=[{"emoji": {"id": None, "name": "🔥"}, "count": 1}],
    )
    # A thread opened on a message of the first part, and new messages in two old threads
    new["late thread"] = world.open_thread(GENERAL, at(11, 1, 9, 0), "About the chart", on=ids["files"])
    world.post(new["late thread"], at(11, 1, 9, 1), "The axis has no unit", author=USER_B)
    world.post(new["late thread"], at(11, 1, 9, 5), "Fixed")
    world.post(ids["parser"], at(11, 2, 20, 0), "Done", attachments=[world.file(SKETCH, "sketch.png", "image/png")])
    world.post(ids["old thread"], at(11, 1, 12, 0), "The dragon book", author=USER_B)
    # The forum: an old post is answered and gets another tag, a new one appears
    world.post(ids["open"], at(10, 31, 8, 0), "All of them now", author=USER_B)
    thread = world.find(ids["open"])
    assert thread is not None
    thread["applied_tags"] = ["910", "911"]
    new["post"] = world.open_thread(FORUM, at(11, 3, 9, 30), "Late submission?", applied_tags=["911"])
    world.post(new["post"], at(11, 3, 9, 30), "Is it possible?")
    return new


# --- for the tests of updates --------------------------------------------------------------------------

EXPORT_1_0_0 = Path(__file__).resolve().parent / "fixtures" / "export-1.0.0"


class Listener(service.Events):
    """Records what a run tells; with `stop_after` it stops the run after that many channels."""

    def __init__(self, stop_after: int | None = None) -> None:
        super().__init__()
        self.stop_after = stop_after
        self.notes: list[str] = []
        self.warnings: list[str] = []
        self.skips: list[str] = []
        self.resumes: list[tuple[int, int]] = []
        self.done = 0

    def note(self, text: str) -> None:
        self.notes.append(text)

    def warning(self, text: str) -> None:
        self.warnings.append(text)

    def skipped(self, error: Any) -> None:
        self.skips.append(error.message)

    def resumed(self, done: int, total: int) -> None:
        self.resumes.append((done, total))

    def channel_done(self, result: Any) -> None:
        self.done += 1
        if self.done == self.stop_after:
            raise service.Cancelled()


def as_1_0_0(folder: Path) -> None:
    """Take out of an export what 1.0.0 did not write (`test_existing_export` compares it with a real one)."""
    manifest = json.loads((folder / "manifest.json").read_bytes())
    del manifest["query"]["max_tokens"]
    for channel in manifest["channels"]:
        for key in ("read_to", "own_truncated", "thread_list"):
            channel.pop(key, None)
    write_json(folder / "manifest.json", manifest)
    messages = [json.loads(line) for line in (folder / "messages.jsonl").read_bytes().decode().split("\n") if line]
    for message_ in messages:
        del message_["started_thread"]
    lines = "".join(json.dumps(message_, ensure_ascii=False) + "\n" for message_ in messages)
    (folder / "messages.jsonl").write_bytes(lines.encode())


def write_json(path: Path, data: Any) -> None:
    """As the exports write it: the same bytes on every OS."""
    path.write_bytes((json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode())
