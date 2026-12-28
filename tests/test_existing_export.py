"""`existing_export`: reading an export back, finding what only its Markdown has, merging, refusing."""

import json
import shutil
import zipfile
from dataclasses import replace
from datetime import datetime, timedelta, timezone, tzinfo
from pathlib import Path

import pytest

from discoop import existing_export
from discoop.errors import DiscoopError, ExitCode
from discoop.models import Author, Channel, ChannelMessages, ForumTag, Message, Server, StartedThread, Thread
from discoop.render import Query, jsonout, text
from discoop.service import MessagesRequest
from discoop.snowflake import Window, from_time, to_time
from discoop.split import split_markdown
from discoop.tokens import estimate_tokens
from export_helpers import tree
from fake_messages import CET, FIT
from fake_world import (
    END_OF_FIRST,
    END_OF_SECOND,
    EXPORT_1_0_0,
    FORUM,
    GENERAL,
    NEWS,
    START,
    as_1_0_0,
    at,
    first_part,
    second_part,
    write_json,
)

SERVER = Server(FIT, "VUT FIT")
AUTHOR = Author("900000000000000001", "Student A", "student_a")


@pytest.fixture
def old(tmp_path) -> Path:
    """A copy of the export discoop 1.0.0 made (tests/fixtures/make_export_1_0_0.py)."""
    return Path(shutil.copytree(EXPORT_1_0_0, tmp_path / "old"))


def manifest_of(folder: Path) -> dict:
    return json.loads((folder / "manifest.json").read_bytes())


def change_manifest(folder: Path, change) -> None:
    data = manifest_of(folder)
    change(data)
    write_json(folder / "manifest.json", data)


def written_again(folder: Path, base: existing_export.ExistingExport, tz: tzinfo = CET) -> dict[str, str]:
    """The Markdown and the lines of an export rendered from what was read of it."""
    data = manifest_of(folder)
    window = Window(base.start, base.end)
    query = Query(window, None, data["query"]["max_messages"], data["query"]["include_system"])
    results = [base.channels[item["channel"]["id"]].result for item in data["channels"]]
    files = {
        "messages.md": text.markdown(results, query, tz) + "\n",
        "messages.jsonl": "".join(line + "\n" for line in jsonout.lines(results, tz)),
    }
    for result in results:
        folder_name = base.channels[result.channel.id].folder
        files[f"channels/{folder_name}.md"] = text.markdown([result], query, tz, link_prefix="../") + "\n"
    return files


def without_started(lines: str) -> str:
    messages = [json.loads(line) for line in lines.split("\n") if line]
    for item in messages:
        del item["started_thread"]
    return "".join(json.dumps(item, ensure_ascii=False) + "\n" for item in messages)


# --- the format of 1.0.0 -----------------------------------------------------------------------------


def test_the_fixture_is_what_the_code_of_today_writes_without_its_additions(tmp_path, world):
    """So `as_1_0_0` gives real old exports, and nothing else of the format has changed since."""
    first_part(world)
    world.export(tmp_path / "now", END_OF_FIRST)
    as_1_0_0(tmp_path / "now")
    now, then = tree(tmp_path / "now"), tree(EXPORT_1_0_0)
    manifest, old_manifest = json.loads(now.pop("manifest.json")), json.loads(then.pop("manifest.json"))
    assert old_manifest.pop("version") == "1.0.0" and manifest.pop("version")
    assert manifest == old_manifest
    assert now == then


def test_an_export_of_1_0_0_is_read_so_that_it_is_written_again_byte_for_byte(old):
    warnings: list[str] = []
    base = existing_export.read(old, tz=CET, on_warning=warnings.append)
    assert warnings == []
    files = written_again(old, base)
    files["messages.jsonl"] = without_started(files["messages.jsonl"])
    saved = tree(old)
    assert len(files) == 5
    for name, content in files.items():
        assert content.encode() == saved[name], name
    # what the manifest and messages.jsonl do not say
    general = base.channels[GENERAL].result
    starter = next(m for m in general.messages if m.thread is not None)
    assert (starter.thread.name, starter.thread.message_count) == ('Parser "v2"', 2)
    closed = next(t.thread for t in general.threads if t.channel.name == "Room change")
    assert closed.archived and closed.locked
    assert closed.created == at(10, 24, 7, 5, 30)  # the header shows 07:05, the ID has the seconds
    assert closed.last_activity == at(10, 24, 7, 6)


