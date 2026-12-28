"""`messages --update DIR` on the command line: options, exit codes, what goes to stdout and to stderr."""

import json
import re
from collections import Counter
from pathlib import Path

import httpx
import pytest

from discoop import cli, export, paths, profiles
from discoop.api import DiscordAPI
from discoop.config import Config
from discoop.service import MessagesRequest, run_messages
from discoop.tokenstore import TokenStore
from export_helpers import tree
from fake_messages import CET, FIT
from fake_world import (
    END_OF_FIRST,
    END_OF_SECOND,
    FORUM,
    GENERAL,
    LOG,
    NEWS,
    SKETCH,
    SLIDES,
    World,
    as_1_0_0,
    first_part,
    second_part,
)


@pytest.fixture
def world(world, monkeypatch) -> World:
    """Logged in; the CLI talks to the fake server and it is END_OF_SECOND."""
    TokenStore.default().save("tok")
    monkeypatch.setattr(cli, "utc_now", lambda: END_OF_SECOND)
    monkeypatch.setattr(cli, "LOCAL_ZONE", CET)
    monkeypatch.setattr(cli, "DiscordAPI", lambda token, **options: api_of(world, **options))
    monkeypatch.setattr(cli, "cdn_client", lambda: httpx.Client(transport=world.transport))
    return world


def api_of(world: World, **options) -> DiscordAPI:
    return DiscordAPI("tok", transport=world.transport, sleep=lambda seconds: None, **(options | {"max_retries": 0}))


def run(capsys, *args: str | Path, mode: str = "--agent") -> tuple[int, str, str]:
    with pytest.raises(SystemExit) as e:
        cli.main([mode, *map(str, args)])
    captured = capsys.readouterr()
    return e.value.code, captured.out, captured.err


@pytest.fixture
def out(tmp_path, world) -> Path:
    """An export of the first part, after which the second one happened."""
    ids = first_part(world)
    world.export(tmp_path / "export", END_OF_FIRST)
    second_part(world, ids)
    world.forget()
    return tmp_path / "export"


def fields(text: str) -> dict[str, str]:
    return dict(line.split(": ", 1) for line in text.splitlines() if ": " in line)


# --- the report ----------------------------------------------------------------------------------------


def test_an_update_reports_the_new_messages_and_the_totals(capsys, world, out, tmp_path):
    code, stdout, stderr = run(capsys, "messages", "--update", out)
    assert code == 0, stderr
    summary = fields(stdout)
    assert summary["export"] == str(out)
    assert (summary["new_messages"], summary["replaced_messages"]) == ("8", "0")
    assert (summary["messages"], summary["channels"]) == ("24", "3")
    assert (summary["downloaded"], summary["already_present"], summary["failed"]) == ("2", "4", "0")
    assert summary["updated_from"] == "2026-10-30T18:00:00+01:00"
    assert summary["updated_to"] == "2026-11-03T12:00:00+01:00"
    assert "24 hours" not in stderr and "error" not in stderr.lower()
    assert world.downloads == Counter([SLIDES, SKETCH])
    # the same as a new export of everything
    world.export(tmp_path / "full", END_OF_SECOND)
    for name in ("messages.md", "messages.jsonl", "channels/project-help.md", "channels/questions.md"):
        assert (out / name).read_bytes() == (tmp_path / "full" / name).read_bytes(), name

    code, stdout, stderr = run(capsys, "messages", "--update", out)
    assert code == 0 and fields(stdout)["new_messages"] == "0" and fields(stdout)["messages"] == "24"
    assert stderr == ""  # notes are for people; `new_messages: 0` says it


def test_human_output(capsys, world, out):
    code, stdout, stderr = run(capsys, "messages", "--update", out, mode="--human")
    assert code == 0 and re.search(r"new messages +8 ", stdout) and "No new messages" not in stderr
    code, stdout, stderr = run(capsys, "messages", "--update", out, mode="--human")
    assert code == 0 and re.search(r"new messages +0 ", stdout) and "No new messages" in stderr


def test_overlap_reports_what_was_replaced(capsys, world, out):
    code, stdout, stderr = run(capsys, "messages", "--update", out, "--overlap", "52w")
    assert code == 0, stderr
    assert (fields(stdout)["new_messages"], fields(stdout)["replaced_messages"]) == ("8", "16")


def test_progress_json(capsys, world, out):
    code, stdout, stderr = run(capsys, "messages", "--update", out, "--progress-json")
    assert code == 0 and fields(stdout)["new_messages"] == "8"
    events = [json.loads(line) for line in stderr.splitlines()]  # nothing else is on stderr
    names = Counter(event["event"] for event in events)
    assert names["channel_start"] == names["channel_done"] == 3
    assert [e["channel_id"] for e in events if e["event"] == "channel_start"] == [GENERAL, NEWS, FORUM]
    for secret in ("project-help", "VUT FIT", "Student", "deadline"):
        assert secret not in stderr


