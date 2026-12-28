"""`messages --update DIR` in `service.run_messages`: an existing export folder continues in place.

The measure of everything: an export of A..B updated to C is the export of A..C (`assert_same_export`). The fake server
(`fake_world.World`) really changes in between. Bases are made by the code of today ("today") and, in the format of
1.0.0, by `as_1_0_0` or the committed fixture ("1.0.0").
"""

import json
import shutil
from collections import Counter
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest

from discoop import export, paths
from discoop.errors import DiscoopError, ExitCode
from discoop.service import Cancelled, MessagesOutcome, MessagesRequest
from discoop.split import split_markdown
from discoop.tokens import estimate_tokens
from export_helpers import tree
from fake_messages import FIT, USER_A, USER_B
from fake_world import (
    CHART,
    END_OF_FIRST,
    END_OF_SECOND,
    EXPORT_1_0_0,
    FORUM,
    FROM,
    GENERAL,
    LOG,
    NEWS,
    NOTES,
    PDF,
    SKETCH,
    SLIDES,
    Listener,
    World,
    as_1_0_0,
    at,
    file_content,
    first_part,
    second_part,
)

FORMATS = ("today", "1.0.0")
OLD_QUESTION = "When is the deadline of project 1?"


def manifest_of(folder: Path) -> dict[str, Any]:
    return json.loads((folder / "manifest.json").read_bytes())


def texts(folder: Path) -> list[str]:
    return [json.loads(line)["text"] for line in (folder / "messages.jsonl").read_bytes().decode().split("\n") if line]


def read_to(folder: Path) -> dict[str, str | None]:
    return {item["channel"]["id"]: item["read_to"] for item in manifest_of(folder)["channels"]}


def update(world: World, folder: Path, now: datetime = END_OF_SECOND, **options: Any) -> MessagesOutcome:
    """`discoop messages --update <folder>`; `events` as in `World.run`, the rest are fields of the request."""
    events = options.pop("events", None)
    return world.run(MessagesRequest(channels=(), update=str(folder), **options), now, events=events)


# What the manifest of an updated export says about the runs, not about the content.
RUN_KEYS = ("version", "first_created", "updates")
RUN_COUNTS = ("downloaded", "present")  # a file of the first run is `present`


def content_of_manifest(folder: Path, old_format: bool) -> dict[str, Any]:
    data = manifest_of(folder)
    for key in RUN_KEYS:
        data.pop(key, None)
    del data["request"]["fingerprint"]
    for key in RUN_COUNTS:
        del data["counts"][key]
    for item in data["attachments"]:
        item["status"] = item["status"].replace("present", "downloaded")
    if old_format:  # 1.0.0 did not save the number of messages of a thread that is quiet since; nothing shows it
        for channel in data["channels"]:
            for thread in channel.get("thread_list", ()):
                del thread["message_count"]
    return data


def assert_same_export(updated: Path, full: Path, old_format: bool = False) -> None:
    """The same files with the same bytes; the manifests say the same about the content."""
    have, want = tree(updated), tree(full)
    assert sorted(have) == sorted(want)
    for name in want:
        if name != "manifest.json":
            assert have[name] == want[name], name
    assert content_of_manifest(updated, old_format) == content_of_manifest(full, old_format)
    assert not export.staging_path(updated).exists()


def base_export(
    world: World, folder: Path, kind: str = "today", now: datetime = END_OF_FIRST, *channels: str, **fields: Any
) -> Path:
    """The export that is updated, in the format of today or in that of 1.0.0."""
    world.export(folder, now, *channels, **fields)
    if kind == "1.0.0":
        as_1_0_0(folder)
    return folder


# --- the main thing ------------------------------------------------------------------------------------


@pytest.mark.parametrize("kind", [*FORMATS, "fixture"])
def test_an_updated_export_is_the_full_export(tmp_path, world, kind):
    ids = first_part(world)
    out = tmp_path / "export"
    if kind == "fixture":  # written by discoop 1.0.0 itself
        shutil.copytree(EXPORT_1_0_0, out)
    else:
        base_export(world, out, kind)
    second_part(world, ids)
    world.forget()
    events = Listener()

    outcome = update(world, out, events=events)
    calls, downloads = world.calls, world.downloads

    world.export(tmp_path / "full", END_OF_SECOND)
    assert_same_export(out, tmp_path / "full", old_format=kind != "today")
    assert not outcome.partial and events.warnings == []
    # something of everything is in there
    markdown = (out / "messages.md").read_text("utf-8")
    assert '- [thread] "About the chart" 2 messages' in markdown  # on a message of the first part
    assert '- [thread] "Parser "v2"" 3 messages' in markdown  # it was 2
    assert "| archived: yes | locked: yes" in markdown and "tags: Solved, Question" in markdown
    assert "(@student_b) reply-to" not in markdown and '@student_b reply-to Student A: "When is the' in markdown
    order = [t["name"] for t in manifest_of(out)["channels"][0]["thread_list"]]
    assert order == ["Books", 'Parser "v2"', "Room change", "About the chart"]  # by the time they were created
    # only what is new was asked for: one page per channel and per thread with news, no page of old history
    calls.pop("/users/@me/guilds", None)  # the first run of all fills the cache of servers
    threads = {path for path in calls if path.endswith("/messages") and path.split("/")[2] not in (GENERAL, NEWS)}
    assert calls == Counter(
        [f"/guilds/{FIT}/channels", f"/channels/{GENERAL}/messages", f"/channels/{NEWS}/messages", *threads]
        + 2 * [f"/channels/{channel}/threads/search" for channel in (GENERAL, NEWS, FORUM)]
    )
    assert len(threads) == 5  # of 7
    assert downloads == Counter([SLIDES, SKETCH])  # the four old files were not touched


def test_the_report_of_an_update(tmp_path, world):
    ids = first_part(world)
    out = base_export(world, tmp_path / "export")
    second_part(world, ids)
    outcome = update(world, out)
    assert outcome.updated == {
        "created": "2026-11-03T12:00:00+01:00",
        "from": "2026-10-30T18:00:00+01:00",
        "to": "2026-11-03T12:00:00+01:00",
        "new_messages": 8,
        "replaced_messages": 0,
    }
    data = manifest_of(out)
    assert data["updates"] == [outcome.updated] and data["first_created"] == "2026-10-30T18:00:00+01:00"
    assert data["created"] == "2026-11-03T12:00:00+01:00" and data["request"]["since_last"] is False
    assert data["request"]["from"] == "2026-10-20T00:00:00+01:00" and data["request"]["to"] == data["created"]
    # the results are what this run fetched, the counts are of the whole export
    assert sum(result.total_messages for result in outcome.results) == 8
    assert outcome.message_count == 24 == len(texts(out)) and outcome.channel_count == 3
    assert outcome.exported.path == out
    assert not paths.data_dir().joinpath("sync-state.json").exists()


@pytest.mark.parametrize("kind", FORMATS)
def test_several_updates_in_a_row(tmp_path, world, kind):
    ids = first_part(world)
    out = base_export(world, tmp_path / "export", kind)
    second_part(world, ids)
    steps = [at(10, 31, 12, 0), at(11, 1, 9, 3), at(11, 1, 9, 3), END_OF_SECOND]
    new = [update(world, out, now).updated["new_messages"] for now in steps]
    assert sum(new) == 8 and new[2] == 0 and all(new[i] for i in (0, 1, 3))
    world.export(tmp_path / "full", END_OF_SECOND)
    assert_same_export(out, tmp_path / "full", old_format=kind == "1.0.0")
    data = manifest_of(out)
    assert [entry["new_messages"] for entry in data["updates"]] == new
    assert [entry["from"] for entry in data["updates"][1:]] == [entry["to"] for entry in data["updates"][:-1]]
    assert data["first_created"] == "2026-10-30T18:00:00+01:00"


# --- the problems this is about ----------------------------------------------------------------------------