def test_an_export_of_today_needs_no_markdown(tmp_path, world):
    first_part(world)
    out = tmp_path / "export"
    world.export(out, END_OF_FIRST)
    saved = tree(out)
    for file in [*(out / "channels").iterdir(), out / "messages.md"]:
        file.write_text("edited", encoding="utf-8")
    warnings: list[str] = []
    base = existing_export.read(out, tz=CET, on_warning=warnings.append)
    files = written_again(out, base)
    assert warnings == [] and len(files) == 5
    for name, content in files.items():
        assert content.encode() == saved[name], name


def test_the_facts_of_the_manifest(old):
    base = existing_export.read(old, tz=CET)
    assert base.targets == (GENERAL, NEWS, FORUM) and base.servers == (FIT,)
    assert (base.start, base.end) == (START, END_OF_FIRST)
    assert (base.max_messages, base.max_file_size) == (5000, 50 * 1024 * 1024)
    assert base.files and base.threads and not base.include_system
    assert base.max_tokens is None and base.updates == () and base.message_count == 16
    assert {channel.read_to for channel in base.channels.values()} == {END_OF_FIRST}  # not recorded: its end
    assert base.first_created == "2026-10-30T18:00:00+01:00"


class Summer(tzinfo):
    """Prague without a time zone database: UTC+02:00 before 2026-10-25 03:00, UTC+01:00 after it."""

    def utcoffset(self, when):
        assert when is not None
        summer = when.replace(tzinfo=None, fold=0) < datetime(2026, 10, 25, 2 if when.fold else 3)
        return timedelta(hours=2 if summer else 1)

    def dst(self, when):
        return self.utcoffset(when) - timedelta(hours=1)

    def tzname(self, when):
        return "summer" if self.dst(when) else "winter"

    def fromutc(self, when):
        summer = when.replace(tzinfo=None) < datetime(2026, 10, 25, 1)
        local = when.replace(tzinfo=None) + timedelta(hours=2 if summer else 1)
        repeated = not summer and local < datetime(2026, 10, 25, 3)
        return local.replace(tzinfo=self, fold=int(repeated))


@pytest.mark.parametrize("read_in", [Summer(), CET, timezone(timedelta(hours=-7))], ids=["same", "winter", "far away"])
def test_an_old_export_written_over_a_change_of_summer_time(tmp_path, world, read_in):
    """The messages before 25 October were written with +02:00, those after it with +01:00. The Markdown is found
    whatever the zone of this computer is now, and the times of the threads are the real ones."""
    first_part(world)
    # opened on an old message: the time in its ID (the message's) says nothing about when it was created
    starter = world.post(GENERAL, at(10, 21, 6, 0), "An old message")
    world.open_thread(GENERAL, at(10, 26, 20, 15), "Late", on=starter)
    world.post(starter, at(10, 26, 20, 16), "Only now")
    out = tmp_path / "export"
    request = MessagesRequest(channels=(GENERAL, FORUM), out_dir=str(out), from_="2026-10-20")
    world.run(request, END_OF_FIRST, tz=Summer())
    assert "2026-10-24T08:06:00+02:00" in (out / "messages.jsonl").read_text("utf-8")
    want = existing_export.read(out, tz=Summer())
    as_1_0_0(out)

    warnings: list[str] = []
    base = existing_export.read(out, tz=read_in, on_warning=warnings.append)
    assert warnings == []
    for channel_id, channel in base.channels.items():
        for thread, wanted in zip(channel.result.threads, want.channels[channel_id].result.threads, strict=True):
            assert thread.thread.created == wanted.thread.created, thread.channel.name
            assert thread.thread.last_activity == wanted.thread.last_activity, thread.channel.name
    files = written_again(out, base, Summer())
    for name in ("messages.md", "channels/project-help.md", "channels/questions.md"):
        assert files[name].encode() == (out / name).read_bytes(), name