def test_a_normal_export_reports_nothing_about_updates(capsys, world, out, tmp_path):
    code, stdout, _ = run(capsys, "messages", "-c", NEWS, "--from", "30d", "--out", tmp_path / "other")
    assert code == 0 and "new_messages" not in stdout and "updated_" not in stdout


# --- exit codes ------------------------------------------------------------------------------------------


def test_a_channel_that_is_gone_gives_9(capsys, world, out):
    world.status[NEWS] = 403
    code, stdout, stderr = run(capsys, "messages", "--update", out)
    assert code == 9 and fields(stdout)["messages"] == "24" and "#news was not updated" in stderr
    code, _, stderr = run(capsys, "messages", "--update", out, mode="--human")
    assert code == 9 and "1 channel not updated" in " ".join(stderr.split())


def test_a_failed_file_gives_9(capsys, world, out):
    world.cdn.missing.add(httpx.URL(world.file(SLIDES, "slides.pdf", "application/pdf")["url"]).path)
    code, stdout, stderr = run(capsys, "messages", "--update", out)
    assert code == 9 and fields(stdout)["failed"] == "1" and "slides.pdf" in stderr


def test_what_the_continued_run_could_not_read_gives_9(capsys, world, out):
    """The first run may not read the first channel, reads the second one and breaks in the third one."""
    world.status[GENERAL] = 403
    world.search_status[FORUM] = 500
    saved = tree(out)
    code, _, _ = run(capsys, "messages", "--update", out)
    assert code not in (0, 9) and tree(out) == saved
    world.status.clear()
    world.search_status.clear()
    code, _, stderr = run(capsys, "messages", "--update", out, mode="--human")
    assert code == 9 and "1 channel not read whole" in " ".join(stderr.split())
    code, stdout, _ = run(capsys, "messages", "--update", out)
    assert code == 0 and fields(stdout)["messages"] == "24"


def test_no_channel_can_be_read(capsys, world, out):
    saved = tree(out)
    world.guild_status = 403
    code, stdout, stderr = run(capsys, "messages", "--update", out)
    assert code == 5 and stdout == "" and "left unchanged" in stderr and tree(out) == saved


def test_the_limit_of_an_update(capsys, world, out):
    saved = tree(out)
    code, stdout, stderr = run(capsys, "messages", "--update", out, "--max-messages", "1")
    assert code == 1 and stdout == "" and "Stopped at --max-messages 1" in stderr and "--max-messages 2" in stderr
    assert tree(out) == saved
    code, stdout, _ = run(capsys, "messages", "--update", out)
    assert code == 0 and fields(stdout)["new_messages"] == "8" and fields(stdout)["truncated"] == "no"


def test_a_typed_limit_counts_even_if_it_is_the_default(capsys, world, tmp_path, monkeypatch):
    """`--max-messages 5000` is a wish; without the option the limit of the export is used."""
    limits: list[int | None] = []

    def recording(request: MessagesRequest, **options):
        limits.append(request.max_messages)
        return run_messages(request, **options)

    monkeypatch.setattr(cli, "run_messages", recording)
    first_part(world)
    world.export(tmp_path / "export", END_OF_FIRST, NEWS, max_messages=9000)
    for typed in ([], ["--max-messages", "5000"], ["--max-messages", "7"]):
        assert run(capsys, "messages", "--update", tmp_path / "export", *typed)[0] == 0
    assert limits == [None, 5000, 7]


# --- options ------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "typed",
    [
        ["-c", "news"],
        ["-s", FIT],
        ["--from", "7d"],
        ["--to", "now"],
        ["--last", "5"],
        ["--since-last"],
        ["--out", "other"],
        ["--zip", "other.zip"],
        ["--print"],
        ["--profile", "missing"],
        ["--save-profile", "mine"],
        ["--no-threads"],
        ["--no-files"],
        ["--include-system"],
        ["--overlap", "soon"],
    ],
    ids=lambda typed: typed[0],
)
def test_options_an_update_refuses(capsys, world, out, typed):
    saved = tree(out)
    code, stdout, stderr = run(capsys, "messages", "--update", out, *typed)
    assert code == 8 and stdout == "" and typed[0] in stderr
    assert world.api_log == [] and tree(out) == saved and profiles.names() == []


def test_all_refused_options_are_named_at_once(capsys, world, out):
    code, _, stderr = run(capsys, "messages", "--update", out, "-c", "news", "--from", "7d", "--save-profile", "x")
    assert code == 8 and all(flag in stderr for flag in ("-c", "--from", "--save-profile"))


def test_overlap_alone_is_refused(capsys, world):
    code, _, stderr = run(capsys, "messages", "-c", GENERAL, "--overlap", "3d")
    assert code == 8 and "--overlap only works with --update" in stderr and world.api_log == []


def test_a_channel_is_still_needed_without_an_update(capsys, world):
    code, _, stderr = run(capsys, "messages")
    assert code != 0 and "--channel" in stderr and world.api_log == []


