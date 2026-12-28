"""Service layer: core orchestration logic for CLI and TUI."""

from __future__ import annotations

import contextlib
import shlex
import shutil
import zipfile
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta, tzinfo
from pathlib import Path
from typing import Any

import httpx

from discoop import existing_export, export, syncstate, tokens
from discoop.api import DiscordAPI
from discoop.attachments import FAILED, Progress as DownloadProgress, cdn_client
from discoop.config import Config
from discoop.directory import Directory
from discoop.errors import DiscoopError, ExitCode
from discoop.models import CATEGORY, FORUM_TYPES, MESSAGE_TYPES, Channel, ChannelMessages, Message, Server, Thread
from discoop.normalize import Normalizer, known_users
from discoop.render import Query
from discoop.resolve import is_pattern
from discoop.scrape import fetch_messages
from discoop.snowflake import DEFAULT_SPAN, Window, from_time, parse_span, parse_window, to_local, to_time, utc_now
from discoop.threads import FetchedThreads, is_thread_container

DEFAULT_MAX_MESSAGES = 5000
DEFAULT_MAX_FILE_SIZE_MB = 50.0
MB = 1024 * 1024
FORMATS = ("text", "md", "json", "jsonl")


class Cancelled(Exception):
    """Raised when the user cancels a running operation in TUI."""


@dataclass(frozen=True)
class MessagesRequest:
    channels: tuple[str, ...]
    server: str | None = None
    from_: str | None = None
    to: str | None = None
    last: int | None = None
    max_messages: int | None = None  # None: not given, DEFAULT_MAX_MESSAGES (an update: see `_update_request`)
    include_system: bool = False
    mode: str = "safe"
    delay: float | None = None
    out_dir: str | None = None
    zip_file: str | None = None
    print_messages: bool = False
    no_files: bool = False
    max_file_size: float | None = None
    output_format: str = "text"
    threads: bool = True
    since_last: bool = False
    max_tokens: int | None = None
    update: str | None = None  # the folder of an export to continue in place; it brings the channels and most options
    overlap: str | None = None  # with `update`: how much of the export to read again, e.g. 3d
    threads_given: bool = False  # with `update`: `threads` was asked for, it is not only the default

    def to_argv(self) -> list[str]:
        """Return equivalent CLI arguments starting with 'messages'."""
        argv = ["messages"]
        if self.update is not None:
            argv.extend(["--update", self.update])
        if self.overlap is not None:
            argv.extend(["--overlap", self.overlap])
        if self.server:
            argv.extend(["-s", self.server])
        for ch in self.channels:
            argv.extend(["-c", ch])
        if self.from_ is not None:
            argv.extend(["--from", self.from_])
        if self.to is not None:
            argv.extend(["--to", self.to])
        if self.last is not None:
            argv.extend(["--last", str(self.last)])
        if self.max_messages is not None and (self.max_messages != DEFAULT_MAX_MESSAGES or self.update is not None):
            argv.extend(["--max-messages", str(self.max_messages)])
        if self.include_system:
            argv.append("--include-system")
        if self.mode == "safe":
            argv.append("--safe")
        elif self.mode == "fast":
            argv.append("--fast")
        if self.delay is not None:
            argv.extend(["--delay", f"{self.delay:g}"])
        if self.out_dir is not None:
            argv.extend(["--out", self.out_dir])
        if self.zip_file is not None:
            argv.extend(["--zip", self.zip_file])
        if self.print_messages:
            argv.append("--print")
        if self.no_files:
            argv.append("--no-files")
        if self.max_file_size is not None:
            argv.extend(["--max-file-size", f"{self.max_file_size:g}"])
        if self.output_format != "text":
            argv.extend(["--format", self.output_format])
        if not self.threads:
            argv.append("--no-threads")
        if self.since_last:
            argv.append("--since-last")
        if self.max_tokens is not None:
            argv.extend(["--max-tokens", str(self.max_tokens)])
        return argv

    def to_command_str(self) -> str:
        """Return human-readable `discoop messages ...` command string with proper quoting."""
        return shlex.join(["discoop", *self.to_argv()])


class Events:
    def __init__(self, downloads: DownloadProgress | None = None) -> None:
        self.downloads: DownloadProgress = downloads or DownloadProgress()

    def channel_start(self, index: int, total: int, server: Server, channel: Channel) -> None:
        pass

    def thread(self, index: int, total: int, channel: Channel, thread: Thread) -> None:
        pass

    def page(self, kept: int, oldest_id: int) -> None:
        pass

    def pause(self, seconds: float, reason: str) -> None:
        pass

    def channel_done(self, result: ChannelMessages) -> None:
        pass

    def skipped(self, error: DiscoopError) -> None:
        pass

    def warning(self, text: str) -> None:
        pass

    def note(self, text: str) -> None:
        pass

    def resumed(self, done: int, total: int) -> None:
        """An unfinished export of the same request is continued: `done` of `total` channels are saved already."""

    def interrupted(self, saved: int, total: int, path: Path) -> None:
        """The run ended early (cancelled, Ctrl+C, an error). `saved` of `total` channels wait in `path` (the
        staging folder `<target>.partial`); the same request, run again, continues there. Called just before the
        exception goes on, and only if something worth continuing from was saved."""


@dataclass
class MessagesOutcome:
    """What `run_messages` did. `results` are the channels fetched by THIS run; for an export that continued an
    earlier run, `exported.manifest` has the totals of the whole export (see the `*_count` properties)."""

    results: list[ChannelMessages]
    skipped: list[DiscoopError]
    exported: export.Exported | None
    query: Query
    resumed: int = 0  # channels taken over from an unfinished export of the same request (not fetched again)
    total: int = 0  # channels the request asked for
    skipped_channels: list[Channel] = field(default_factory=list)  # the channels of `skipped`, in the same order
    thread_problems: int = 0
    unchanged: int = 0
    tokens_estimate: int | None = None
    kept: list[DiscoopError] = field(default_factory=list)  # an update: why channels of the export were not updated

    @property
    def partial(self) -> bool:
        """True if something asked for is missing: a channel was skipped (no access, not found) or could not be
        updated, or a file failed. Files left out on purpose (`--max-file-size`, `--no-files`) do not count. The CLI
        exits with `ExitCode.PARTIAL`."""
        return bool(
            self.skipped
            or self.kept
            or self.thread_problems
            or (self.exported is not None and self.exported.partial)
        )

    @property
    def updated(self) -> Mapping[str, Any] | None:
        """What an update did, the last entry of `updates` in the manifest: `from`, `to`, `new_messages`,
        `replaced_messages`. None for any other run."""
        updates = self.exported.manifest.get("updates") if self.exported is not None else None
        return updates[-1] if updates else None

    @property
    def channel_count(self) -> int:
        counts = self._counts()
        return int(counts["channels"]) if counts else len(self.results)

    @property
    def message_count(self) -> int:
        counts = self._counts()
        if counts:
            return int(counts["messages"]) + int(counts.get("thread_messages", 0))
        return sum(result.total_messages for result in self.results)

    @property
    def truncated_count(self) -> int:
        """Channels cut short by --max-messages."""
        if self.exported is not None and "channels" in self.exported.manifest:
            return sum(1 for item in self.exported.manifest["channels"] if item.get("truncated"))
        return sum(1 for result in self.results if result.truncated)

    def _counts(self) -> dict[str, int]:
        if self.exported is None:
            return {}
        counts = self.exported.manifest.get("counts")
        return dict(counts) if counts and "channels" in counts and "messages" in counts else {}