def test_a_thread_opened_an_hour_after_its_message_near_a_change_of_time(tmp_path, world):
    """The export has times with both offsets. 12:00 in the Markdown is not the time of the message (11:00 +01:00)
    just because that would be 12:00 with the offset of the summer."""
    first_part(world)
    starter = world.post(GENERAL, at(10, 26, 11, 0), "In winter time")
    world.open_thread(GENERAL, at(10, 26, 12, 0), "An hour later", on=starter)
    world.post(starter, at(10, 26, 12, 5), "First")
    out = tmp_path / "export"
    world.run(MessagesRequest(channels=(GENERAL,), out_dir=str(out), from_="2026-10-20"), END_OF_FIRST, tz=Summer())
    as_1_0_0(out)
    for zone in (Summer(), CET, timezone(timedelta(hours=-7))):
        threads = existing_export.read(out, tz=zone).channels[GENERAL].result.threads
        assert next(t.thread.created for t in threads if t.channel.id == starter) == at(10, 26, 12, 0)


def test_what_was_cut_short_is_found_in_an_old_export(tmp_path, world):
    """The manifest of 1.0.0 only says that the channel or one of its threads was."""
    ids = first_part(world)
    out = tmp_path / "export"
    world.export(out, END_OF_FIRST, max_messages=1)
    as_1_0_0(out)
    assert all(item["truncated"] for item in manifest_of(out)["channels"] if item["channel"]["id"] != NEWS)
    base = existing_export.read(out, tz=CET)
    general, forum = base.channels[GENERAL].result, base.channels[FORUM].result
    assert general.truncated and not forum.truncated  # a forum has no messages of its own
    cut = {thread.channel.id: thread.truncated for thread in (*general.threads, *forum.threads)}
    assert cut == {ids["parser"]: True, ids["closed"]: False, ids["solved"]: True, ids["open"]: False}


# --- Markdown somebody touched ---------------------------------------------------------------------------


def test_an_edited_channel_file_is_replaced_by_messages_md(old):
    path = old / "channels" / "project-help.md"
    path.write_text(path.read_text("utf-8").replace("Recursive descent?", "I like bison"), encoding="utf-8")
    warnings: list[str] = []
    base = existing_export.read(old, tz=CET, on_warning=warnings.append)
    assert warnings == []
    starter = next(m for m in base.channels[GENERAL].result.messages if m.thread is not None)
    assert starter.thread == StartedThread(starter.id, 'Parser "v2"', 2)


def test_added_lines_do_no_harm(old):
    for name in ("channels/project-help.md", "messages.md"):
        content = (old / name).read_text("utf-8")
        (old / name).write_bytes(content.replace("\n\n[2026-10-22", "\n\nmy note\n\n- another\n\n[2026-10-22").encode())
    warnings: list[str] = []
    base = existing_export.read(old, tz=CET, on_warning=warnings.append)
    assert warnings == [] and base.channels[GENERAL].result.threads[1].thread.locked


def test_a_complete_channel_stays_complete_without_readable_markdown(old):
    """1.0.0 does not say whether the channel itself or a thread was cut short, but here neither was."""
    shutil.rmtree(old / "channels")
    (old / "messages.md").unlink()
    base = existing_export.read(old, tz=CET, on_warning=[].append)
    assert not any(channel.result.truncated for channel in base.channels.values())


def test_a_thread_name_with_a_line_break_does_no_harm(tmp_path, world):
    ids = first_part(world)
    world.find(ids["closed"])["name"] = "Room\nchange"
    out = tmp_path / "export"
    world.export(out, END_OF_FIRST, GENERAL)
    want = existing_export.read(out, tz=CET)
    as_1_0_0(out)
    warnings: list[str] = []
    have = existing_export.read(out, tz=CET, on_warning=warnings.append)
    assert warnings == []
    assert [t.thread.archived for t in have.channels[GENERAL].result.threads] == [
        t.thread.archived for t in want.channels[GENERAL].result.threads
    ]


@pytest.mark.parametrize("damage", ["edited", "missing", "not text"])
def test_without_readable_markdown_the_details_are_approximated(old, damage):
    before = existing_export.read(old, tz=CET)
    for path in (old / "channels" / "project-help.md", old / "messages.md"):
        if damage == "edited":
            path.write_text(path.read_text("utf-8").replace("Recursive descent?", "I like bison"), encoding="utf-8")
        elif damage == "missing":
            path.unlink()
        else:
            path.write_bytes(b"\xff\xfe\x00")
    warnings: list[str] = []
    base = existing_export.read(old, tz=CET, on_warning=warnings.append)
    assert len(warnings) == 1 and "#project-help" in warnings[0] and "All messages are kept" in warnings[0]
    general, wanted = base.channels[GENERAL].result, before.channels[GENERAL].result
    assert [m.id for m in general.messages] == [m.id for m in wanted.messages]
    starter = next(m for m in general.messages if m.thread is not None)
    assert starter.thread == StartedThread(starter.id, 'Parser "v2"', None)  # the name of the thread in the export
    parser, closed = (t.thread for t in general.threads)
    assert parser.created == to_time(parser.id) and parser.last_activity == at(10, 22, 9, 0)
    assert not closed.archived and not closed.locked  # not known any more
    assert base.channels[FORUM] == before.channels[FORUM]  # its own file is fine