def test_a_later_window_into_the_export_warns_before_it_replaces_the_history(tmp_path, world):
    """Problem 1: `--from <end of the export> --out <export>` left only the new messages, without a word."""
    ids = first_part(world)
    out = base_export(world, tmp_path / "export")
    second_part(world, ids)
    events = Listener()
    asked: list[str] = []
    world.before = lambda request: asked.append(request.url.path) if not events.warnings else None
    world.run(
        MessagesRequest(channels=(GENERAL,), out_dir=str(out), from_="2026-10-30T18:00"), END_OF_SECOND, events=events
    )
    assert OLD_QUESTION not in texts(out)  # still what a normal export does
    assert len(events.warnings) == 1
    assert "older than 2026-10-30 18:00 and the channels" not in events.warnings[0]
    assert "the channels #news, #questions and what is older than 2026-10-30 18:00" in events.warnings[0]
    assert "--update" in events.warnings[0]
    assert not any(path.endswith("/messages") for path in asked)  # told before the first message was asked for


@pytest.mark.parametrize("news", [True, False], ids=["news", "no news"])
def test_since_last_into_an_export_is_refused(tmp_path, world, news):
    """Problem 2: it left only the new messages, without the unchanged channels; without any news nothing at all."""
    ids = first_part(world)
    world.run(MessagesRequest(channels=(GENERAL, NEWS), since_last=True, threads=False), END_OF_FIRST)  # the state
    out = base_export(world, tmp_path / "export", "today", END_OF_FIRST, GENERAL, NEWS, threads=False)
    if news:
        second_part(world, ids)
    saved = tree(out)
    world.forget()
    with pytest.raises(DiscoopError) as caught:
        world.run(
            MessagesRequest(channels=(GENERAL, NEWS), out_dir=str(out), since_last=True, threads=False), END_OF_SECOND
        )
    assert caught.value.code == ExitCode.BAD_ARGS and f'--update "{out}"' in caught.value.hint
    assert world.api_log == []  # not even who the user is
    assert tree(out) == saved


def test_an_export_continues_without_a_gap_where_since_last_has_one(tmp_path, world):
    """Problem 3: a normal export leaves no sync state, so the first `--since-last` after it fetched only 24 hours."""
    ids = first_part(world)
    out = base_export(world, tmp_path / "export")
    second_part(world, ids)  # one message is older than 24 hours
    events = Listener()
    request = MessagesRequest(channels=(GENERAL,), out_dir=str(tmp_path / "separate"), since_last=True)
    world.run(request, END_OF_SECOND, events=events)
    assert "The deadline moved to Monday" not in texts(tmp_path / "separate")
    assert sum("--update DIR" in note for note in events.notes) == 1  # it tells what to use instead
    update(world, out)
    assert "The deadline moved to Monday" in texts(out) and OLD_QUESTION in texts(out)


def test_since_last_into_an_export_zip_is_refused(tmp_path, world):
    first_part(world)
    target = tmp_path / "export.zip"
    world.run(MessagesRequest(channels=(NEWS,), zip_file=str(target), from_=FROM), END_OF_FIRST)
    saved = target.read_bytes()
    world.forget()
    with pytest.raises(DiscoopError) as caught:
        world.run(MessagesRequest(channels=(NEWS,), zip_file=str(target), since_last=True), END_OF_SECOND)
    assert caught.value.code == ExitCode.BAD_ARGS and "new --zip file" in caught.value.hint
    assert world.api_log == [] and target.read_bytes() == saved


def test_an_interrupted_since_last_run_without_a_target_still_continues(tmp_path, world):
    first_part(world)
    request = MessagesRequest(channels=(GENERAL, NEWS), out_dir=str(tmp_path / "new"), since_last=True)
    with pytest.raises(Cancelled):
        world.run(request, END_OF_FIRST, events=Listener(stop_after=1))
    events = Listener()
    outcome = world.run(request, END_OF_FIRST, events=events)
    assert outcome.resumed == 1 and events.resumes == [(1, 2)] and outcome.exported.complete


def test_an_export_made_with_since_last_can_be_updated(tmp_path, world):
    ids = first_part(world)
    state = MessagesRequest(channels=(GENERAL, NEWS), since_last=True)
    world.run(state, at(10, 22, 12, 0))
    out = tmp_path / "export"
    world.run(MessagesRequest(channels=(GENERAL, NEWS), since_last=True, out_dir=str(out)), END_OF_FIRST)
    assert manifest_of(out)["request"]["from"] == "2026-10-29T18:00:00+01:00"  # not where its messages begin
    before = texts(out)
    assert "Read https://www.fit.vut.cz/study/ first." in before and OLD_QUESTION not in before
    second_part(world, ids)
    update(world, out)
    data = manifest_of(out)
    assert data["request"]["from"] == "2026-10-23T11:00:00+01:00" and data["request"]["since_last"] is False
    assert set(texts(out)) >= {*before, "The deadline moved to Monday", "The dragon book", "Done"}
    assert update(world, out, END_OF_SECOND + timedelta(hours=1)).updated["new_messages"] == 0


def since_last_export(world: World, folder: Path, *channels: str, **fields: Any) -> Path:
    """What `--since-last --out` writes: the news between 22 October and END_OF_FIRST."""
    world.run(MessagesRequest(channels=channels, since_last=True, **fields), at(10, 22, 12, 0))
    request = MessagesRequest(channels=channels, since_last=True, out_dir=str(folder), **fields)
    world.run(request, END_OF_FIRST)
    return folder


def test_an_update_tells_which_channels_an_export_made_with_since_last_has(tmp_path, world):
    first_part(world)
    out = since_last_export(world, tmp_path / "export", GENERAL, NEWS, threads=False)
    assert [item["channel"]["id"] for item in manifest_of(out)["channels"]] == [GENERAL]
    events = Listener()
    update(world, out, events=events)
    assert len(events.warnings) == 1 and "It has #project-help, and only these" in events.warnings[0]
    events = Listener()
    update(world, out, END_OF_SECOND + timedelta(hours=1), events=events)
    assert events.warnings == []  # from now on it is like any other


def test_threads_an_export_made_with_since_last_could_not_list(tmp_path, world):
    """Its threads are known up to the last sync, which is long before the `from` of its manifest."""
    ids = first_part(world)
    world.post(ids["parser"], at(10, 22, 20, 0), "Between the last sync and all that the export has")
    world.run(MessagesRequest(channels=(GENERAL,), since_last=True), at(10, 22, 12, 0))
    world.search_status[GENERAL] = 403
    out = tmp_path / "export"
    assert world.run(MessagesRequest(channels=(GENERAL,), since_last=True, out_dir=str(out)), END_OF_FIRST).partial
    assert "D105 instead of E112" not in texts(out)  # 24 October, in a thread
    world.search_status.clear()
    second_part(world, ids)
    assert not update(world, out).partial
    assert {"D105 instead of E112", "Between the last sync and all that the export has"} <= set(texts(out))


def test_an_empty_export_made_with_since_last_is_refused(tmp_path, world):
    first_part(world)
    out = tmp_path / "export"
    for folder in (None, str(out)):
        request = MessagesRequest(channels=(NEWS,), since_last=True, threads=False, out_dir=folder)
        world.run(request, END_OF_FIRST + timedelta(hours=1))
    assert manifest_of(out)["channels"] == []
    with pytest.raises(DiscoopError, match="has no channel"):
        update(world, out)


# --- little or nothing new ----------------------------------------------------------------------------------


@pytest.mark.parametrize("kind", FORMATS)
def test_nothing_new(tmp_path, world, kind):
    first_part(world)
    out = base_export(world, tmp_path / "export", kind)
    saved = tree(out)
    world.forget()
    outcome = update(world, out)
    assert outcome.updated["new_messages"] == 0 and not outcome.partial
    # the channel list, a page of each text channel, two thread lists per channel; and the forum post with the newest
    # message, which is where the search for active threads begins
    assert sum(world.calls.values()) == 1 + 2 + 3 * 2 + 1 and world.downloads == Counter()
    have = tree(out)
    assert have.keys() == saved.keys()
    assert manifest_of(out)["request"]["to"] == "2026-11-03T12:00:00+01:00"  # it reaches further now
    assert set(read_to(out).values()) == {"2026-11-03T12:00:00+01:00"}
    assert b".. 2026-11-03 12:00 (UTC+01:00)" in have["messages.md"]
    old_range, new_range = b".. 2026-10-30 18:00 (", b".. 2026-11-03 12:00 ("
    assert have["messages.md"] == saved["messages.md"].replace(old_range, new_range)
    assert texts(out) == texts(out) and len(texts(out)) == 16