def list_servers(directory: Directory, refresh: bool = False) -> list[Server]:
    return directory.servers(refresh=refresh)


def list_channels(directory: Directory, server: Server, refresh: bool = False) -> list[Channel]:
    return directory.channels(server, refresh=refresh)


def list_threads(
    directory: Directory,
    channel: Channel,
    window: Window,
    refresh: bool = False,
) -> FetchedThreads:
    if not is_thread_container(channel.type):
        raise DiscoopError(
            ExitCode.BAD_ARGS,
            f"#{channel.name} is a {channel.type_name} channel: it cannot have threads.",
            "Only text, announcement, forum and media channels can have threads.",
        )
    return directory.threads(channel, window, refresh=refresh)


def load_all(
    directory: Directory,
    on_server: Callable[[int, int, Server], None] | None = None,
) -> list[tuple[Server, list[Channel]]]:
    servers = directory.servers(refresh=True)
    result: list[tuple[Server, list[Channel]]] = []
    total = len(servers)
    for i, srv in enumerate(servers):
        if i > 0:
            directory.api().between_channels()
        if on_server is not None:
            on_server(i + 1, total, srv)
        try:
            channels = directory.channels(srv, refresh=True)
        except DiscoopError as e:
            if e.code == ExitCode.NO_ACCESS:
                channels = []
            else:
                raise
        result.append((srv, channels))
    return result


def _unreadable(channel: Channel) -> DiscoopError:
    if channel.type == CATEGORY:
        return DiscoopError(
            ExitCode.BAD_ARGS,
            f"#{channel.name} is a category, not a channel.",
            'List its channels with `discoop channels`, or use a pattern such as -c "isc-*".',
        )
    return DiscoopError(
        ExitCode.BAD_ARGS,
        f"#{channel.name} is a {channel.type_name} channel: discoop cannot read its messages.",
        "Check the channel type or list channels with `discoop channels`.",
    )


def resolve_targets(
    directory: Directory,
    server: str | None,
    queries: Sequence[str],
    default_server: str | None = None,
    refresh: bool = False,
) -> list[tuple[Server, Channel]]:
    targets: dict[str, tuple[Server, Channel]] = {}
    refreshed_servers: set[str] = set()
    for raw in queries:
        query = raw.strip()
        if query.isdigit() and server is None:
            found = directory.channel_by_id(query)
            where = directory.server(found.server_id)
            if refresh and where.id not in refreshed_servers:
                directory.channels(where, refresh=True)
                refreshed_servers.add(where.id)
                found = directory.channel_by_id(query)
            matches = [found]
        else:
            server_name = server or default_server or Config.default().get("default-server")
            if not server_name:
                raise DiscoopError(
                    ExitCode.BAD_ARGS,
                    "No server given.",
                    'Use --server NAME, or set a default: discoop config set default-server "NAME".',
                )
            where = directory.server(server_name)
            if refresh and where.id not in refreshed_servers:
                directory.channels(where, refresh=True)
                refreshed_servers.add(where.id)
            matches = directory.find_channels(where, query)
        readable = [c for c in matches if c.type in MESSAGE_TYPES or c.type in FORUM_TYPES]
        if not is_pattern(query) and not readable:
            raise _unreadable(matches[0])
        if not readable:
            shown = ", ".join("#" + c.name for c in matches[:5])
            raise DiscoopError(
                ExitCode.NOT_FOUND,
                f'"{query}" matches no channel with messages, only: {shown}.',
                "Check the name or list channels with `discoop channels`.",
            )
        for found_channel in readable:
            targets.setdefault(found_channel.id, (where, found_channel))
    return list(targets.values())


def _update_targets(
    directory: Directory, base: _Existing
) -> tuple[list[tuple[Server, Channel]], dict[str, DiscoopError]]:
    """The channels of an export as Discord has them now, found by ID (one may have been renamed), in the order of the
    export, and by channel ID why some of them cannot be read: deleted, or no access to them or to the server."""
    listed: dict[str, tuple[Server, Channel]] = {}
    closed: dict[str, DiscoopError] = {}  # servers whose channels cannot be listed
    for server_id in base.servers:
        try:
            server = directory.server(server_id)
            listed |= {channel.id: (server, channel) for channel in directory.channels(server, refresh=True)}
        except DiscoopError as e:
            if e.code not in _UNREADABLE:
                raise
            closed[server_id] = e
    targets: list[tuple[Server, Channel]] = []
    gone: dict[str, DiscoopError] = {}
    for channel_id in base.targets:
        found = listed.get(channel_id)
        saved = base.channels.get(channel_id)
        error = closed.get(saved.result.server.id) if saved is not None else None
        if found is None and error is None:
            try:  # not in the list: a thread that was exported by its ID, or a channel that is gone
                channel = directory.channel_by_id(channel_id)
                found = directory.server(channel.server_id), channel
            except DiscoopError as e:
                if e.code not in _UNREADABLE:
                    raise
                error = e
        if found is None:
            assert error is not None
            gone[channel_id] = error
            unknown = Server("", ""), Channel(channel_id, "", "", 0)
            found = unknown if saved is None else (saved.result.server, saved.result.channel)
        targets.append(found)
    return targets, gone


def _no_newer_message(target: Channel, channel_sync: syncstate.ChannelSync | None) -> bool:
    """True if Discord's `last_message_id` of the channel is not newer than the saved one (so nothing was posted in the
    channel itself since the last sync). False if there is no state or the channel has no `last_message_id`."""
    if channel_sync is None or not target.last_message_id:
        return False
    return int(target.last_message_id) <= int(channel_sync.last_message_id)


def _is_channel_unchanged(
    target: Channel,
    channel_sync: syncstate.ChannelSync | None,
    threads_enabled: bool,
) -> bool:
    """True if `--since-last` leaves the channel out altogether (no request): nothing new in it, and it has no
    threads to look at (a channel that cannot have threads, or `--no-threads`). A forum is never left out."""
    if target.type in FORUM_TYPES:
        return False
    if is_thread_container(target.type) and threads_enabled:
        return False
    return _no_newer_message(target, channel_sync)