def test_a_thread_that_is_not_in_the_export_has_no_name_without_the_markdown(tmp_path, world):
    first_part(world)
    out = tmp_path / "export"
    world.export(out, END_OF_FIRST, GENERAL, threads=False)
    as_1_0_0(out)
    starter = next(m for m in existing_export.read(out, tz=CET).channels[GENERAL].result.messages if m.thread)
    assert starter.thread.name == 'Parser "v2"'  # its [thread] line has it
    shutil.rmtree(out / "channels")
    (out / "messages.md").unlink()
    warnings: list[str] = []
    base = existing_export.read(out, tz=CET, on_warning=warnings.append)
    starter = next(m for m in base.channels[GENERAL].result.messages if m.thread)
    assert starter.thread.name == "" and len(warnings) == 1


# --- parts/ -------------------------------------------------------------------------------------------


def test_the_size_of_the_parts(tmp_path, world):
    first_part(world)
    out = tmp_path / "export"
    world.export(out, END_OF_FIRST, max_tokens=150)
    base = existing_export.read(out, tz=CET)
    assert (base.max_tokens, base.max_tokens_guessed) == (150, False)
    as_1_0_0(out)
    base = existing_export.read(out, tz=CET)
    parts = [part.read_text("utf-8") for part in (out / "parts").iterdir()]
    assert len(parts) > 2 and base.max_tokens_guessed
    assert base.max_tokens == max(estimate_tokens(part) for part in parts) <= 150
    markdown = (out / "messages.md").read_bytes().decode()
    assert all(estimate_tokens(part) <= base.max_tokens for part in split_markdown(markdown, base.max_tokens))


# --- refused -------------------------------------------------------------------------------------------


def refused(path: Path) -> DiscoopError:
    with pytest.raises(DiscoopError) as caught:
        existing_export.read(path, tz=CET)
    assert caught.value.code == ExitCode.BAD_ARGS and caught.value.hint
    return caught.value


def test_what_is_not_there_or_not_an_export_is_refused(tmp_path, old):
    assert "does not exist" in refused(tmp_path / "nothing").message
    (tmp_path / "file.txt").write_text("x")
    assert "is a file" in refused(tmp_path / "file.txt").message
    (tmp_path / "empty").mkdir()
    assert "is not a discoop export" in refused(tmp_path / "empty").message
    (tmp_path / "other").mkdir()
    (tmp_path / "other" / "manifest.json").write_text('{"tool": "another"}')
    assert "is not a discoop export" in refused(tmp_path / "other").message
    (old / "manifest.json").write_text("{not json")
    assert "is not a discoop export" in refused(old).message


def test_a_zip_is_refused(tmp_path, old):
    with zipfile.ZipFile(tmp_path / "export.zip", "w") as archive:
        archive.write(old / "manifest.json", "manifest.json")
    error = refused(tmp_path / "export.zip")
    assert "folder export only" in error.message and "--zip" in error.hint and "unpack" in error.hint


def test_an_unfinished_export_is_refused(tmp_path, old):
    old.rename(tmp_path / "x.partial")
    assert "is an unfinished export" in refused(tmp_path / "x.partial").message  # also with `complete: true`
    error = refused(tmp_path / "x")
    assert "no finished export" in error.message and "x.partial" in error.message
    (tmp_path / "x.partial").rename(tmp_path / "y")
    change_manifest(tmp_path / "y", lambda data: data.update(complete=False))
    assert "is an unfinished export" in refused(tmp_path / "y").message


def test_an_export_with_last_is_refused(tmp_path, world):
    first_part(world)
    world.run(MessagesRequest(channels=(NEWS,), out_dir=str(tmp_path / "x"), last=5), END_OF_FIRST)
    error = refused(tmp_path / "x")
    assert "--last 5" in error.message and "--from" in error.hint