def test_news_in_one_of_two_channels(tmp_path, world):
    first_part(world)
    out = base_export(world, tmp_path / "export", "today", END_OF_FIRST, GENERAL, NEWS)
    news = (out / "channels" / "news.md").read_text("utf-8")
    world.post(GENERAL, at(11, 2, 9, 0), "Only here")
    assert update(world, out).updated["new_messages"] == 1
    assert (out / "channels" / "news.md").read_text("utf-8") == news.replace("10-30 18:00", "11-03 12:00")
    assert texts(out)[-1] == "The library is closed on Friday"  # the channels keep their order
    world.export(tmp_path / "full", END_OF_SECOND, GENERAL, NEWS)
    assert_same_export(out, tmp_path / "full")


@pytest.mark.parametrize("kind", FORMATS)
def test_news_only_in_an_old_thread(tmp_path, world, kind):
    ids = first_part(world)
    out = base_export(world, tmp_path / "export", kind)
    world.post(ids["closed"], at(11, 2, 9, 0), "Back in E112")
    world.set_thread(ids["closed"], archived=False)
    assert update(world, out).updated["new_messages"] == 1
    world.export(tmp_path / "full", END_OF_SECOND)
    assert_same_export(out, tmp_path / "full", old_format=kind == "1.0.0")


@pytest.mark.parametrize("kind", FORMATS)
def test_a_new_thread_in_a_channel_that_had_none(tmp_path, world, kind):
    first_part(world)
    out = base_export(world, tmp_path / "export", kind, END_OF_FIRST, NEWS)
    late = world.open_thread(NEWS, at(10, 31, 7, 0), "Which Friday?")  # more than 24 hours before the update
    world.post(late, at(10, 31, 7, 1), "The next one?")
    update(world, out)
    world.export(tmp_path / "full", END_OF_SECOND, NEWS)
    assert_same_export(out, tmp_path / "full")


@pytest.mark.parametrize("kind", FORMATS)
def test_an_empty_channel_and_an_empty_thread_go_on_from_the_end_of_the_export(tmp_path, world, kind):
    """Not from the last 24 hours."""
    first_part(world)
    world.channel("204", "quiet")
    silent = world.open_thread("204", at(10, 29, 9, 0), "Nobody answers")
    out = base_export(world, tmp_path / "export", kind, END_OF_FIRST, "204")
    assert texts(out) == []
    world.post("204", at(10, 30, 18, 30), "First")  # half an hour after the export
    world.post(silent, at(10, 30, 19, 0), "Hello?")
    assert update(world, out).updated["new_messages"] == 2
    world.export(tmp_path / "full", END_OF_SECOND, "204")
    assert_same_export(out, tmp_path / "full")


@pytest.mark.parametrize("kind", FORMATS)
def test_the_end_of_the_export_may_be_later_than_the_run(tmp_path, world, kind):
    """`--to 2026-10-30` at 18:00 means until midnight, but what came after 18:00 was not there yet."""
    first_part(world)
    world.channel("204", "quiet")
    out = base_export(world, tmp_path / "export", kind, END_OF_FIRST, NEWS, "204", to="2026-10-30")
    assert manifest_of(out)["request"]["to"] == "2026-10-31T00:00:00+01:00"
    thread = world.open_thread(NEWS, at(10, 30, 20, 0), "This evening")
    for place in (NEWS, "204", thread):
        world.post(place, at(10, 30, 21, 0), f"after the run in {place}")
    outcome = update(world, out)
    assert outcome.updated["new_messages"] == 3 and outcome.updated["from"] == "2026-10-30T18:00:00+01:00"
    world.export(tmp_path / "full", END_OF_SECOND, NEWS, "204")
    assert_same_export(out, tmp_path / "full")


def test_a_reply_the_first_run_could_not_see_yet_is_found_later(tmp_path, world):
    """The clock of the computer may be ahead of Discord's, and the thread list may lag: a thread that was active just
    before `read_to` is looked at again."""
    ids = first_part(world)
    out = base_export(world, tmp_path / "export")
    world.post(ids["closed"], END_OF_FIRST - timedelta(minutes=4), "Just now")
    update(world, out)
    assert "Just now" in texts(out)


@pytest.mark.parametrize("option", [{"include_system": True}, {"threads": False}, {"no_files": True}])
def test_the_options_of_the_export_are_kept(tmp_path, world, option):
    ids = first_part(world)
    world.post(GENERAL, at(10, 28, 9, 0), "", type=7)  # somebody joined
    out = base_export(world, tmp_path / "export", "today", END_OF_FIRST, GENERAL, NEWS, **option)
    second_part(world, ids)
    world.post(GENERAL, at(11, 2, 9, 0), "", type=7)
    world.forget()
    update(world, out)
    assert (world.downloads == Counter()) == ("no_files" in option)
    assert any("threads" in path for path in world.calls) == ("threads" not in option)
    if "threads" in option:
        # Without threads nothing is asked about them, so only reading the old message again shows a thread opened on
        # it since. A new export has that line, an update has it with an --overlap that reaches the message.
        assert "About the chart" not in (out / "messages.md").read_text("utf-8")
        update(world, out, overlap="52w")
    world.export(tmp_path / "full", END_OF_SECOND, GENERAL, NEWS, **option)
    assert_same_export(out, tmp_path / "full")


def test_the_same_option_may_be_given_again(tmp_path, world):
    first_part(world)
    out = base_export(world, tmp_path / "export", "today", END_OF_FIRST, NEWS, threads=False, no_files=True)
    assert not update(world, out, threads=False, no_files=True).partial


def test_mentions_get_the_names_of_authors_the_export_knows(tmp_path, world):
    """Discord lists the mentioned users with a message; where it does not (a forwarded one), the names are known."""
    first_part(world)
    out = base_export(world, tmp_path / "export")
    world.post(GENERAL, at(11, 2, 9, 0), f"Ask <@{USER_A['id']}>", author=USER_B)
    update(world, out)
    assert "Ask @Student A" in texts(out)


# --- a channel that changed or is gone ---------------------------------------------------------------------


@pytest.mark.parametrize("kind", FORMATS)
def test_a_renamed_channel_keeps_its_folder(tmp_path, world, kind):
    ids = first_part(world)
    out = base_export(world, tmp_path / "export", kind)
    second_part(world, ids)
    world.find(GENERAL)["name"] = "project-1"
    world.forget()
    assert not update(world, out).partial
    assert world.downloads == Counter([SLIDES, SKETCH])
    files = tree(out)
    assert "channels/project-help.md" in files and "channels/project-1.md" not in files
    assert f"files/project-help/{PDF}_assignment.pdf" in files and f"files/project-help/{SLIDES}_slides.pdf" in files
    assert files["channels/project-help.md"].startswith(b"# VUT FIT / #project-1\n")
    lines = [json.loads(line) for line in files["messages.jsonl"].decode().split("\n") if line]
    assert {m["channel"]["name"] for m in lines if m["channel"]["id"] == GENERAL} == {"project-1"}
    assert OLD_QUESTION in texts(out)
    # and once more, now that the names of the channel and of its folder differ
    assert update(world, out, END_OF_SECOND + timedelta(hours=1)).updated["new_messages"] == 0
    assert tree(out).keys() == files.keys()


def gone_from_list(world: World) -> None:
    world.channels = [channel for channel in world.channels if channel["id"] != NEWS]


def no_access(world: World) -> None:
    world.status[NEWS] = 403


def deleted(world: World) -> None:
    world.status[NEWS] = 404


def hidden(world: World) -> None:
    world.hidden.add(NEWS)