def _is_own_unchanged(
    target: Channel,
    channel_sync: syncstate.ChannelSync | None,
    threads_enabled: bool,
) -> bool:
    """True if `--since-last` skips the messages of the channel itself but still lists its threads: a text or
    announcement channel with threads on and nothing newer in it. A forum has no messages of its own and its
    `last_message_id` points at its newest post, so it never qualifies. [ASSUMPTION] `last_message_id` of a text channel
    is reliable (docs/decisions/0020-since-last.md)."""
    if target.type in FORUM_TYPES or not threads_enabled or not is_thread_container(target.type):
        return False
    return _no_newer_message(target, channel_sync)


def _existing_ancestor(path: Path) -> Path:
    check_dir = path.resolve()
    while not check_dir.exists():
        parent = check_dir.parent
        if parent == check_dir:
            break
        check_dir = parent
    return check_dir


def _check_disk_space(writer: export.ExportWriter, result: ChannelMessages, target_path: Path) -> None:
    """Refuse to download the files of `result` if less than 50 MB would be left on the disk afterwards."""
    needed_bytes = writer.bytes_to_download(result)
    if needed_bytes == 0:
        return

    usage = shutil.disk_usage(_existing_ancestor(target_path))
    free_bytes = usage.free
    margin = 50 * 1024 * 1024
    if free_bytes - needed_bytes < margin:
        need_mb = max(1, round(needed_bytes / (1024 * 1024)))
        free_mb = round(free_bytes / (1024 * 1024))
        raise DiscoopError(
            ExitCode.ERROR,
            f"Not enough free space: need about {need_mb} MB, {free_mb} MB free.",
            "Free up disk space, use --no-files, or lower --max-file-size.",
        )


def validate_export_target(
    out_dir: str | None,
    zip_file: str | None,
    print_messages: bool,
    no_files: bool,
    max_file_size: float | None,
    export_dir: str | None = None,
) -> tuple[Path, bool] | None:
    if out_dir is not None and zip_file is not None:
        raise DiscoopError(ExitCode.BAD_ARGS, "--out and --zip cannot be used together.", "Choose one of them.")
    raw = out_dir if out_dir is not None else zip_file
    if raw is None:
        given = (("--print", print_messages), ("--no-files", no_files), ("--max-file-size", max_file_size is not None))
        flags = [flag for flag, used in given if used]
        if flags:
            raise DiscoopError(
                ExitCode.BAD_ARGS,
                f"{', '.join(flags)} only work{'s' if len(flags) == 1 else ''} with --out or --zip.",
                "Without them the messages are printed and no files are downloaded.",
            )
        return None
    if max_file_size is not None and max_file_size < 0:
        raise DiscoopError(ExitCode.BAD_ARGS, "--max-file-size cannot be negative.", "Use 0 for no limit.")
    path = _export_path(raw, export_dir)
    as_zip = zip_file is not None
    export.check_target(path, as_zip)
    return path, as_zip


def _export_path(raw: str, export_dir: str | None) -> Path:
    """The path of an export as the user gave it: a relative one goes to the `export-dir` setting when it is set."""
    path = Path(raw).expanduser()
    base = export_dir if export_dir is not None else Config.default().get("export-dir")
    if not path.is_absolute() and base:
        path = Path(base) / path
    return path.resolve()


_Existing = existing_export.ExistingExport


def _query_for(
    request: MessagesRequest, now: datetime, tz: tzinfo | None, base: _Existing | None = None
) -> tuple[Window, int, Query]:
    """The window, the number of messages to fetch per channel and the query of a request, with `now` as "now".

    For an update (`base`) they are those of the whole merged export: from its start until now. Its `max_messages`
    stays the one it was made with, as it explains what was cut short then; the limit is that of this run.
    """
    limit = DEFAULT_MAX_MESSAGES if request.max_messages is None else request.max_messages
    if base is not None:
        window = Window(base.start, max(now, base.end))  # `max`: a clock set back must not shorten the export
        return window, limit, Query(window, None, base.max_messages, base.include_system, mode=request.mode)
    window = parse_window(request.from_, request.to, now=now, tz=tz, whole_history=request.last is not None)
    query = Query(window, request.last, limit, request.include_system, mode=request.mode)
    return window, limit if request.last is None else min(request.last, limit), query


def _export_options(request: MessagesRequest, base: _Existing | None = None) -> export.Options:
    if base is not None and request.max_file_size is None:
        return export.Options(files=base.files, max_file_size=base.max_file_size, threads=base.threads)
    limit_mb = DEFAULT_MAX_FILE_SIZE_MB if request.max_file_size is None else request.max_file_size
    return export.Options(
        files=not request.no_files,
        max_file_size=int(limit_mb * MB) if limit_mb > 0 else None,
        threads=request.threads,
        since_last=request.since_last,
    )


def _find_resume(
    path: Path,
    channels: Sequence[Channel],
    request: MessagesRequest,
    options: export.Options,
    now: datetime,
    tz: tzinfo | None,
    base: _Existing | None = None,
    update: export.Update | None = None,
) -> tuple[export.Resume, datetime, tuple[Window, int, Query]] | None:
    """The unfinished export in `path` that this request continues, with the "now" its window was made with.

    A relative window (`--from 1d`) ends at "now", so it only matches the unfinished export if it is resolved with the
    "now" of the run that began it (`Resume.created`). If that does not match either, the export is of another request.
    """
    unfinished = export.find_unfinished(path)
    if unfinished is None:
        return None
    for at in dict.fromkeys((unfinished.created, now)):
        try:
            planned = _query_for(request, at, tz, base)
        except DiscoopError:
            continue
        resume = export.find_unfinished(path, export.request_fingerprint(channels, planned[2], options, tz, update))
        if resume is not None:
            return resume, at, planned
    return None


_SAME_RUN = timedelta(minutes=1)  # an update continued later than this tells that it does not reach until now
_UNREADABLE = (ExitCode.NO_ACCESS, ExitCode.NOT_FOUND)  # a channel or thread the account cannot read, or that is gone