@pytest.mark.parametrize(
    "change",
    [
        lambda data: data.pop("request"),  # before 1.0.0
        lambda data: data["request"].pop("channels"),
        lambda data: data.update(created="yesterday"),
        lambda data: data.update(created="2026-10-30T18:00:00"),  # no zone
        lambda data: data["channels"][0].update(messages="9"),
        lambda data: data["channels"][0].update(folder="files/../../elsewhere"),
        lambda data: data.update(channels=None),
    ],
)
def test_a_manifest_that_lacks_something_is_refused(old, change):
    change_manifest(old, change)
    assert "is damaged: manifest.json" in refused(old).message


@pytest.mark.parametrize(
    "line",
    [b"{", b"[]", b"null", b'"text"', b"{}", b"\xff\xfe", b'{"id": "1", "type": 0}'],
)
def test_a_line_that_is_not_a_message_is_refused(old, line):
    lines = (old / "messages.jsonl").read_bytes().split(b"\n")
    lines.insert(3, line)
    (old / "messages.jsonl").write_bytes(b"\n".join(lines))
    assert "line 4 of messages.jsonl is not a message" in refused(old).message


def test_missing_messages_are_refused(old):
    lines = (old / "messages.jsonl").read_bytes().splitlines(keepends=True)
    for gone in (0, -1):  # one of a channel, one of a thread
        (old / "messages.jsonl").write_bytes(b"".join(line for line in lines if line != lines[gone]))
        assert "manifest.json counts" in refused(old).message
    (old / "messages.jsonl").write_bytes(lines[0] + b"".join(lines[:-1]))  # the same one twice does not count
    assert "manifest.json counts" in refused(old).message
    (old / "messages.jsonl").unlink()
    assert "messages.jsonl cannot be read" in refused(old).message


def test_an_export_without_a_channel_is_refused(old):
    """`--since-last` writes one if nothing is new. An update of it would report success for ever, with nothing."""

    def nothing(data: dict) -> None:
        data.update(channels=[])
        data["request"].update(channels=[])

    change_manifest(old, nothing)
    (old / "messages.jsonl").write_bytes(b"")
    assert "has no channel" in refused(old).message


def test_more_messages_than_the_manifest_counts_are_fine(old):
    """A crash after messages.jsonl was replaced and before the manifest was."""

    def fewer(data):
        data["channels"][0]["messages"] -= 2
        del data["channels"][2]  # and a channel the manifest does not know yet

    change_manifest(old, fewer)
    base = existing_export.read(old, tz=CET)
    assert base.message_count == 16
    assert base.channels[FORUM].read_to is None and base.channels[FORUM].folder is None
    assert base.channels[FORUM].result.threads[0].thread.archived  # from messages.md
    assert base.targets == (GENERAL, NEWS, FORUM)


# --- windows --------------------------------------------------------------------------------------------


def msg(when: datetime, content: str = "", seq: int = 0) -> Message:
    return Message(str(from_time(when) | seq), 0, when, None, AUTHOR, content)


def test_window_after():
    whole = Window(START, END_OF_SECOND)
    saved = [msg(at(10, 25, 9)), msg(at(10, 26, 9), seq=5)]
    after = existing_export.window_after(saved, END_OF_FIRST, whole, None)
    assert after.after_id == int(saved[-1].id) + 1 and after.end == END_OF_SECOND
    # nothing saved: the whole window, which costs nothing more and misses nothing
    assert existing_export.window_after([], END_OF_FIRST, whole, timedelta(days=1)) == whole
    # the overlap counts from where the channel is complete, and stops at the start of the window
    after = existing_export.window_after(saved, END_OF_FIRST, whole, timedelta(days=5))
    assert after.after_id == from_time(END_OF_FIRST - timedelta(days=5))
    after = existing_export.window_after(saved, END_OF_FIRST, whole, timedelta(days=500))
    assert after.after_id == from_time(START)
    after = existing_export.window_after(saved, END_OF_FIRST, Window(None, END_OF_SECOND), timedelta(days=999_999))
    assert after.after_id == 0
    # a quiet channel: the last message is older than the overlap, nothing between is left out
    after = existing_export.window_after(saved, END_OF_FIRST, whole, timedelta(hours=1))
    assert after.after_id == int(saved[-1].id) + 1
    # `read_to` that stayed behind for the threads does not make the channel start over
    after = existing_export.window_after(saved, None, whole, timedelta(hours=1))
    assert after.after_id == from_time(saved[-1].time - timedelta(hours=1))