@pytest.mark.parametrize("kind", FORMATS)
@pytest.mark.parametrize("lose", [gone_from_list, no_access, deleted, hidden])
def test_a_channel_that_cannot_be_read_any_more_keeps_its_content(tmp_path, world, kind, lose):
    ids = first_part(world)
    out = base_export(world, tmp_path / "export", kind)
    second_part(world, ids)
    channels, news = list(world.channels), (out / "channels" / "news.md").read_text("utf-8")
    lose(world)
    events = Listener()
    outcome = update(world, out, events=events)
    assert outcome.partial and len(outcome.kept) == 1 and outcome.skipped == []
    assert len(events.skips) == 1 and events.skips[0].startswith("#news was not updated: ")
    assert events.skips[0].endswith("What the export has of it stays.")
    assert outcome.updated["new_messages"] == 8  # the others were updated
    data = manifest_of(out)
    assert data["partial"] is True and data["skipped_channels"] == [] and data["complete"] is True
    assert [item["channel"]["id"] for item in data["channels"]] == [GENERAL, NEWS, FORUM]
    assert read_to(out)[NEWS] == "2026-10-30T18:00:00+01:00"  # and it does not claim more
    assert (out / "channels" / "news.md").read_text("utf-8") == news.replace("10-30 18:00", "11-03 12:00")

    # It comes back: what was posted meanwhile is not lost, in the channel and in a thread that is quiet again
    world.channels, world.status, world.hidden = channels, {}, set()
    thread = world.open_thread(NEWS, at(10, 31, 7, 0), "Which Friday?")
    world.post(thread, at(10, 31, 7, 1), "The next one?")
    world.post(NEWS, at(11, 1, 7, 0), "It is open again")
    later = END_OF_SECOND + timedelta(days=2)
    outcome = update(world, out, later)
    assert not outcome.partial and outcome.updated["new_messages"] == 2
    world.export(tmp_path / "full", later)
    assert_same_export(out, tmp_path / "full", old_format=kind == "1.0.0")


@pytest.mark.parametrize("lose", [gone_from_list, no_access, deleted, hidden])
def test_the_only_channel_is_gone(tmp_path, world, lose):
    first_part(world)
    out = base_export(world, tmp_path / "export", "today", END_OF_FIRST, NEWS)
    saved = tree(out)
    lose(world)
    with pytest.raises(DiscoopError) as caught:
        update(world, out)
    assert caught.value.code in (ExitCode.NOT_FOUND, ExitCode.NO_ACCESS)
    assert tree(out) == saved and not export.staging_path(out).exists()


def test_every_channel_is_gone(tmp_path, world):
    first_part(world)
    out = base_export(world, tmp_path / "export")
    saved = tree(out)
    world.guild_status = 403  # the user left the server
    with pytest.raises(DiscoopError) as caught:
        update(world, out)
    assert caught.value.code == ExitCode.NO_ACCESS and "left unchanged" in caught.value.message
    assert tree(out) == saved and not export.staging_path(out).exists()


def test_a_forum_whose_posts_cannot_be_listed_keeps_its_content(tmp_path, world):
    ids = first_part(world)
    out = base_export(world, tmp_path / "export")
    second_part(world, ids)
    world.search_status[FORUM] = 403
    outcome = update(world, out)
    assert outcome.partial and len(outcome.kept) == 1 and "It does not start" in texts(out)
    world.search_status.clear()
    assert not update(world, out).partial
    world.export(tmp_path / "full", END_OF_SECOND)
    assert_same_export(out, tmp_path / "full")


def test_a_channel_that_answers_nothing_at_all_is_not_taken_as_read(tmp_path, world):
    """Without the Read Message History permission Discord answers with an empty list, not with an error."""
    first_part(world)
    out = base_export(world, tmp_path / "export", "today", END_OF_FIRST, NEWS)
    messages, world.messages[NEWS] = world.messages[NEWS], []
    events = Listener()
    assert update(world, out, events=events).partial
    assert len(events.warnings) == 1 and "Read Message History" in events.warnings[0]
    assert texts(out) == ["The library is closed on Friday"]
    assert read_to(out)[NEWS] == "2026-10-27T08:00:00+01:00"  # its newest message: up to there it is complete
    world.messages[NEWS] = messages
    assert not update(world, out).partial


def test_a_thread_that_answers_nothing_at_all_is_not_taken_as_read(tmp_path, world):
    """The same for a post of a forum, which has no messages of its own to notice it by."""
    ids = first_part(world)
    out = base_export(world, tmp_path / "export")
    second_part(world, ids)
    messages, world.messages[ids["open"]] = world.messages[ids["open"]], []
    outcome = update(world, out)
    assert outcome.partial and outcome.thread_problems == 1
    assert "I see only ten" in texts(out) and read_to(out)[FORUM] == "2026-10-28T16:00:00+01:00"
    world.messages[ids["open"]] = messages
    assert not update(world, out).partial
    world.export(tmp_path / "full", END_OF_SECOND)
    assert_same_export(out, tmp_path / "full")


def test_a_channel_the_first_run_had_to_skip(tmp_path, world):
    ids = first_part(world)
    world.status[NEWS] = 403
    out = base_export(world, tmp_path / "export")
    assert manifest_of(out)["skipped_channels"] == [{"id": NEWS, "reason": "no_access"}]
    second_part(world, ids)
    # still not readable: it stays skipped, the rest is updated
    outcome = update(world, out, at(10, 31, 12, 0))
    assert outcome.partial and len(outcome.skipped) == 1 and outcome.kept == []
    assert manifest_of(out)["skipped_channels"] == [{"id": NEWS, "reason": "no_access"}]
    # gone altogether: the same
    world.hidden.add(NEWS)
    assert update(world, out, at(11, 1, 12, 0)).partial
    assert manifest_of(out)["skipped_channels"] == [{"id": NEWS, "reason": "no_access"}]
    # readable now: it was never read, so all of it is fetched, and it stands where a full export has it
    world.hidden.clear()
    world.status.clear()
    outcome = update(world, out)
    assert not outcome.partial and "The library is closed on Friday" in texts(out)
    world.export(tmp_path / "full", END_OF_SECOND)
    assert_same_export(out, tmp_path / "full")


def test_a_thread_can_be_a_target_itself(tmp_path, world):
    """It is not in the channel list of the server."""
    ids = first_part(world)
    out = base_export(world, tmp_path / "export", "today", END_OF_FIRST, ids["parser"])
    second_part(world, ids)
    assert update(world, out).updated["new_messages"] == 1
    world.export(tmp_path / "full", END_OF_SECOND, ids["parser"])
    assert_same_export(out, tmp_path / "full")


# --- problems with threads ----------------------------------------------------------------------------------


def test_threads_the_first_run_could_not_list_are_found_by_the_update(tmp_path, world):
    ids = first_part(world)
    world.search_status[GENERAL] = 403
    out = tmp_path / "export"
    assert world.export(out, END_OF_FIRST).partial
    assert read_to(out)[GENERAL] == "2026-10-20T00:00:00+01:00" and manifest_of(out)["partial"] is True
    assert "Recursive descent?" not in texts(out)
    second_part(world, ids)
    # the problem stays: the channel itself goes on, its threads are not given up
    outcome = update(world, out, at(11, 1, 12, 0))
    assert outcome.partial and outcome.thread_problems == 1 and "The deadline moved to Monday" in texts(out)
    assert read_to(out)[GENERAL] == "2026-10-20T00:00:00+01:00"
    world.search_status.clear()
    assert not update(world, out).partial
    world.export(tmp_path / "full", END_OF_SECOND)
    assert_same_export(out, tmp_path / "full")


def test_a_problem_in_an_export_of_the_whole_history(tmp_path, world):
    ids = first_part(world)
    world.search_status[GENERAL] = 403
    out = tmp_path / "export"
    world.export(out, END_OF_FIRST, GENERAL, from_="all")
    assert read_to(out)[GENERAL] is None
    world.search_status.clear()
    second_part(world, ids)
    update(world, out)
    world.export(tmp_path / "full", END_OF_SECOND, GENERAL, from_="all")
    assert "Any good book?" in texts(out)
    assert_same_export(out, tmp_path / "full")


@pytest.mark.parametrize("kind", FORMATS)
def test_a_thread_that_cannot_be_read_now_is_read_by_the_next_update(tmp_path, world, kind):
    ids = first_part(world)
    out = base_export(world, tmp_path / "export", kind)
    second_part(world, ids)
    world.status[ids["parser"]] = 403
    outcome = update(world, out)
    assert outcome.partial and outcome.thread_problems == 1
    assert "Recursive descent?" in texts(out) and "Done" not in texts(out)
    assert read_to(out) == {
        GENERAL: "2026-10-26T14:00:00+01:00", NEWS: "2026-11-03T12:00:00+01:00", FORUM: "2026-11-03T12:00:00+01:00"
    }  # fmt: skip
    world.status.clear()
    assert update(world, out, END_OF_SECOND + timedelta(days=9)).updated["new_messages"] == 1
    world.export(tmp_path / "full", END_OF_SECOND + timedelta(days=9))
    assert_same_export(out, tmp_path / "full", old_format=kind == "1.0.0")