def _check_request(request: MessagesRequest) -> None:
    """Refuse a request that cannot be run, before anything is asked of Discord."""
    output_format = request.output_format.strip().lower()
    if output_format not in FORMATS:
        raise DiscoopError(ExitCode.BAD_ARGS, f'Unknown format "{request.output_format}".', f"Use one of: {', '.join(FORMATS)}.")
    if request.delay is not None and request.delay < 0:
        raise DiscoopError(ExitCode.BAD_ARGS, "--delay cannot be negative.", "Use seconds, e.g. 1 or 0.5.")
    if request.last is not None and request.last < 1:
        raise DiscoopError(ExitCode.BAD_ARGS, "--last must be at least 1.")
    if request.max_messages is not None and request.max_messages < 1:
        raise DiscoopError(ExitCode.BAD_ARGS, "--max-messages must be at least 1.")
    check_update_options(request)
    if request.since_last and (request.from_ is not None or request.to is not None or request.last is not None):
        raise DiscoopError(
            ExitCode.BAD_ARGS,
            "--since-last cannot be combined with --from, --to or --last.",
            "Drop --since-last to use a time window, or remove the time options.",
        )
    if request.max_tokens is not None:
        if request.max_tokens < 1:
            raise DiscoopError(ExitCode.BAD_ARGS, "--max-tokens must be at least 1.")
        if request.out_dir is None and request.zip_file is None and request.update is None:
            raise DiscoopError(
                ExitCode.BAD_ARGS,
                "--max-tokens only works with --out or --zip.",
                "Export with --out DIR or --zip FILE, which gets the parts/ too.",
            )


def check_update_options(request: MessagesRequest, also: Sequence[str] = ()) -> None:
    """Refuse options an update (`--update`) takes from the export itself, and `--overlap` without one.

    `also` names further ones that were given and are not in the request (`--profile` in the CLI).
    """
    if request.update is None:
        if request.overlap is not None:
            raise DiscoopError(
                ExitCode.BAD_ARGS,
                "--overlap only works with --update.",
                "discoop messages --update DIR --overlap 3d reads the last 3 days of the export again.",
            )
        return
    given = (
        ("-c", bool(request.channels)),
        ("-s", request.server is not None),
        ("--from", request.from_ is not None),
        ("--to", request.to is not None),
        ("--last", request.last is not None),
        ("--since-last", request.since_last),
        ("--out", request.out_dir is not None),
        ("--zip", request.zip_file is not None),
        ("--print", request.print_messages),
    )
    flags = [flag for flag, used in given if used] + list(also)
    if flags:
        raise DiscoopError(
            ExitCode.BAD_ARGS,
            f"--update cannot be combined with {', '.join(flags)}.",
            "The channels, the start and the options come from the export itself: discoop messages --update DIR.",
        )
    if request.max_file_size is not None and request.max_file_size < 0:
        raise DiscoopError(ExitCode.BAD_ARGS, "--max-file-size cannot be negative.", "Use 0 for no limit.")
    if request.overlap is not None:
        parse_span(request.overlap, "--overlap")


def _update_request(request: MessagesRequest, base: _Existing) -> MessagesRequest:
    """The request of an update with what the export was made with filled in.

    The limit of messages protects against a run that never ends, it is no wish to have only that many: without
    `--max-messages` it is the one of the export, but at least the default.
    """
    differs = (
        ("--no-threads", not request.threads and base.threads),
        ("--threads", request.threads_given and request.threads and not base.threads),
        ("--no-files", request.no_files and base.files),
        ("--include-system", request.include_system and not base.include_system),
    )
    flags = [flag for flag, different in differs if different]
    if flags:
        raise DiscoopError(
            ExitCode.BAD_ARGS,
            f"{base.path} was made without {', '.join(flags)}, and an update cannot change that.",
            f"Leave {', '.join(flags)} out, or export again to a new folder.",
        )
    limit = request.max_messages
    return replace(
        request,
        channels=base.targets,
        threads=base.threads,
        no_files=not base.files,
        include_system=base.include_system,
        max_messages=max(base.max_messages or 0, DEFAULT_MAX_MESSAGES) if limit is None else limit,
        max_tokens=base.max_tokens if request.max_tokens is None else request.max_tokens,
    )


def _refuse_since_last_into_an_export(request: MessagesRequest, export_to: tuple[Path, bool] | None) -> None:
    """`--since-last` gives only what is new, so an export in the target would be replaced by that and lose the rest."""
    if not request.since_last or export_to is None or not existing_export.holds_export(*export_to):
        return
    path, as_zip = export_to
    raise DiscoopError(
        ExitCode.BAD_ARGS,
        f"{path} already holds an export, and --since-last would replace it with only the new messages.",
        "Give a new --zip file (only a folder export can be updated in place, with --update)."
        if as_zip
        else f'To add the new messages to it: discoop messages --update "{path}". Or give --out a new folder.',
    )


def _refuse_forum_without_threads(request: MessagesRequest, targets: Sequence[tuple[Server, Channel]]) -> None:
    if request.threads:
        return
    for _, target in targets:
        if target.type in FORUM_TYPES:
            raise DiscoopError(
                ExitCode.BAD_ARGS,
                f"#{target.name} is a {target.type_name} channel: it only has threads.",
                "A forum only has threads: drop --no-threads.",
            )


def _refuse_print_on_resume(saved: int, total: int, resume: export.Resume) -> None:
    raise DiscoopError(
        ExitCode.BAD_ARGS,
        f"--print cannot be used while continuing an unfinished export: {saved} of {total} channels were saved"
        " by the run that was interrupted, so their messages are not in memory.",
        f"Run again without --print to finish the export, or delete {resume.staging} to start over.",
    )


def _state_id(messages: Sequence[Message], saved_id: str | None, last_id: str | None, now: datetime) -> str:
    """The message ID `--since-last` saves for a channel or thread that was fetched whole.

    The newest fetched message, unless the saved ID is newer (the state never goes back). Without messages: the newest
    of the saved ID and the `last_message_id` Discord gives, else a snowflake of "now" (an empty channel).
    """
    if messages:
        newest = str(max(int(m.id) for m in messages))
        return saved_id if saved_id is not None and int(saved_id) > int(newest) else newest
    known = [int(known_id) for known_id in (saved_id, last_id) if known_id]
    return str(max(known)) if known else str(from_time(now))


def _estimate_tokens(exported: export.Exported | None) -> int | None:
    """The estimated tokens of messages.md in a finished export (folder or zip); None if there is none to read."""
    if exported is None:
        return None
    try:
        if exported.path.is_dir():
            return tokens.estimate_tokens((exported.path / "messages.md").read_text(encoding="utf-8"))
        with zipfile.ZipFile(exported.path) as archive:
            return tokens.estimate_tokens(archive.read("messages.md").decode("utf-8"))
    except (OSError, KeyError, ValueError, zipfile.BadZipFile):
        return None


@dataclass
class _Threads:
    """The threads of one channel as fetched, and whether something about them is missing."""

    results: list[ChannelMessages] = field(default_factory=list)
    problem: bool = False  # the list or a thread could not be read, or the list may be incomplete
    listed: list[Thread] = field(default_factory=list)  # all Discord listed, also those without messages


@dataclass
class _Place:
    """The messages fetched from a channel or a thread."""

    messages: tuple[Message, ...] = ()
    truncated: bool = False  # stopped at --max-messages
    silent: bool = False  # Discord returned no message at all, of any age: there are none, or they may not be read