def test_search_window():
    whole = Window(START, END_OF_SECOND)
    margin = existing_export.SEARCH_MARGIN
    newest = at(10, 30, 9)

    def found(read_to: datetime | None, overlap: timedelta | None = None, *messages: Message) -> Window:
        result = ChannelMessages(SERVER, Channel("300", FIT, "x", 0), messages or (msg(newest),))
        return existing_export.search_window(existing_export.SavedChannel(result, "x", read_to), whole, overlap)

    assert found(None) == whole
    assert found(END_OF_FIRST) == Window(newest - margin, END_OF_SECOND)  # what the clock of the computer said ...
    assert found(END_OF_SECOND + timedelta(days=9)) == Window(newest - margin, END_OF_SECOND)  # ... does not count
    assert found(at(10, 25, 9)).start == at(10, 25, 9) - margin  # it stayed behind after a problem
    assert found(END_OF_FIRST, timedelta(days=2)).start == END_OF_FIRST - margin - timedelta(days=2)
    assert found(END_OF_FIRST, timedelta(minutes=5)).start == newest - margin
    assert found(END_OF_FIRST, timedelta(days=99)).start == START
    assert found(START).start == START
    # the newest message may be one of a thread; without any nothing is certain
    channel = ChannelMessages(SERVER, Channel("300", FIT, "x", 0), (msg(at(10, 21, 9)),))
    with_thread = replace(channel, threads=(thread_of(at(10, 22, 9), "t", msg(newest)),))
    saved = existing_export.SavedChannel(with_thread, "x", END_OF_FIRST)
    assert existing_export.search_window(saved, whole, None).start == newest - margin
    empty = existing_export.SavedChannel(replace(channel, messages=()), "x", END_OF_FIRST)
    assert existing_export.search_window(empty, whole, None) == whole


# --- merging --------------------------------------------------------------------------------------------


def thread_of(created: datetime, name: str, *messages: Message, tags=(), **fields) -> ChannelMessages:
    info = Thread(str(from_time(created)), "300", name, 11, created, created, applied_tags=tags, **fields)
    return ChannelMessages(SERVER, info.as_channel(FIT), messages, thread=info)


def test_merge_keeps_the_order_and_everything_that_was_there():
    channel = Channel("300", FIT, "old-name", 0, available_tags=(ForumTag("name:Solved", "Solved"),))
    first, second = msg(at(10, 21, 9), "first"), msg(at(10, 22, 9), "second")
    quiet = thread_of(at(10, 21, 9), "quiet", msg(at(10, 21, 10), "a"), tags=("name:Solved",))
    busy = thread_of(at(10, 25, 9), "busy", msg(at(10, 25, 10), "b"))
    before = ChannelMessages(SERVER, channel, (first, second), True, threads=(quiet, busy))
    saved = existing_export.SavedChannel(before, "old-name", END_OF_FIRST)

    now = Channel("300", FIT, "new-name", 0, available_tags=(ForumTag("910", "Closed"),))
    edited, third = replace(second, text="second, edited"), msg(at(11, 1, 9), "third")
    renamed = thread_of(at(10, 25, 9), "busy, renamed", msg(at(11, 1, 10), "c"), tags=("910",))
    between = thread_of(at(10, 23, 9), "revived", msg(at(11, 1, 11), "d"))
    latest = thread_of(at(11, 1, 9), "new", msg(at(11, 1, 9), "e"))
    fetched = ChannelMessages(SERVER, now, (edited, third), threads=(between, renamed, latest))
    listed = [t.thread for t in fetched.threads]
    merged = existing_export.merge(saved, fetched, listed)

    result = merged.result
    assert (merged.new, merged.replaced) == (5 - 1, 1) and result.total_messages == before.total_messages + merged.new
    assert [m.text for m in result.messages] == ["first", "second, edited", "third"]
    assert result.truncated and result.channel.name == "new-name"
    assert [t.channel.name for t in result.threads] == ["quiet", "revived", "busy, renamed", "new"]
    assert [m.text for m in result.threads[2].messages] == ["b", "c"]
    tags = [result.channel.tag_names(t.thread.applied_tags) for t in result.threads]
    assert tags == [("Solved",), (), ("Closed",), ()]