# --- the clock of the computer -----------------------------------------------------------------------------


@pytest.mark.parametrize("ahead", [timedelta(minutes=50), timedelta(hours=3), timedelta(days=30)])
def test_a_clock_that_was_ahead_hides_no_reply(tmp_path, world, ahead):
    """`read_to` is what the clock said. The replies between the real time and that would be missing for good."""
    ids = first_part(world)
    out = tmp_path / "export"
    world.export(out, END_OF_FIRST + ahead)
    world.post(ids["closed"], END_OF_FIRST + timedelta(minutes=30), "Back in E112")
    second_part(world, ids)
    update(world, out)
    world.export(tmp_path / "full", END_OF_SECOND)
    assert "Back in E112" in texts(out) and texts(out) == texts(tmp_path / "full")


def test_a_clock_that_was_ahead_in_an_update_that_had_a_problem(tmp_path, world):
    """The problem holds `read_to` back, also behind the messages that were read in spite of it."""
    ids = first_part(world)
    out = tmp_path / "export"
    world.export(out, END_OF_FIRST + timedelta(days=2))
    world.post(ids["closed"], at(10, 30, 20, 0), "Back in E112")
    world.post(GENERAL, at(11, 1, 20, 0), "News of the channel")
    world.search_status[GENERAL] = 403
    assert update(world, out, at(11, 2, 12, 0)).partial and "News of the channel" in texts(out)
    world.search_status.clear()
    update(world, out)
    assert "Back in E112" in texts(out)


# --- the Read Message History permission was missing ---------------------------------------------------------


@pytest.mark.parametrize("place", [GENERAL, FORUM])
def test_a_new_thread_that_answers_nothing_is_a_problem(tmp_path, world, place):
    """Discord answers with an empty list, not with an error. The thread is not in the export, so only the list of
    threads says that it has messages."""
    ids = first_part(world)
    out = base_export(world, tmp_path / "export")
    second = second_part(world, ids)
    thread = second["late thread"] if place == GENERAL else second["post"]
    if place == FORUM:
        world.post(thread, at(11, 3, 10, 0), "Until Friday")
    messages, world.messages[thread] = world.messages[thread], []
    events = Listener()
    outcome = update(world, out, events=events)
    assert outcome.partial and outcome.thread_problems == 1
    assert len(events.warnings) == 1 and "Read Message History" in events.warnings[0]
    world.messages[thread] = messages
    assert not update(world, out, END_OF_SECOND + timedelta(days=5)).partial
    world.export(tmp_path / "full", END_OF_SECOND + timedelta(days=5))
    assert_same_export(out, tmp_path / "full")


def test_a_silent_forum_is_a_problem_even_if_its_posts_have_no_replies(tmp_path, world):
    """`message_count` of a post without replies is 0, but the post itself is a message."""
    world.channel("212", "ideas", 15)
    out = base_export(world, tmp_path / "export", "today", END_OF_FIRST, "212")
    post = world.open_thread("212", at(11, 1, 9, 0), "Anybody?")
    world.post(post, at(11, 1, 9, 0), "Is anybody here?")
    messages, world.messages[post] = world.messages[post], []
    assert update(world, out).partial
    world.messages[post] = messages
    assert update(world, out).updated["new_messages"] == 1 and "Is anybody here?" in texts(out)


def test_an_export_made_without_the_permission_is_completed_later(tmp_path, world):
    """All of it is empty then, and the first run cannot know it of a channel. Nothing is certain in such a channel."""
    ids = first_part(world)
    messages, world.messages = world.messages, {place: [] for place in world.messages}
    out = tmp_path / "export"
    assert world.export(out, END_OF_FIRST).partial and texts(out) == []
    world.messages = messages
    second_part(world, ids)
    assert not update(world, out).partial
    world.export(tmp_path / "full", END_OF_SECOND)
    assert_same_export(out, tmp_path / "full")


def test_a_thread_whose_messages_were_all_deleted_is_no_problem(tmp_path, world):
    first_part(world)
    out = base_export(world, tmp_path / "export")
    thread = world.open_thread(GENERAL, at(11, 1, 9, 0), "Never mind")
    world.delete(thread, world.post(thread, at(11, 1, 9, 1), "A mistake"))
    world.find(thread)["message_count"] = 0
    events = Listener()
    assert not update(world, out, events=events).partial and events.warnings == []


# --- interrupted ---------------------------------------------------------------------------------------------


def cancel(world: World, events: Listener) -> None:
    events.stop_after = 2


def press_ctrl_c(world: World, events: Listener) -> None:
    def before(request: httpx.Request) -> None:
        if request.url.path.endswith(f"/channels/{NEWS}/messages"):
            raise KeyboardInterrupt

    world.before = before


def break_the_api(world: World, events: Listener) -> None:
    world.status[NEWS] = 500


@pytest.mark.parametrize("kind", FORMATS)
@pytest.mark.parametrize(
    ("stop", "error", "saved"),
    [(cancel, Cancelled, 2), (press_ctrl_c, KeyboardInterrupt, 1), (break_the_api, DiscoopError, 1)],
)
def test_an_interrupted_update_leaves_the_export_alone_and_continues(tmp_path, world, kind, stop, error, saved):
    ids = first_part(world)
    out = base_export(world, tmp_path / "export", kind)
    before = tree(out)
    second_part(world, ids)
    events = Listener()
    stop(world, events)
    with pytest.raises(error):
        update(world, out, events=events)
    assert tree(out) == before
    assert manifest_of(export.staging_path(out))["complete"] is False

    world.before, world.status = None, {}
    world.post(GENERAL, END_OF_SECOND + timedelta(minutes=5), "Too late for this update")
    world.forget()
    events = Listener()
    outcome = update(world, out, END_OF_SECOND + timedelta(minutes=20), events=events)
    assert events.resumes == [(saved, 3)] and outcome.resumed == saved
    assert len(events.warnings) == 1 and "only reaches until 2026-11-03 12:00" in events.warnings[0]
    assert not any(f"/channels/{GENERAL}/" in path for path in world.calls)  # not fetched again
    assert outcome.updated["new_messages"] == 8  # also those the first run fetched
    world.export(tmp_path / "full", END_OF_SECOND)  # it reaches until the first run began
    assert_same_export(out, tmp_path / "full", old_format=kind == "1.0.0")
    assert update(world, out, END_OF_SECOND + timedelta(hours=1)).updated["new_messages"] == 1


def test_what_the_interrupted_run_could_not_read_still_counts(tmp_path, world):
    """The first run keeps a channel it may not read, the second one continues after it: the result is partial."""
    first_part(world)
    out = base_export(world, tmp_path / "export")
    world.status[GENERAL] = 403
    with pytest.raises(Cancelled):
        update(world, out, events=Listener(stop_after=1))
    world.status.clear()
    outcome = update(world, out)
    assert outcome.resumed == 2 and outcome.partial and outcome.kept == []
    assert manifest_of(out)["partial"] is True and read_to(out)[GENERAL] == "2026-10-30T18:00:00+01:00"
    assert not update(world, out).partial


def test_the_unfinished_run_of_a_normal_export_and_of_an_update_do_not_mix(tmp_path, world):
    ids = first_part(world)
    out = base_export(world, tmp_path / "export")
    second_part(world, ids)
    normal = MessagesRequest(channels=(GENERAL, NEWS, FORUM), out_dir=str(out), from_=FROM)
    with pytest.raises(Cancelled):
        update(world, out, events=Listener(stop_after=1))
    events = Listener()
    with pytest.raises(Cancelled):
        events.stop_after = 1
        world.run(normal, END_OF_SECOND, events=events)
    assert events.resumes == []
    events = Listener()
    assert update(world, out, events=events).resumed == 0 and events.resumes == []
    world.export(tmp_path / "full", END_OF_SECOND)
    assert_same_export(out, tmp_path / "full")