@dataclass
class _Run:
    """One `run_messages` call: the settings its steps share, and what they tally up for the outcome."""

    request: MessagesRequest
    directory: Directory
    events: Events
    tz: tzinfo | None
    now: datetime
    window: Window  # the window of the request (`--since-last` makes one per channel and thread)
    limit: int  # messages to fetch per channel and per thread
    query: Query
    options: export.Options
    created: datetime  # the "now" of the window; a continued export keeps the one of its first run
    total: int  # channels the request asked for
    account_sync: dict[str, syncstate.ChannelSync]
    export_to: tuple[Path, bool] | None  # the target and whether it is a zip; None: no export
    resume: export.Resume | None  # the unfinished export that is continued
    saved: set[str]  # IDs of the channels it has finished
    base: _Existing | None = None  # the export that is updated; None: not an update
    update: export.Update | None = None  # the same for the writer
    gone: Mapping[str, DiscoopError] = field(default_factory=dict)  # channels of it that Discord does not give any more
    kept: list[DiscoopError] = field(default_factory=list)  # why channels of it could not be updated
    waiting: list[existing_export.SavedChannel] = field(default_factory=list)  # those, until they are written
    writer: export.ExportWriter | None = None
    results: list[ChannelMessages] = field(default_factory=list)
    skipped: list[DiscoopError] = field(default_factory=list)
    skipped_channels: list[Channel] = field(default_factory=list)
    thread_problems: int = 0
    unchanged: int = 0
    new_sync_updates: dict[str, syncstate.ChannelSync] = field(default_factory=dict)
    pointed_to_update: bool = False  # the note about `--update` is given once

    @property
    def api(self) -> DiscordAPI:
        return self.directory.api()

    # -- the export

    def open_export(
        self, stack: contextlib.ExitStack, cdn: Callable[[], httpx.Client], channels: Sequence[Channel]
    ) -> None:
        """Open the writer of the export of `channels`, and tell that an unfinished one is continued. The writer is in
        `stack`: leaving it by an exception keeps the staging folder for the next run."""
        assert self.export_to is not None
        path, as_zip = self.export_to
        events, request = self.events, self.request
        client = stack.enter_context(cdn())
        writer = self.writer = export.ExportWriter(
            path,
            as_zip,
            query=self.query,
            options=self.options,
            api=self.api,
            cdn=client,
            created=self.created,
            tz=self.tz,
            now=lambda: self.now.timestamp(),
            progress=events.downloads,
            max_tokens=request.max_tokens,
            on_warning=events.warning,
            update=self.update,
        )
        stack.enter_context(writer)
        writer.open(channels, self.resume)
        if self.saved:
            events.resumed(len(self.saved), self.total)
            if request.since_last:
                events.note(
                    "The channels saved by the interrupted run keep their old sync state, so the next"
                    " --since-last fetches them again (duplicates, but nothing is lost)."
                )

    # -- the channels

    def fetch_channels(self, targets: Sequence[tuple[Server, Channel]]) -> None:
        """Fetch every target that is not in `saved` (taken over from an unfinished export)."""
        since_last = self.request.since_last
        fetching = False
        for index, (server, target) in enumerate(targets, 1):
            if target.id in self.saved:
                continue
            channel_sync = self.account_sync.get(target.id) if since_last else None
            if since_last and _is_channel_unchanged(target, channel_sync, self.request.threads):
                self.events.note(f"#{target.name} is unchanged since last sync: skipping.")
                self.unchanged += 1
                continue
            if target.id in self.gone:
                self.events.channel_start(index, self.total, server, target)
                self._cannot_read(self.gone[target.id], target)
                continue
            if fetching:
                self.api.between_channels()
            fetching = True
            self.events.channel_start(index, self.total, server, target)
            self.fetch_channel(server, target, channel_sync)

    def fetch_channel(self, server: Server, target: Channel, channel_sync: syncstate.ChannelSync | None) -> None:
        """Fetch a channel and its threads and hand them on as one unit: to the writer (an export), the results."""
        label = f"#{target.name} ({target.id}) in {server.name}"
        names = {c.id: c.name for c in self.directory.channels(server)}
        window, parent_updated = self._channel_window(target, channel_sync)
        own = self._fetch_own(target, channel_sync, window, label, names)
        if own is None:
            return  # skipped (no access, not found)
        search_window = self._search_window(target, window, parent_updated)
        threads = self._fetch_threads(server, target, names, window, search_window, parent_updated, own)
        if threads is None:
            return  # a forum whose threads cannot be read: skipped
        result = ChannelMessages(server, target, own.messages, own.truncated, threads=tuple(threads.results))
        saved = self._saved(target)
        silent = self._went_silent(own, saved.result.messages if saved is not None else (), label)
        problem = threads.problem or silent
        if self.writer is not None:
            merged = self._merge(target, result, threads.listed)
            self._write_waiting()
            self._write(
                merged.result,
                export.Reading(
                    self._read_to(target, search_window, problem),
                    incomplete=problem,
                    new_messages=merged.new,
                    replaced_messages=merged.replaced,
                ),
            )
        self.events.channel_done(result)
        self.results.append(result)
        if self.request.since_last:
            self._advance_sync_state(target, channel_sync, result, threads.problem)

    def _write(self, result: ChannelMessages, reading: export.Reading) -> None:
        """Download the files of a channel and save it: a crash keeps it."""
        assert self.writer is not None and self.export_to is not None
        _check_disk_space(self.writer, result, self.export_to[0])
        self.writer.add_channel(result, reading)

    def _fetch_own(
        self,
        target: Channel,
        channel_sync: syncstate.ChannelSync | None,
        window: Window,
        label: str,
        names: dict[str, str],
    ) -> _Place | None:
        """The messages posted in the channel itself; None if the channel is skipped.

        A forum has none, and neither does a channel `--since-last` sees nothing new in (its threads are still read).
        """
        if target.type in FORUM_TYPES:
            return _Place()
        if self.request.since_last and _is_own_unchanged(target, channel_sync, self.request.threads):
            self.events.note(
                f"#{target.name}: its own messages are unchanged since last sync, fetching only its threads."
            )
            return _Place()
        saved = self._saved(target)
        try:
            return self._read(target.id, window, label, names, known=saved.result.messages if saved else ())
        except DiscoopError as e:
            if e.code not in _UNREADABLE:
                raise
            self._cannot_read(e, target)
            return None

    def _cannot_read(self, error: DiscoopError, channel: Channel) -> None:
        """Leave a channel out, unless it is the only one: then the run fails with `error`.

        A channel an update has in its export is not left out: what the export has of it is written again as it is.
        """
        if self.total == 1:
            raise error
        saved = self._saved(channel)
        if saved is None:
            self.skipped.append(error)
            self.skipped_channels.append(channel)
        else:
            text = f"#{saved.result.channel.name} was not updated: {error.message} What the export has of it stays."
            error = DiscoopError(error.code, text, error.hint)
            self.kept.append(error)
            self.waiting.append(saved)
        self.events.skipped(error)

    def _read(
        self,
        channel_id: str,
        window: Window,
        label: str,
        names: dict[str, str],
        *,
        known: Sequence[Message] = (),
        quiet_when_empty: bool = False,
    ) -> _Place:
        """Fetch and normalize the messages of a channel or thread; tells about a cut-short window.

        `known` are the messages an update has already: their authors give names to mentions. `quiet_when_empty`: a
        place without messages in the window is left out without a word (a thread).
        """
        request, events = self.request, self.events
        fetched = fetch_messages(
            self.api,
            channel_id,
            window,
            label=label,
            limit=self.limit,
            include_system=request.include_system,
            on_page=lambda count, oldest_id: events.page(count, oldest_id),
        )
        if quiet_when_empty and not fetched.messages:
            return _Place(silent=fetched.nothing_before_end)
        truncated = fetched.hit_limit and (request.last is None or self.max_messages < request.last)
        if truncated and self.base is not None:
            raise DiscoopError(
                ExitCode.ERROR,
                f"Stopped at --max-messages {self.max_messages} in {label}: more messages are waiting there, and an"
                f" update must not leave a gap. The export in {self.base.path} was left unchanged.",
                f"Run the same update with a higher limit, e.g. --max-messages {self.max_messages * 2}: it goes on"
                " where this one stopped.",
            )
        if truncated:
            events.warning(
                f"Stopped at --max-messages {self.max_messages} in {label}: older messages in the window"
                " were not fetched. Raise --max-messages or use a later --from."
            )
        if fetched.nothing_before_end:
            time_label = to_local(window.end, self.tz).strftime("%Y-%m-%d %H:%M")
            events.note(
                f"Discord returned no messages for {label} before {time_label}. Either there are"
                " none, or you lack the Read Message History permission there."
            )
        users = {m.author.id: m.author.name for m in known} | known_users(fetched.messages)
        normalizer = Normalizer(names, users, self.tz)
        messages = tuple(normalizer.message(m) for m in fetched.messages)
        return _Place(messages, truncated, silent=fetched.nothing_before_end)

    @property
    def max_messages(self) -> int:
        """`--max-messages` of this run (`limit` may be less, with `--last`)."""
        return DEFAULT_MAX_MESSAGES if self.request.max_messages is None else self.request.max_messages

    # -- the export that is updated

    def _saved(self, channel: Channel) -> existing_export.SavedChannel | None:
        return self.base.channels.get(channel.id) if self.base is not None else None

    def _merge(self, target: Channel, result: ChannelMessages, listed: Sequence[Thread]) -> existing_export.Merged:
        """What is written for a channel: what was fetched, in an update together with what the export has."""
        saved = self._saved(target)
        if saved is None:
            return existing_export.Merged(result, result.total_messages, 0)
        return existing_export.merge(saved, result, listed)

    def _went_silent(self, place: _Place, saved: Sequence[Message], label: str) -> bool:
        """True if the export has messages of a channel or a thread (`saved`), but Discord does not return a single one
        of any age. That is how it answers without the Read Message History permission, so it cannot count as read."""
        if not place.silent or not saved:
            return False
        self.events.warning(
            f"Discord returned no messages at all for {label}, though the export has {len(saved)}: either they were"
            " all deleted, or you lost the Read Message History permission there. What the export has of it stays."
        )
        return True

    def _read_to(self, target: Channel, search_window: Window, problem: bool) -> datetime | None:
        """Up to when the channel and its threads are complete now, for the next update.

        If something could not be read that is no further than what was certain before, so the next update looks for
        it again, whatever else was read now. In a channel read for the first time nothing is certain then: the start
        of what was looked through.
        """
        saved = self._saved(target)
        if problem:
            return search_window.start if saved is None else saved.known_to
        reached = min(self.window.end, self.created)  # `--to` may be later than now
        return reached if saved is None or saved.read_to is None else max(reached, saved.read_to)

    def _write_waiting(self) -> None:
        """Write the channels that could not be updated as the export has them. They wait until a channel after them
        is read (or the run ends), so a run that can read nothing leaves nothing behind."""
        for saved in self.waiting:
            self._write(saved.result, export.Reading(saved.read_to, incomplete=True))
        self.waiting.clear()

    # -- the windows

    def _channel_window(
        self, target: Channel, channel_sync: syncstate.ChannelSync | None
    ) -> tuple[Window, datetime | None]:
        """The window of a channel, and when its sync state was updated (None without one, or without `--since-last`).

        `--since-last`: the messages with an ID above the saved one (the boundary is exclusive), up to now; a channel
        without state gets the default window. An update: those after the last one in the export.
        """
        saved = self._saved(target)
        if saved is not None:
            return self._window_after(saved.result.messages, saved), None
        if not self.request.since_last:
            return self.window, None
        if channel_sync is not None:
            saved_id = int(channel_sync.last_message_id)
            window = Window(to_time(saved_id), self.now, min_id=saved_id + 1)
            return window, datetime.fromisoformat(channel_sync.updated)
        self.events.note(f"No previous sync state for #{target.name}: fetching the last 24 hours.")
        if not self.pointed_to_update:
            self.pointed_to_update = True
            self.events.note(
                "An existing export folder needs no sync state: discoop messages --update DIR continues it."
            )
        return Window(self.now - DEFAULT_SPAN, self.now), None

    def _window_after(self, messages: Sequence[Message], saved: existing_export.SavedChannel) -> Window:
        overlap = self.update.overlap if self.update is not None else None
        return existing_export.window_after(messages, saved.read_to, self.window, overlap)

    def _search_window(self, target: Channel, channel_window: Window, parent_updated: datetime | None) -> Window:
        """The window in which the threads of a channel are looked for: active in it (`--since-last`: since the
        channel's sync state was updated; an update: since the channel was read)."""
        saved = self._saved(target)
        if saved is not None and self.update is not None:
            return existing_export.search_window(saved, self.window, self.update.overlap)
        if not self.request.since_last:
            return channel_window
        return Window(parent_updated if parent_updated is not None else channel_window.start, self.now)

    def _thread_window(
        self, target: Channel, thread: Thread, channel_window: Window, parent_updated: datetime | None
    ) -> Window:
        """The window of a thread's messages: that of the channel; `--since-last`: after the thread's own saved ID,
        else since the channel's sync state was updated, else the default window; an update: after the last message the
        export has of the thread, else the whole window of the export."""
        saved = self._saved(target)
        if saved is not None:
            known = saved.thread(thread.id)
            return self._window_after(known.messages if known is not None else (), saved)
        if not self.request.since_last:
            return channel_window
        thread_sync = self.account_sync.get(thread.id)
        if thread_sync is not None:
            saved_id = int(thread_sync.last_message_id)
            return Window(to_time(saved_id), self.now, min_id=saved_id + 1)
        if parent_updated is not None:
            return Window(parent_updated, self.now)
        return Window(self.now - DEFAULT_SPAN, self.now)

    # -- the threads

    def _fetch_threads(
        self,
        server: Server,
        target: Channel,
        names: dict[str, str],
        channel_window: Window,
        search_window: Window,
        parent_updated: datetime | None,
        own: _Place,
    ) -> _Threads | None:
        """The threads of a channel that has some, oldest first; None if the channel (a forum) is skipped.

        A list that cannot be read, a thread that cannot be read and a list that may be incomplete are warned about,
        counted as problems and make the outcome partial; the channel's own messages are kept.
        """
        if not (self.request.threads and is_thread_container(target.type)):
            return _Threads()
        try:
            listed = self.directory.threads(target, search_window, refresh=True)
        except DiscoopError as e:
            if e.code not in _UNREADABLE:
                raise
            if target.type in FORUM_TYPES:
                self._cannot_read(e, target)
                return None
            self.events.warning(f"Could not list threads of #{target.name}: {e.message}")
            self.thread_problems += 1
            return _Threads(problem=True)

        found = _Threads(listed=listed.threads)
        if listed.problem:
            found.problem = True
            self.events.warning(f"Thread list of #{target.name} may be incomplete: {listed.problem}.")
            self.thread_problems += 1
        ordered = sorted(listed.threads, key=lambda t: (t.created, int(t.id) if t.id.isdigit() else 0))
        silent: list[Thread] = []
        for number, thread in enumerate(ordered, 1):
            self.events.thread(number, len(ordered), target, thread)
            label = f'thread "{thread.name}" ({thread.id}) in #{target.name}'
            window = self._thread_window(target, thread, channel_window, parent_updated)
            saved = self._saved(target)
            nested = saved.thread(thread.id) if saved is not None else None
            known = nested.messages if nested is not None else ()
            try:
                place = self._read(thread.id, window, label, names, known=known, quiet_when_empty=True)
            except DiscoopError as e:
                found.problem = True
                if e.code not in _UNREADABLE:
                    raise
                self.events.warning(f"Could not read {label}: {e.message}")
                self.thread_problems += 1
                continue
            if self._went_silent(place, known, label):
                found.problem = True
                self.thread_problems += 1
            elif place.silent:
                silent.append(thread)
            if place.messages:  # a thread without messages in the window is left out
                found.results.append(
                    ChannelMessages(
                        server, thread.as_channel(server.id), place.messages, place.truncated, thread=thread
                    )
                )
        if unread := self._unread_threads(target, own, ordered, silent):
            found.problem = True
            self.thread_problems += len(unread)
            names_shown = ", ".join(f'"{thread.name}"' for thread in unread[:3]) + (", ..." if len(unread) > 3 else "")
            self.events.warning(
                f"Discord lists {len(unread)} {'thread' if len(unread) == 1 else 'threads'} with messages in"
                f" #{target.name} but returned none of them ({names_shown}). You may lack the Read Message History"
                " permission there."
            )
        return found

    def _unread_threads(
        self, target: Channel, own: _Place, listed: Sequence[Thread], silent: Sequence[Thread]
    ) -> list[Thread]:
        """Those of the `silent` threads (Discord returned no message of any age) that must have messages.

        Without the Read Message History permission Discord answers with an empty list, not with an error. A thread
        whose messages were all deleted looks the same, so it only counts if Discord says that there are some, or if
        the whole channel is silent, the channel itself and every thread in it.
        """
        end = self.window.before_id
        ended = [t for t in silent if t.last_message_id and int(t.last_message_id) < end]
        if ended and len(silent) == len(listed) and (own.silent or target.type in FORUM_TYPES):
            return ended
        return [t for t in ended if t.message_count]

    # -- the end

    def finish(self, user_id: str | None) -> export.Exported | None:
        """Publish the export (if there is one) and save the sync state: the run went through without an error.

        A run in which nothing could be read fails (channels taken over from an unfinished export count as read). The
        skipped channels are recorded only now, so a run that read nothing leaves no staging folder behind and a
        channel skipped before a crash is simply tried again by the next run.
        """
        errors = [*self.kept, *self.skipped]
        if not self.results and not self.saved and not self.unchanged and errors:
            untouched = " The export was left unchanged." if self.base is not None else ""
            raise DiscoopError(errors[0].code, f"None of the channels could be read.{untouched}", errors[0].hint)
        exported = None
        if self.writer is not None:
            self._write_waiting()
            for channel, error in zip(self.skipped_channels, self.skipped):
                self.writer.add_skipped(channel, export.skip_reason(error.code))
            if self.base is None and self.export_to is not None:
                loss = existing_export.what_was_not_read(*self.export_to, self.window, self.writer.message_counts)
                if loss is not None:
                    self.events.warning(loss)
            exported = self.writer.close(complete=True)
        if self.request.since_last and self.new_sync_updates and user_id is not None:
            syncstate.update_account_channels(user_id, self.new_sync_updates)
        return exported

    # -- the sync state

    def _advance_sync_state(
        self,
        target: Channel,
        channel_sync: syncstate.ChannelSync | None,
        result: ChannelMessages,
        thread_problem: bool,
    ) -> None:
        """Collect the new sync state of a finished channel and its threads (saved when the whole run is done).

        Only a channel that was fetched whole counts: not cut short, no thread problem, no failed file. A thread that
        was cut short stays as it was.
        """
        if result.truncated or thread_problem or self._attachment_failed(target):
            return
        iso_now = (self.now if self.now.tzinfo else self.now.replace(tzinfo=UTC)).astimezone(UTC).isoformat()
        saved_id = channel_sync.last_message_id if channel_sync is not None else None
        new_id = _state_id(result.messages, saved_id, target.last_message_id, self.now)
        self.new_sync_updates[target.id] = syncstate.ChannelSync(new_id, iso_now)
        for nested in result.threads:
            if nested.truncated:
                continue
            thread_sync = self.account_sync.get(nested.channel.id)
            last_id = nested.thread.last_message_id if nested.thread else None
            thread_id = _state_id(
                nested.messages, thread_sync.last_message_id if thread_sync is not None else None, last_id, self.now
            )
            self.new_sync_updates[nested.channel.id] = syncstate.ChannelSync(thread_id, iso_now)

    def _attachment_failed(self, target: Channel) -> bool:
        return self.writer is not None and any(
            job.status == FAILED for job in self.writer.jobs if job.channel_id == target.id
        )