def test_a_listed_thread_renews_the_message_it_was_started_from():
    channel = Channel("300", FIT, "x", 0)
    plain, starter = msg(at(10, 21, 9), "plain"), msg(at(10, 22, 9), "starter")
    starter = replace(starter, thread=StartedThread(starter.id, "old name", 4))
    saved = existing_export.SavedChannel(ChannelMessages(SERVER, channel, (plain, starter)), "x", END_OF_FIRST)
    base = Thread(plain.id, "300", "opened later", 11, at(11, 1, 9), at(11, 1, 9), message_count=2)
    listed = [base, replace(base, id=starter.id, name="new name", message_count=None)]
    merged = existing_export.merge(saved, ChannelMessages(SERVER, channel, ()), listed)
    assert [m.thread for m in merged.result.messages] == [
        StartedThread(plain.id, "opened later", 2),
        StartedThread(starter.id, "new name", 4),  # the count is not known: the old one stays
    ]
    assert (merged.new, merged.replaced) == (0, 0)
    # a version of the message that was read now is as fresh as the list and stays as it is
    merged = existing_export.merge(saved, ChannelMessages(SERVER, channel, (plain,)), listed)
    assert merged.result.messages[0].thread is None and merged.replaced == 1


# --- a normal export into an existing one ----------------------------------------------------------------

GENERAL_CHANNEL, NEWS_CHANNEL, FORUM_CHANNEL = (Channel(i, FIT, "x", 0) for i in (GENERAL, NEWS, FORUM))
ALL = (GENERAL_CHANNEL, NEWS_CHANNEL, FORUM_CHANNEL)


def loss(
    folder: Path, channels=ALL, start=START, end=END_OF_SECOND, last=None, threads=True, limit=5000, system=False
) -> str | None:
    return existing_export.what_would_be_lost(
        folder,
        False,
        channels,
        Window(start, end),
        last=last,
        limit=limit,
        include_system=system,
        threads=threads,
        tz=CET,
    )


def test_what_a_normal_export_would_leave_out(old):
    assert loss(old) is None and loss(old, start=None) is None and loss(old, end=END_OF_FIRST) is None
    assert loss(old, start=START + timedelta(microseconds=5)) is None  # the manifest has whole seconds
    later = loss(old, start=END_OF_FIRST)
    assert later is not None and "2026-10-20 00:00 .. 2026-10-30 18:00" in later
    assert "what is older than 2026-10-30 18:00" in later and f'--update "{old}"' in later
    assert "newer than 2026-10-25 00:00" in loss(old, end=at(10, 25, 0))
    assert "the channels #news, #questions" in loss(old, [GENERAL_CHANNEL])
    assert "the 20 newest messages" in loss(old, start=None, last=20)
    assert "the threads" in loss(old, threads=False)
    own = manifest_of(old)["channels"][0]["messages"]
    assert loss(old, limit=own) is None and f"but the {own - 1} newest messages" in loss(old, limit=own - 1)


def test_system_messages_would_be_left_out(old):
    change_manifest(old, lambda data: data["request"].update(include_system=True))
    assert "the system messages" in loss(old) and loss(old, system=True) is None


def test_an_export_made_with_since_last_holds_more_than_its_window_says(old):
    """`from` is 24 hours before the run, but its messages begin after the last sync of each channel."""
    change_manifest(old, lambda data: data["request"].update({"since_last": True, "from": at(10, 29, 18).isoformat()}))
    assert "the last sync .. 2026-10-30 18:00" in loss(old, start=START)
    assert loss(old, start=None) is None


def test_an_odd_manifest_never_stops_a_normal_export(old, tmp_path):
    assert loss(tmp_path / "nothing") is None
    for change in (
        lambda data: data.pop("request"),
        lambda data: data.update(channels=[1]),
        lambda data: data.update(created=None),
    ):
        copy = Path(shutil.copytree(old, tmp_path / "copy"))
        change_manifest(copy, change)
        assert loss(copy, start=END_OF_FIRST) is None
        shutil.rmtree(copy)


def test_the_story_has_what_the_tests_need(world):
    """Guards the fake: news in the first channel and in the forum, nothing in the second, every kind of content."""
    ids = first_part(world)
    second_part(world, ids)
    newest = {channel["id"]: to_time(channel["last_message_id"]) for channel in world.channels if channel["type"] != 15}
    assert newest[GENERAL] > END_OF_FIRST > newest[NEWS]
    messages = [m for group in world.messages.values() for m in group]
    for key in ("attachments", "embeds", "reactions", "sticker_items", "message_snapshots", "referenced_message"):
        assert any(m.get(key) for m in messages), key