def test_an_unfinished_update_of_another_state_of_the_export_is_not_continued(tmp_path, world):
    ids = first_part(world)
    out = base_export(world, tmp_path / "export")
    second_part(world, ids)
    with pytest.raises(Cancelled):
        update(world, out, events=Listener(stop_after=1))
    kept = tmp_path / "kept"
    shutil.move(export.staging_path(out), kept)
    update(world, out, at(10, 31, 12, 0))  # the export is another one now
    shutil.move(kept, export.staging_path(out))
    assert update(world, out).resumed == 0
    with pytest.raises(Cancelled):
        update(world, out, events=Listener(stop_after=1), overlap="2d")
    assert update(world, out).resumed == 0  # another overlap would have fetched something else


@pytest.mark.parametrize("kind", FORMATS)
@pytest.mark.parametrize(
    "point",
    [
        f"files/project-help/{SLIDES}_slides.pdf",
        f"files/project-help/{SKETCH}_sketch.png",
        "channels/project-help.md",
        "channels/questions.md",
        "messages.md",
        "messages.jsonl",
        "parts/part-002.md",
        "manifest.json",
    ],
)
def test_a_crash_in_the_middle_of_publishing_is_repaired_by_the_next_update(tmp_path, world, monkeypatch, kind, point):
    ids = first_part(world)
    out = base_export(world, tmp_path / "export", kind, max_tokens=200)
    second_part(world, ids)
    replace_file = export.replace_file

    def failing(source: Path, target: Path, **options: Any) -> None:
        if Path(target) == out / point:
            raise PermissionError(f"{point} is in use")
        replace_file(source, target, **options)

    with monkeypatch.context() as patch:
        patch.setattr(export, "replace_file", failing)
        with pytest.raises(DiscoopError, match="Cannot write the export"):
            update(world, out)
    assert OLD_QUESTION in texts(out)

    events = Listener()
    outcome = update(world, out, events=events, max_tokens=200)
    assert not outcome.partial and events.warnings == []
    world.export(tmp_path / "full", END_OF_SECOND, max_tokens=200)
    assert_same_export(out, tmp_path / "full", old_format=kind == "1.0.0")


@pytest.mark.parametrize("point", ["messages.jsonl", "manifest.json"])
def test_an_export_another_one_half_replaced_is_refused(tmp_path, world, monkeypatch, point):
    """A normal export (not an update) was interrupted while it replaced this one. It may have more messages and yet
    begin later, so the numbers do not tell: the old beginning would be claimed for messages that lack it."""
    ids = first_part(world)
    out = base_export(world, tmp_path / "export", "today", at(10, 21, 12, 0), GENERAL, NEWS)
    second_part(world, ids)
    request = MessagesRequest(channels=(GENERAL, NEWS), from_="2026-10-21", out_dir=str(out))
    replace_file = export.replace_file

    def failing(source: Path, target: Path, **options: Any) -> None:
        if Path(target) == out / point:
            raise PermissionError(f"{point} is in use")
        replace_file(source, target, **options)

    with monkeypatch.context() as patch:
        patch.setattr(export, "replace_file", failing)
        with pytest.raises(DiscoopError, match="Cannot write the export"):
            world.run(request, END_OF_SECOND)
    if point == "messages.jsonl":  # still the messages of the old one
        assert OLD_QUESTION in texts(out)
        update(world, out)
        assert OLD_QUESTION in texts(out)
        return
    assert OLD_QUESTION not in texts(out) and manifest_of(out)["request"]["from"] == "2026-10-20T00:00:00+01:00"
    before = tree(out)
    with pytest.raises(DiscoopError, match="half replaced") as caught:
        update(world, out)
    assert caught.value.code == ExitCode.BAD_ARGS and tree(out) == before
    world.run(request, END_OF_SECOND)  # as the hint says
    assert update(world, out).updated["new_messages"] == 0


def test_an_export_that_changed_meanwhile_is_not_replaced(tmp_path, world):
    """By another run, or by a program that keeps the folder of two computers the same."""
    ids = first_part(world)
    out = base_export(world, tmp_path / "export")
    second_part(world, ids)
    other = Path(shutil.copytree(out, tmp_path / "other"))
    deleted = world.post(NEWS, at(11, 3, 11, 0), "Only the other run saw this")
    update(world, other)
    world.delete(NEWS, deleted)

    class Changes(Listener):
        def channel_done(self, result: Any) -> None:
            super().channel_done(result)
            if self.done == 1:
                shutil.rmtree(out)
                shutil.copytree(other, out)

    with pytest.raises(DiscoopError, match="changed by something else"):
        update(world, out, events=Changes())
    assert tree(out) == tree(other) and not export.staging_path(out).exists()
    update(world, out)
    assert "Only the other run saw this" in texts(out)


@pytest.mark.parametrize("what", ["lost", "twice", "garbage"])
def test_a_result_that_lacks_a_message_is_never_published(tmp_path, world, what):
    """The last safety net, for example for two updates writing to the same staging folder at once."""
    ids = first_part(world)
    out = base_export(world, tmp_path / "export")
    second_part(world, ids)
    before = tree(out)
    lines = export.staging_path(out) / "messages.jsonl"

    class Damages(Listener):
        def channel_done(self, result: Any) -> None:
            super().channel_done(result)
            if self.done == 3:
                first, second, *rest = lines.read_bytes().splitlines(keepends=True)
                new = {"lost": [second], "twice": [first, second, second], "garbage": [first, b"x" * len(second)]}
                lines.write_bytes(b"".join([*new[what], *rest]))

    with pytest.raises(DiscoopError, match="left unchanged"):
        update(world, out, events=Damages())
    assert tree(out) == before and not export.staging_path(out).exists()  # the next run does not continue it
    update(world, out)
    world.export(tmp_path / "full", END_OF_SECOND)
    assert_same_export(out, tmp_path / "full")


# --- --max-messages ----------------------------------------------------------------------------------------


@pytest.mark.parametrize("place", ["channel", "thread"])
def test_too_many_new_messages_change_nothing(tmp_path, world, place):
    """`fetch_messages` keeps the newest ones, so there would be a hole between them and the export."""
    ids = first_part(world)
    out = base_export(world, tmp_path / "export")
    before = tree(out)
    second_part(world, ids)
    target = NEWS if place == "channel" else ids["open"]
    for minute in range(5):
        world.post(target, at(11, 2, 9, minute), f"message {minute}")
    with pytest.raises(DiscoopError) as caught:
        update(world, out, max_messages=3)
    error = caught.value
    assert error.code == ExitCode.ERROR and "Stopped at --max-messages 3" in error.message
    assert ("#news (202)" if place == "channel" else "in #questions") in error.message
    assert "left unchanged" in error.message and "--max-messages 6" in error.hint
    assert tree(out) == before

    world.forget()
    events = Listener()
    outcome = update(world, out, END_OF_SECOND + timedelta(minutes=9), events=events, max_messages=100)
    assert outcome.resumed == (1 if place == "channel" else 2)  # it goes on where the first one stopped
    assert not any(f"/channels/{GENERAL}/" in path for path in world.calls)
    world.export(tmp_path / "full", END_OF_SECOND)
    assert_same_export(out, tmp_path / "full")


def test_the_limit_without_an_option(tmp_path, world, monkeypatch):
    """That of the export, but at least the default; and the export goes on saying what it was cut short with."""
    first_part(world)
    out = base_export(world, tmp_path / "export", "today", END_OF_FIRST, GENERAL, max_messages=4)
    data = manifest_of(out)
    assert data["truncated"] is True and data["channels"][0]["own_truncated"] is True
    for minute in range(30):
        world.post(GENERAL, at(11, 2, 9, minute), f"message {minute}")
    outcome = update(world, out)
    assert outcome.updated["new_messages"] == 30 and outcome.truncated_count == 1
    data = manifest_of(out)
    assert data["truncated"] is True and data["request"]["max_messages"] == 4
    assert "| truncated: yes (--max-messages 4)" in (out / "messages.md").read_text("utf-8")
    # one made with a higher limit keeps it
    monkeypatch.setattr("discoop.service.DEFAULT_MAX_MESSAGES", 10)
    big = base_export(world, tmp_path / "big", "today", at(11, 2, 8, 0), GENERAL, max_messages=40)
    assert update(world, big).updated["new_messages"] == 30