def run_messages(
    request: MessagesRequest,
    *,
    directory: Directory,
    cdn: Callable[[], httpx.Client] = cdn_client,
    now: datetime | None = None,
    tz: tzinfo | None = None,
    events: Events | None = None,
    export_dir: str | None = None,
    default_server: str | None = None,
) -> MessagesOutcome:
    """Fetch the messages of the requested channels and print them or export them (`out_dir` / `zip_file`).

    An export is written channel by channel (`export.ExportWriter`): nothing is put into the target before the last
    channel is done, and a run that is interrupted (`Cancelled`, Ctrl+C, an error) keeps the finished channels in
    `<target>.partial`. The same request, run again, continues there: `events.resumed` tells how many channels are
    taken over, and those are neither fetched nor downloaded again. The exception of an interrupted run goes on
    after `events.interrupted`.

    A channel that cannot be read (no access, not found) is skipped unless it is the only one; that makes the outcome
    `partial`, as does a file that could not be downloaded.

    `request.update` continues an existing export folder in place (`existing_export`): its channels and options are
    taken from the export, only what is newer is fetched, and the merged channels go the same way as any export. So
    the folder stays as it was until the last channel is done. A channel that cannot be read then keeps what the export
    has of it.
    """
    events = events or Events()
    _check_request(request)
    base: _Existing | None = None
    update: export.Update | None = None
    if request.update is not None:
        path = _export_path(request.update, export_dir)
        base = existing_export.read(path, tz=tz, on_warning=events.warning)
        request = _update_request(request, base)
        update = base.update(parse_span(request.overlap, "--overlap") if request.overlap is not None else None)
        export.check_target(path, False)
        export_to: tuple[Path, bool] | None = (path, False)
        _tell_about_update(events, request, base, tz)
    else:
        export_to = validate_export_target(
            request.out_dir,
            request.zip_file,
            request.print_messages,
            request.no_files,
            request.max_file_size,
            export_dir=export_dir,
        )
        _refuse_since_last_into_an_export(request, export_to)

    current_now = now if now is not None else utc_now()
    window, limit, query = _query_for(request, current_now, tz, base)

    user_id: str | None = None
    account_sync: dict[str, syncstate.ChannelSync] = {}
    if request.since_last:
        me = directory.api().get_me()
        user_id = str(me["id"])
        account_sync = syncstate.load_account_channels(user_id, on_warning=events.warning)

    gone: dict[str, DiscoopError] = {}
    if base is not None:
        targets, gone = _update_targets(directory, base)
    else:
        targets = resolve_targets(
            directory,
            request.server,
            request.channels,
            default_server=default_server,
            refresh=request.since_last,
        )
        _refuse_forum_without_threads(request, targets)
    channels = [
        channel
        for _, channel in targets
        if not (request.since_last and _is_channel_unchanged(channel, account_sync.get(channel.id), request.threads))
    ]
    total = len(targets)

    options = _export_options(request, base)
    created = current_now  # the "now" of the window; a continued export keeps the one of its first run
    resume: export.Resume | None = None
    if export_to is not None:
        found = _find_resume(export_to[0], channels, request, options, current_now, tz, base, update)
        if found is not None:
            resume, created, (window, limit, query) = found
        if base is None:
            loss = existing_export.what_would_be_lost(
                *export_to,
                channels,
                window,
                last=request.last,
                limit=limit,
                include_system=request.include_system,
                threads=request.threads,
                tz=tz,
            )
            if loss is not None:
                events.warning(loss)
        elif created < current_now - _SAME_RUN:
            events.warning(
                "This continues the update that was interrupted, so it only reaches until"
                f" {to_local(created, tz).strftime('%Y-%m-%d %H:%M')}. Run the same command once more to add what came"
                " after that."
            )
    saved = {channel.id for channel in channels if resume is not None and channel.id in resume.done}
    if saved and request.print_messages:
        assert resume is not None
        _refuse_print_on_resume(len(saved), total, resume)

    run = _Run(
        request,
        directory,
        events,
        tz,
        current_now,
        window,
        limit,
        query,
        options,
        created,
        total,
        account_sync,
        export_to,
        resume,
        saved,
        base,
        update,
        gone,
    )
    exported: export.Exported | None = None
    try:
        with contextlib.ExitStack() as stack:
            if export_to is not None:
                run.open_export(stack, cdn, channels)
            api = directory.api()
            old_on_pause = getattr(api, "on_pause", None)
            api.on_pause = lambda s, reason: events.pause(s, reason)
            try:
                run.fetch_channels(targets)
            finally:
                api.on_pause = old_on_pause
            exported = run.finish(user_id)
    except BaseException:
        if run.writer is not None:
            _announce_interruption(events, run.writer, total)
        raise

    return MessagesOutcome(
        results=run.results,
        skipped=run.skipped,
        exported=exported,
        query=query,
        resumed=len(saved),
        total=total,
        skipped_channels=run.skipped_channels,
        thread_problems=run.thread_problems,
        unchanged=run.unchanged,
        tokens_estimate=_estimate_tokens(exported),
        kept=run.kept,
    )