def test_targets_that_are_no_export(capsys, world, tmp_path):
    code, _, stderr = run(capsys, "messages", "--update", tmp_path / "nothing")
    assert code == 8 and "does not exist" in stderr
    first_part(world)
    world.run(MessagesRequest(channels=(NEWS,), zip_file=str(tmp_path / "x.zip"), from_="30d"), END_OF_FIRST)
    world.forget()
    code, _, stderr = run(capsys, "messages", "--update", tmp_path / "x.zip")
    assert code == 8 and "folder export only" in stderr
    assert world.api_log == [] and not export.staging_path(tmp_path / "nothing").exists()


def test_threads_cannot_be_added_to_an_export_without_them(capsys, world, tmp_path):
    """They would be missing before the update. As a note (hidden with --agent) nobody would know."""
    first_part(world)
    out = tmp_path / "export"
    world.export(out, END_OF_FIRST, GENERAL, threads=False)
    before = tree(out)
    code, _, stderr = run(capsys, "messages", "--update", out, "--threads")
    assert code == 8 and "was made without --threads" in stderr and tree(out) == before
    assert run(capsys, "messages", "--update", out)[0] == 0


def test_options_an_update_takes(capsys, world, out):
    code, stdout, stderr = run(
        capsys, "messages", "--update", out, "--fast", "--delay", "0", "--max-file-size", "0", "--max-tokens", "200"
    )
    assert code == 0, stderr
    assert fields(stdout)["new_messages"] == "8" and len(list((out / "parts").iterdir())) > 1


def test_a_relative_folder_is_in_the_export_dir(capsys, world, out):
    Config.default().set("export-dir", str(out.parent))
    code, stdout, stderr = run(capsys, "messages", "--update", out.name)
    assert code == 0, stderr
    assert fields(stdout)["new_messages"] == "8"


@pytest.mark.parametrize(
    "request_",
    [
        MessagesRequest(channels=(), update="export", delay=1),  # the CLI fills in the delay of the configuration
        MessagesRequest(
            channels=(), update="export", overlap="3d", max_messages=5000, delay=2, max_file_size=7, max_tokens=300
        ),
        MessagesRequest(channels=(), update="export", mode="fast", delay=0.5),
    ],
)
def test_the_command_of_a_request_gives_the_request(capsys, world, out, monkeypatch, request_):
    requests: list[MessagesRequest] = []

    def recording(request: MessagesRequest, **options):
        requests.append(request)
        return run_messages(request, **options)

    monkeypatch.setattr(cli, "run_messages", recording)
    Config.default().set("export-dir", str(out.parent))
    argv = request_.to_argv()
    assert argv[0] == "messages"
    code, _, stderr = run(capsys, *argv)
    assert code == 0, stderr
    assert requests[0].to_argv() == argv


# --- help ----------------------------------------------------------------------------------------------------


def test_help(capsys):
    code, stdout, _ = run(capsys, "messages", "--help")
    text = " ".join(stdout.split())
    assert code == 0
    for part in ("--update DIR", "--overlap SPAN", "Continuing an export with", "discoop messages --update exports"):
        assert part in text
    assert "5000" in text  # the default of --max-messages is still shown
    code, stdout, _ = run(capsys, "--help")
    assert "discoop messages --update exports/isc" in stdout


# --- the options that used to lose data --------------------------------------------------------------------------


@pytest.mark.parametrize("option", ["--out", "--zip"])
def test_since_last_into_an_export_is_refused(capsys, world, tmp_path, option):
    first_part(world)
    target = tmp_path / ("x.zip" if option == "--zip" else "x")
    assert run(capsys, "messages", "-c", NEWS, "--from", "30d", option, target)[0] == 0
    saved = target.read_bytes() if option == "--zip" else tree(target)
    world.forget()
    code, stdout, stderr = run(capsys, "messages", "-c", NEWS, "--since-last", option, target)
    assert code == 8 and stdout == "" and world.api_log == []
    assert (f'discoop messages --update "{target}"' if option == "--out" else "new --zip file") in stderr
    assert (target.read_bytes() if option == "--zip" else tree(target)) == saved
    assert not (paths.data_dir() / "sync-state.json").exists()


def test_a_normal_export_that_leaves_something_out_warns(capsys, world, out):
    code, _, stderr = run(capsys, "messages", "-c", GENERAL, "--from", "2026-10-30T18:00", "--out", out)
    assert code == 0 and "2026-10-20 00:00 .. 2026-10-30 18:00" in stderr and f'--update "{out}"' in stderr


def test_an_export_of_1_0_0(capsys, world, out):
    as_1_0_0(out)
    code, stdout, stderr = run(capsys, "messages", "--update", out)
    assert code == 0 and fields(stdout)["new_messages"] == "8" and "warning" not in stderr.lower()
    assert world.downloads[LOG] == 0