# --- --overlap ----------------------------------------------------------------------------------------------


def test_overlap_takes_the_new_version_and_keeps_what_was_deleted(tmp_path, world):
    ids = first_part(world)
    changed = world.post(GENERAL, at(10, 29, 9, 0), "Tpyo")
    removed = world.post(GENERAL, at(10, 29, 9, 30), "Deleted later")
    out = base_export(world, tmp_path / "export")
    second_part(world, ids)
    world.raw(GENERAL, changed).update(content="Typo", edited_timestamp=at(10, 31, 9, 0).isoformat(), pinned=True)
    world.raw(ids["open"], ids["open"])["reactions"] = [{"emoji": {"id": None, "name": "👍"}, "count": 2}]
    world.raw(GENERAL, ids["question"])["content"] = "changed, but further back than the overlap"
    world.delete(GENERAL, removed)

    assert update(world, out, overlap="3d").updated["replaced_messages"] == 2
    saved = texts(out)
    assert "Typo" in saved and "Tpyo" not in saved and "Deleted later" in saved and OLD_QUESTION in saved
    markdown = (out / "messages.md").read_text("utf-8")
    assert "(edited) (pinned)\nTypo" in markdown and "I see only ten" in markdown and "[reactions] 👍2" in markdown
    assert len(saved) == len(set(saved)) + 1  # "ok" is there twice from the start: no duplicates
    data = manifest_of(out)
    assert data["updates"][0]["replaced_messages"] == 2 and data["updates"][0]["new_messages"] == 8
    # the next one without an overlap
    assert update(world, out, END_OF_SECOND + timedelta(hours=1)).updated["new_messages"] == 0
    assert texts(out) == saved


@pytest.mark.parametrize("kind", FORMATS)
def test_overlap_never_reaches_before_the_start(tmp_path, world, kind):
    ids = first_part(world)
    out = base_export(world, tmp_path / "export", kind)
    second_part(world, ids)
    outcome = update(world, out, overlap="52w")
    assert outcome.updated["replaced_messages"] == 16  # all of it
    assert "Before the window" not in texts(out) and "Any good book?" not in texts(out)
    world.export(tmp_path / "full", END_OF_SECOND)
    assert_same_export(out, tmp_path / "full", old_format=kind == "1.0.0")


@pytest.mark.parametrize("kind", FORMATS)
def test_a_crash_while_an_overlap_is_published_loses_no_message(tmp_path, world, monkeypatch, kind):
    """messages.md has the new version of a message already and messages.jsonl the old one. An old export cannot be
    matched with its Markdown then: the details of its threads are approximated, with a warning."""
    ids = first_part(world)
    changed = world.post(GENERAL, at(10, 29, 9, 0), "Tpyo")
    out = base_export(world, tmp_path / "export", kind)
    second_part(world, ids)
    world.raw(GENERAL, changed)["content"] = "Typo"
    replace_file = export.replace_file

    def failing(source: Path, target: Path, **options: Any) -> None:
        if Path(target) == out / "messages.jsonl":
            raise PermissionError("in use")
        replace_file(source, target, **options)

    with monkeypatch.context() as patch:
        patch.setattr(export, "replace_file", failing)
        with pytest.raises(DiscoopError):
            update(world, out, overlap="3d")
    assert "Tpyo" in texts(out) and "The deadline moved to Monday" not in texts(out)
    events = Listener()
    assert not update(world, out, events=events, overlap="3d").partial
    assert len(events.warnings) == (0 if kind == "today" else 1)
    world.export(tmp_path / "full", END_OF_SECOND)
    assert (out / "messages.jsonl").read_bytes() == (tmp_path / "full" / "messages.jsonl").read_bytes()


# --- files and parts ----------------------------------------------------------------------------------------


@pytest.mark.parametrize("kind", FORMATS)
def test_the_parts_are_those_of_the_merged_messages(tmp_path, world, kind):
    ids = first_part(world)
    out = base_export(world, tmp_path / "export", kind, max_tokens=200)
    old_parts = [estimate_tokens(p.read_text("utf-8")) for p in (out / "parts").iterdir()]
    second_part(world, ids)
    events = Listener()
    update(world, out, events=events)
    limit = 200 if kind == "today" else max(old_parts)
    assert any(str(limit) in note and "--max-tokens" in note for note in events.notes) == (kind == "1.0.0")

    def parts() -> list[str]:
        return [p.read_bytes().decode() for p in sorted((out / "parts").iterdir())]

    markdown = (out / "messages.md").read_bytes().decode()
    assert parts() == split_markdown(markdown, limit) and len(parts()) > len(old_parts)
    assert manifest_of(out)["query"]["max_tokens"] == limit
    update(world, out, max_tokens=1000)
    markdown = (out / "messages.md").read_bytes().decode()
    assert parts() == split_markdown(markdown, 1000) and manifest_of(out)["query"]["max_tokens"] == 1000


def test_parts_can_be_added_by_an_update(tmp_path, world):
    first_part(world)
    out = base_export(world, tmp_path / "export")
    assert not (out / "parts").exists()
    update(world, out)
    assert not (out / "parts").exists()
    update(world, out, max_tokens=200)
    assert len(list((out / "parts").iterdir())) > 1


@pytest.mark.parametrize("kind", FORMATS)
def test_max_file_size_of_the_export_and_a_new_one(tmp_path, world, kind):
    ids = first_part(world)
    out = base_export(world, tmp_path / "export", kind, max_file_size=0.0001)
    assert not (out / "files").exists()
    second_part(world, ids)
    world.forget()
    assert not update(world, out).partial  # too large was a wish
    assert world.downloads == Counter() and manifest_of(out)["counts"]["skipped"] == 6
    update(world, out, max_file_size=0)
    assert world.downloads == Counter([PDF, CHART, LOG, NOTES, SLIDES, SKETCH])
    assert manifest_of(out)["request"]["max_file_size"] is None
    world.export(tmp_path / "full", END_OF_SECOND, max_file_size=0)
    assert_same_export(out, tmp_path / "full", old_format=kind == "1.0.0")


@pytest.mark.parametrize("kind", FORMATS)
def test_a_file_that_failed_is_tried_again_with_a_fresh_url(tmp_path, world, kind):
    first_part(world)
    raw = world.file("800000000000000099", "late.txt", "text/plain", expires=at(10, 31, 0))
    world.post(NEWS, at(10, 29, 9, 0), "a file", attachments=[raw])
    path = httpx.URL(raw["url"]).path
    world.cdn.missing.add(path)
    out = tmp_path / "export"
    assert world.export(out, END_OF_FIRST).partial
    if kind == "1.0.0":
        as_1_0_0(out)
    world.cdn.missing.clear()
    world.forget()
    outcome = update(world, out)
    assert not outcome.partial and world.refresh_batches == [[raw["url"]]]  # its URL has run out
    assert world.downloads == Counter(["800000000000000099"])
    saved = "files/news/800000000000000099_late.txt"
    assert (out / saved).read_bytes() == file_content("800000000000000099")
    assert f"[late.txt]({saved})" in (out / "messages.md").read_text("utf-8")


# --- refused --------------------------------------------------------------------------------------------------


REFUSED_OPTIONS = {
    "-c": {"channels": (GENERAL,)},
    "-s": {"server": "VUT FIT"},
    "--from": {"from_": "7d"},
    "--to": {"to": "now"},
    "--last": {"last": 5},
    "--since-last": {"since_last": True},
    "--out": {"out_dir": "other"},
    "--zip": {"zip_file": "other.zip"},
    "--print": {"print_messages": True},
}


@pytest.mark.parametrize("flag", REFUSED_OPTIONS)
def test_options_the_export_brings_itself_are_refused(tmp_path, world, flag):
    first_part(world)
    out = base_export(world, tmp_path / "export")
    saved = tree(out)
    world.forget()
    fields = {"channels": ()} | REFUSED_OPTIONS[flag]
    with pytest.raises(DiscoopError) as caught:
        world.run(MessagesRequest(update=str(out), **fields), END_OF_SECOND)
    assert caught.value.code == ExitCode.BAD_ARGS
    assert caught.value.message == f"--update cannot be combined with {flag}." or flag == "--since-last"
    assert flag in caught.value.message and world.api_log == [] and tree(out) == saved