def _tell_about_update(events: Events, request: MessagesRequest, base: _Existing, tz: tzinfo | None) -> None:
    until = to_local(base.end, tz).strftime("%Y-%m-%d %H:%M")
    events.note(f"Updating {base.path}: {len(base.targets)} channels, {base.message_count} messages until {until}.")
    if base.threads and not base.records_reading:
        events.note(
            "It was made by discoop 1.1.0 or older, which does not record threads it could not read. If that run ended"
            " with exit code 9, use --overlap once with a span that reaches back to its start."
        )
    if not base.threads:
        events.note("The export was made with --no-threads, so threads are left out of the update too.")
    if base.since_last:  # only true until the first update
        names = ", ".join(f"#{channel.result.channel.name}" for channel in base.channels.values())
        skipped = len(base.targets) - len(base.channels)
        events.warning(
            f"The export was made with --since-last, which leaves out channels without news. It has {names}, and only"
            " these are updated from now on."
            + (
                f" {skipped} more could not be read then: what was posted there between the last sync and"
                f" {'the beginning' if base.start is None else to_local(base.start, tz).strftime('%Y-%m-%d %H:%M')}"
                " will be missing."
                if skipped
                else ""
            )
        )
    if base.max_tokens_guessed and request.max_tokens == base.max_tokens:
        events.note(
            f"The export does not say how large its parts/ may be: they are split at {base.max_tokens} estimated"
            " tokens now, the size of the largest one. Give --max-tokens for another size."
        )


def _announce_interruption(events: Events, writer: export.ExportWriter, total: int) -> None:
    """Tell where the channels that were saved wait, if there are any. Never raises: the original exception goes on."""
    with contextlib.suppress(Exception):
        kept = writer.close(complete=False)  # the `with` has closed it already: this is its first result
        if not kept.complete and kept.path != writer.target:
            events.interrupted(len(writer.done), total, kept.path)