@pytest.mark.parametrize(
    ("fields", "said"),
    [
        ({"threads": False}, "--no-threads"),
        ({"no_files": True}, "--no-files"),
        ({"include_system": True}, "--include-system"),
        ({"overlap": "yesterday"}, '--overlap "yesterday"'),
        ({"overlap": "0d"}, "--overlap"),
        ({"overlap": "99999999999w"}, "--overlap"),
        ({"max_messages": 0}, "--max-messages"),
        ({"max_tokens": 0}, "--max-tokens"),
        ({"max_file_size": -1}, "--max-file-size"),
    ],
)
def test_other_options_that_cannot_be(tmp_path, world, fields, said):
    first_part(world)
    out = base_export(world, tmp_path / "export")
    world.forget()
    with pytest.raises(DiscoopError) as caught:
        update(world, out, **fields)
    assert caught.value.code == ExitCode.BAD_ARGS and said in caught.value.message and world.api_log == []


def test_overlap_needs_an_update(world, tmp_path):
    with pytest.raises(DiscoopError) as caught:
        world.run(MessagesRequest(channels=(GENERAL,), out_dir=str(tmp_path / "x"), overlap="3d"), END_OF_SECOND)
    assert caught.value.code == ExitCode.BAD_ARGS and "--overlap only works with --update" in caught.value.message


def make_zip(folder: Path) -> Path:
    return Path(shutil.make_archive(str(folder), "zip", folder))


def make_unfinished(folder: Path) -> Path:
    return folder.rename(export.staging_path(folder))


def lose_a_message(folder: Path) -> Path:
    lines = (folder / "messages.jsonl").read_bytes().splitlines(keepends=True)
    (folder / "messages.jsonl").write_bytes(b"".join(lines[1:]))
    return folder


@pytest.mark.parametrize(
    ("change", "said"),
    [
        (lambda folder: folder.parent / "nothing", "does not exist"),
        (lambda folder: folder.parent, "is not a discoop export"),
        (make_zip, "folder export only"),
        (make_unfinished, "unfinished"),
        (lambda folder: (make_unfinished(folder), folder)[1], "unfinished"),
        (lose_a_message, "damaged"),
    ],
)
def test_targets_that_cannot_be_updated(tmp_path, world, change: Callable[[Path], Path], said):
    first_part(world)
    target = change(base_export(world, tmp_path / "export"))
    world.forget()
    before = tree(tmp_path)
    with pytest.raises(DiscoopError) as caught:
        update(world, target)
    assert caught.value.code == ExitCode.BAD_ARGS and said in caught.value.message and caught.value.hint
    assert world.api_log == []
    after = tree(tmp_path)
    assert after.keys() == before.keys()


def test_a_foreign_folder_in_the_place_of_the_staging_folder_is_not_touched(tmp_path, world):
    first_part(world)
    out = base_export(world, tmp_path / "export")
    foreign = export.staging_path(out)
    foreign.mkdir()
    (foreign / "mine.txt").write_text("mine")
    world.forget()
    with pytest.raises(DiscoopError) as caught:
        update(world, out)
    assert caught.value.code == ExitCode.BAD_ARGS and world.api_log == [] and (foreign / "mine.txt").exists()


def test_a_relative_folder_is_in_the_export_dir(tmp_path, world):
    first_part(world)
    base_export(world, tmp_path / "all" / "export")
    outcome = world.run(MessagesRequest(channels=(), update="export"), END_OF_SECOND, export_dir=str(tmp_path / "all"))
    assert outcome.exported.path == tmp_path / "all" / "export"


# --- a normal export into an existing one ----------------------------------------------------------------------


def test_the_same_export_again_or_a_wider_one_gives_no_warning(tmp_path, world):
    first_part(world)
    out = base_export(world, tmp_path / "export")
    for fields in ({}, {"from_": "2026-10-01"}, {"from_": "all"}):
        events = Listener()
        request = MessagesRequest(channels=(GENERAL, NEWS, FORUM), out_dir=str(out), **({"from_": FROM} | fields))
        world.run(request, END_OF_SECOND, events=events)
        assert events.warnings == [], fields


def test_a_zip_that_would_lose_something_warns_too(tmp_path, world):
    first_part(world)
    target = tmp_path / "export.zip"
    events = Listener()
    world.run(MessagesRequest(channels=(NEWS,), zip_file=str(target), from_=FROM), END_OF_FIRST, events=events)
    assert events.warnings == []
    world.run(MessagesRequest(channels=(NEWS,), zip_file=str(target), from_="7d"), END_OF_SECOND, events=events)
    assert len(events.warnings) == 1 and "a new file" in events.warnings[0]


def overwritten(world: World, folder: Path, *channels: str, **fields: Any) -> list[str]:
    """The warnings of a normal export into `folder` at END_OF_SECOND."""
    events = Listener()
    request = MessagesRequest(channels=channels or (GENERAL, NEWS, FORUM), out_dir=str(folder), **fields)
    world.run(request, END_OF_SECOND, events=events)
    return events.warnings


def test_an_export_made_with_since_last_is_not_replaced_without_a_warning(tmp_path, world):
    first_part(world)
    out = since_last_export(world, tmp_path / "export", GENERAL, NEWS)
    assert "Read https://www.fit.vut.cz/study/ first." in texts(out)  # 23 October, but its `from` is 29 October
    warnings = overwritten(world, out, GENERAL, from_="2026-10-28")
    assert len(warnings) == 1 and "--update" in warnings[0]


def test_a_lower_limit_warns_before_it_shortens_the_export(tmp_path, world):
    first_part(world)
    out = base_export(world, tmp_path / "export")
    warnings = overwritten(world, out, from_=FROM, max_messages=3)
    assert "but the 3 newest messages of a channel (--max-messages)" in warnings[0]


@pytest.mark.parametrize("lose", [no_access, lambda world: world.messages.update({NEWS: []})])
def test_a_normal_export_tells_what_it_could_not_read_any_more(tmp_path, world, lose):
    """It replaces the old export as asked, but not silently."""
    first_part(world)
    out = base_export(world, tmp_path / "export", "today", END_OF_FIRST, NEWS, GENERAL)
    lose(world)
    warnings = overwritten(world, out, NEWS, GENERAL, from_=FROM)
    assert len(warnings) == 1 and "#news (1 messages)" in warnings[0] and "--update" in warnings[0]


def test_a_normal_export_over_an_update_that_was_interrupted(tmp_path, world, monkeypatch):
    """messages.jsonl is that of the update already, the manifest still says 30 October."""
    ids = first_part(world)
    out = base_export(world, tmp_path / "export")
    second_part(world, ids)
    replace_file = export.replace_file

    def failing(source: Path, target: Path, **options: Any) -> None:
        if Path(target) == out / "manifest.json":
            raise PermissionError("in use")
        replace_file(source, target, **options)

    with monkeypatch.context() as patch:
        patch.setattr(export, "replace_file", failing)
        with pytest.raises(DiscoopError):
            update(world, out)
    assert "Is it possible?" in texts(out) and manifest_of(out)["request"]["to"] == "2026-10-30T18:00:00+01:00"
    assert "newer than 2026-10-31 00:00" in overwritten(world, out, from_=FROM, to="2026-10-30")[0]


# --- the request ------------------------------------------------------------------------------------------------


def test_the_request_as_a_command():
    request = MessagesRequest(
        channels=(), update="my exports/isc", overlap="3d", max_tokens=9, max_file_size=5, delay=2
    )
    assert request.to_command_str() == (
        "discoop messages --update 'my exports/isc' --overlap 3d --safe --delay 2 --max-file-size 5 --max-tokens 9"
    )
    # the limit is only there when it was given, but then also if it is the default of a normal export
    assert "--max-messages" not in MessagesRequest(channels=(), update="x").to_argv()
    assert MessagesRequest(channels=(), update="x", max_messages=5000).to_argv()[-3:-1] == ["--max-messages", "5000"]
