# Changelog

All notable changes to this project. Format based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
versions adhere to [SemVer](https://semver.org/).

## [Unreleased]

## [1.2.0] - 2026-12-28

An existing export can be continued in place: `discoop messages --update DIR` adds only what is new and leaves one continuous export. `--since-last` can no longer replace an export with only its news.

### Added
- **`discoop messages --update DIR` (2026-12-28, P37, [ADR 0027](docs/decisions/0027-update-an-export-in-place.md)):**
  - Channels, start and options come from the export; new messages, new messages in old threads, new threads and new files are merged in. Works for exports of 1.0.0 and 1.1.0 too.
  - `--overlap SPAN` (`48h`, `3d`, `2w`) reads the end of the export again for edits, reactions and pins.
  - The export stays untouched until the update is complete; an interrupted one continues with the same command. `--max-messages` reached: exit code 1, nothing changed. Something could not be read: exit code 9, the export keeps what it had, the next update tries again.
  - Before an update is published, the new `messages.jsonl` is read back: every message the export had must be there, none twice, and the export must not have changed meanwhile.
  - Summary fields `new_messages`, `replaced_messages`, `updated_from`, `updated_to`.
- **Manifest and JSON fields:** `channels[].read_to`, `channels[].own_truncated`, `channels[].thread_list`, `query.max_tokens`, after an update `first_created` and `updates`; `started_thread` in every JSON message ([design.md, section 6.3](docs/design.md#63-where-output-goes-console-folder-zip)).
- **One run per target:** a second export or update with the same target is refused while the first is running (`src/discoop/lock.py`). Before, two runs at once could damage the export without a word.
- **Tests:** `tests/fake_world.py` (a fake Discord that goes on living between two runs), `test_update_export.py`, `test_update_cli.py`, `test_existing_export.py`, `test_lock.py`, and an export made by 1.0.0 as a fixture.

### Changed
- **A normal export into an existing one warns** before the first request if it would leave out something the export has, and at the end if a channel of it could not be read this time. It still replaces the export.
- **Threads that Discord lists with messages but returns none of** are a problem now (warning, exit code 9) instead of being left out silently. The Read Message History permission is probably missing there.
- `partial` in the manifest is also `true` if a thread could not be read.
- `discoop agent-guide` and the skill recommend `--update` for continuing an export, say that it needs 1.2.0, and no longer recommend `--since-last` into an export folder.

### Fixed
- **`--since-last` with `--out` or `--zip` into an existing export no longer loses the history** (2026-12-28): it replaced the export with only the new messages, deleted the files of channels without news, and left an empty export if there was no news at all. It is refused now (exit code 8, before the first request).

## [1.1.0] - 2026-11-12

Releases through tags, GitHub Releases and the `stable` branch, a passive update notifier in the CLI, the TUI and `discoop doctor`, and a test suite that runs in parallel. Installation now uses `uv tool install git+https://github.com/filbam/Discoop@stable`; an existing install from `main` moves once with `uv tool install --force git+https://github.com/filbam/Discoop@stable`.

### Added
- **Update notifier across core, CLI, TUI, `doctor`, `config`, and AI instructions (2026-11-12, P34, [ADR 0025](docs/decisions/0025-update-notifier.md)):**
  - **Core module (`src/discoop/update_check.py`):** passive, unauthenticated `GET https://api.github.com/repos/filbam/Discoop/releases/latest` using the existing `httpx` dependency (no new dependencies), `Accept: application/vnd.github+json`, `User-Agent: discoop/<version>`, and a `2` s timeout. Strictly never sends `Authorization`, cookies, or user data (even when `GITHUB_TOKEN` or `GH_TOKEN` is set). HTTP `404` counts as no release published yet; all other HTTP, network, timeout, or payload errors are silent to users and logged at `DEBUG` on `discoop.update_check` (`NullHandler`).
  - **SemVer & URL safety:** parses `tag_name` (`vX.Y.Z` or `X.Y.Z`) into strict ASCII integer triples and notifies only when strictly newer than `discoop.__version__` (`0+unknown` never notifies). Validates `html_url` starts with `https://github.com/filbam/Discoop/releases/`, falling back to `https://github.com/filbam/Discoop/releases/tag/<tag>`.
  - **Atomic cache (`paths.data_dir() / "update-check.json"`):** stores Unix-second `checked_at`, `latest_version`, `latest_url`, `failed_at`, and `notified_at` via `replace_file` (`os.replace`); missing or corrupt files count as an empty cache; checks at most once per `24` h after success and retries no sooner than `1` h after failure while preserving prior `latest_*` fields.
  - **Config & off switches (`src/discoop/config.py`, `tests/conftest.py`):** new `update-check` key (`on`/`off`, default `on`, shown by `config list` in text and JSON). Truthy `DISCOOP_NO_UPDATE_NOTIFIER` or `update-check=off` disables all checks with zero network requests; truthy `CI` suppresses CLI background checks and notices; `isolated_env` sets `DISCOOP_NO_UPDATE_NOTIFIER=1` by default so unrelated tests stay offline.
  - **CLI notice (`src/discoop/cli.py`, `src/discoop/output.py`):** `_CliCommand` and `profiles_app` start a daemon-thread check when due and wait at most `1` s at command end before printing a 3-line ASCII notice to `stderr` (yellow in Rich mode, unstyled in plain mode, `soft_wrap=True`), throttled by `notified_at` (`24` h). Suppressed when `stderr` is non-TTY, `CI` is truthy, disabled, `ui`/`--ui`, `--version`, help/no subcommand, usage errors, `--format json`/`jsonl`, `--progress-json`, or exit `130` (`KeyboardInterrupt`/`typer.Abort`); printed after output and error messages without altering exit codes.
  - **`discoop doctor` (`src/discoop/cli.py`):** adds a 7th row `update` right after `version`. Always performs a fresh check (`force=True`, `include_ci=False`, updating `update-check.json` while preserving `notified_at`; single HTTP call even on a TTY); the `update` row always reports `OK` and never changes doctor's exit code. Detail variants: `up to date (latest <ver>)`, `<ver> available: uv tool upgrade discoop`, `no release published yet`, `skipped (update-check is off)`, or `could not check: <short reason>`.
  - **TUI (`src/discoop/tui/app.py`, `src/discoop/tui/discoop.tcss`):** adds `#update-indicator` in `#top-bar` right after `#mode-indicator`, hidden until a newer release is found and then showing `↑ <latest>` in `$warning` while keeping `75x28`, `80x24`, and `140x40` layouts valid. Mount worker `@work(thread=True, group="update", exit_on_error=False)` runs isolated from the `net` group (with injectable `DiscoopApp(..., update_check_fn=...)` seam), ignores and never writes `notified_at`, and logs `New release <latest> is available (you have <current>). Quit and run: uv tool upgrade discoop. Release notes: <url>` once per session in `#event-log`.
  - **AI instructions (`src/discoop/agent_guide.py`, `.claude/skills/discoop/SKILL.md`):** new rule stating that update notices are informational and terminal-only, and that agents report them (or `doctor`'s `update` row) to the user and never run `uv tool upgrade`, `uv tool install`, or reinstall `discoop`.
  - **Tests:** offline tests in `tests/test_update_check.py` (40), `tests/test_config.py` (12 total), `tests/test_cli_update_notice.py` (48), `tests/test_doctor.py` (21 total), `tests/test_agent_guide.py` (16 total), and `tests/test_tui_update.py` (40); full suite verified (`1355 passed, 1 skipped` on Windows, after the review fixes below). `[ASSUMPTION]`: live GitHub `releases/latest` detection remains unverified until releases are published on GitHub.
- **Release workflow, `scripts/release_notes.py`, and `@stable` branch (2026-11-12, P35, [ADR 0024](docs/decisions/0024-releases-tags-and-stable-branch.md) superseding [ADR 0015](docs/decisions/0015-public-repo-and-installation.md), [analysis](docs/analyses/release-process.md)):**
  - **Workflow (`.github/workflows/release.yml`):** tag-triggered (`v[0-9]+.[0-9]+.[0-9]+`) with top-level `permissions: contents: read` and restricted strictly to `actions/checkout@v6` and `astral-sh/setup-uv@v10.3.3`. `test` job runs `uv sync --locked` and `uv run pytest` across `[ubuntu-latest, windows-latest, macos-latest]`; `release` job (`needs: test`, `ubuntu-latest`, `permissions: contents: write`, `fetch-depth: 0`) generates `$RUNNER_TEMP/notes.md` (outside the checkout), runs `uv build`, fast-forwards `stable` via non-forced `git push origin "$GITHUB_SHA:refs/heads/stable"`, and creates the GitHub Release via `gh release create ... --verify-tag --title "discoop X.Y.Z" --notes-file "$RUNNER_TEMP/notes.md"` with `GH_TOKEN`.
  - **Release notes script (`scripts/release_notes.py`):** standalone Python standard-library script (`argparse`, `pathlib`, `re`, `sys`, `tomllib`) outside `src/`, validating strict ASCII `vX.Y.Z` tags against `project.version` in `pyproject.toml` and extracting the non-empty `## [X.Y.Z] - <date>` body from `CHANGELOG.md` with LF output.
  - **Installation target (`README.md`, `docs/design.md`, `CLAUDE.md`):** user installations now target `@stable` (`uv tool install git+https://github.com/filbam/Discoop@stable`); upgrades remain `uv tool upgrade discoop`, and existing `main` installations switch once with `uv tool install --force git+https://github.com/filbam/Discoop@stable`. Commit `4788d98` (`1.0.0`) predates the workflow; the owner will tag it `v1.0.0` and create its Release by hand later (not done yet); `1.1.0` will be the first workflow-driven release.
  - **Tests & verification:** 24 offline tests in `tests/test_release_notes.py` (including CRLF-tolerant workflow YAML parsing on working copies); `[VERIFIED]` locally on 2026-11-12 in an isolated `%TEMP%` clone and `UV_TOOL_*` directories (`scripts/release_notes.py`, `uv build`, `@stable` install, `uv tool upgrade discoop`, one-time `--force` switch, and non-forced bare-remote `stable` fast-forward / non-fast-forward rejection in [release-process.md](docs/analyses/release-process.md)). `[ASSUMPTION]`: live GitHub Actions execution across the 3-OS runner matrix, remote `stable` push, GitHub Release creation, and live HTTPS `@stable` installs remain unverified until `v1.1.0` is pushed.
- **Review fixes (Claude, 2026-11-12):** the review of the two entries above led to these fixes:
  - Quitting `discoop ui` no longer waits for an in-flight update check: the check runs in a daemon thread and the worker returns on cancel.
  - `#status-indicator` is no longer cut at 75 columns.
  - No background update check for any `config` command (settings management), so `config set update-check off` never makes a request.
  - The release workflow writes the release notes to `$RUNNER_TEMP/notes.md`, so they no longer land in the sdist ([analysis](docs/analyses/release-process.md), V3).
  - Stronger tests: quitting while a check is pending, a late result after the app has closed, request and cache assertions in the CLI notice tests, and the layout with a 32-character username.
  - Documentation corrections: the `@stable` note until the first release exists and the Releases page link in `README.md`, the required push order for `stable` (ADR 0024, design, `CLAUDE.md`, journal), the wording of the doctor `update` row, `v1.0.0` not tagged yet, the full CLI notice eligibility rules (no notice after a usage error, no background check for `config` commands, `doctor` reuses its own result), the release and GitHub-call rules in `CLAUDE.md` and `AGENTS.md`, the `status` part of P34 and P35, and evidence markers and anonymised paths in [release-process.md](docs/analyses/release-process.md).
  - Full suite after the fixes: `1355 passed, 1 skipped` in three parallel runs in a row (about 29 s each); `uv lock --check` passes.

### Changed
- **Tests run in parallel by default (2026-11-12, P36, [ADR 0026](docs/decisions/0026-parallel-tests.md), [analysis](docs/analyses/test-speed.md)):** plain `uv run pytest` now runs the suite with pytest-xdist on all logical cores.
  - New dev dependency `pytest-xdist` (in the `dev` group only, with its dependency `execnet` in `uv.lock`); the runtime dependencies of the package are unchanged.
  - `pyproject.toml` `[tool.pytest.ini_options]` sets `addopts = ["-n", "auto", "--dist", "worksteal"]`, so people, agents and the release workflow (`.github/workflows/release.yml`, unchanged) all get the parallel run.
  - Serial run for one file or for debugging with `print`/`pdb`: `uv run pytest -n0 tests/test_x.py`. Quick run without the TUI tests: `uv run pytest --ignore-glob="tests/test_tui_*.py"` (about 18 s).
  - `[VERIFIED]` on 2026-11-12 on the owner's Windows 10 machine (16 logical cores): the full suite went from 226.6 s serially to about 35 s in parallel.
  - Two TUI tests that read the footer after a single `pilot.pause()` were flaky in parallel (`test_footer_lists_p_and_o_and_not_the_ctrl_keys`, `test_footer_key_runs_the_binding`); they now wait with `wait_until`, and 6 full parallel runs in a row passed.

### Fixed
- **No local-only files in a locally built sdist (2026-11-12):** `uv build` on Windows packed `Temp/` (scratch logs with real server and channel names) into the sdist, because `.gitignore` says `/temp/` and hatchling matches it case-sensitively while git on Windows does not. `pyproject.toml` now has `[tool.hatch.build.targets.sdist] exclude` for `/Temp`, `/temp`, `/exports`, `/prototype/out`, `*.zip`, `config.toml`, `.env`, `*.env` and `.claude/settings.local.json`, and `.gitignore` also lists `/Temp/`. `[VERIFIED]` 2026-11-12: the sdist went from 171 files (3 of them in `Temp/`) to 168 with none of those paths; the local build output was deleted and never published. The release workflow builds from a clean checkout, where `Temp/` does not exist.
- **The test suite passes under GitHub Actions (2026-11-12):** the first release run ([run 43313940888](https://github.com/filbam/Discoop/actions/runs/43313940888)) failed on `ubuntu-latest` with 1 of 1356 tests, `tests/test_cli.py::test_login_help_lists_the_browser_options_and_the_rule_for_agents[--human]`: with `GITHUB_ACTIONS` set, Typer forces coloured help, and the test searched text that ANSI codes split. The test now strips ANSI codes. `[VERIFIED]` 2026-11-12: with `GITHUB_ACTIONS=true CI=true` the local suite went from 1 failed to 1355 passed, 1 skipped.
- **Every OS reports in the release workflow:** the test matrix has `fail-fast: false`, so a failure on one OS no longer cancels the others (in the first run, Windows and macOS were cancelled before they finished).

## [1.0.0] - 2026-11-10

First `1.x` release; earlier `0.x` numbers were never published.

### Added
- **Single-source package version ([ADR 0023](docs/decisions/0023-version-and-single-source.md)):** `pyproject.toml` (`project.version`) is now the single place storing the version number; `discoop.__version__` reads it at runtime via `importlib.metadata.version("discoop")` (with `"0+unknown"` fallback when uninstalled), guarded by `tests/test_version.py`.
- **First real-account check of browser login (2026-11-10, Windows 10, [analysis](docs/analyses/browser-login.md) section 7):** verified Chrome `--debug` login (`source=storage`, `profile_removed=true` in 0.41–0.50 s, `GET /users/@me` 200, `WinVaultKeyring`), Edge `--browser-path` login, `--timeout 30` exit code `2`, clean folder/process removal, and starting `discoop ui`.
- **Browser login in the TUI (`discoop ui`, 2026-11-10, P31, P32, [ADR 0022](docs/decisions/0022-browser-login.md)):** `LoginModal` (`F3`) now supports logging in through the user's own browser alongside QR login and pasted tokens.
  - Added `[ Log in with browser (b) ]` (`#row-login-browser`) right below the QR row, binding `b` (`action_browser_login`, footer label `Browser`), and listed `b` in Help (`GUIDE_KEYS`). Pressing `b` while a login is already running (`_busy`) does nothing.
  - Added the `-browser` view state (`modals.py`, `discoop.tcss`, fitting in 80x24 and 140x40): hides the form, updates the status label across `Opening <name>...`, `A browser window opened (<name>). Log in to Discord there; solve a captcha if one appears.`, and `Login detected, closing the browser window...`, reuses the countdown timer from `on_opened(deadline)`, and shows a plain-ASCII passkey cancellation and `Esc` notice.
  - Flow: calls `find_login_browser()`, awaits `wait_for_browser_token` via constructor-injected seams (`find_browser_fn`, `wait_for_browser_token_fn`) inside a worker, and verifies/stores the token via `_finish_login`. Pressing `Esc` cancels the worker (`workers.cancel_node`), letting the engine close the window and delete the temporary profile while the dialog closes without storing anything.
  - Tests in `tests/test_tui_modals.py`: Pilot tests for success, busy guards, closed-window and timeout failures returning to the form, `Esc` cancellation reaching the real `wait_for_browser_token` against `FakeCdpBrowser`, `browser-path` config integration, and 80x24/140x40 layout checks. On 2026-11-10 (Windows 10), the owner started `discoop ui` and reported no issues; individual TUI browser-login steps (`b`, `Esc` cancellation, captcha redirection) were not reported separately.
- **`discoop login --browser` in the CLI, the config key `browser-path`, and the rule for AI agents (P31, P32, P33, [ADR 0022](docs/decisions/0022-browser-login.md), [analysis](docs/analyses/browser-login.md)):** the engine below is now reachable from the command line (and from the TUI, see the entry above).
  - Command: `discoop login --browser` opens the user's own Chrome, Edge, Chromium or Brave in a separate window with a temporary profile. The user logs in there (password, the QR code on the web page, 2FA, captcha). Discoop reads the token over the DevTools Protocol, closes the window, verifies the token with `GET /users/@me` and stores it exactly like after a QR login (`login.browser_login`, which reuses `verify_and_store`), then clears the cache and prints `Logged in as <name>.` and `Token stored in <where>.`
  - Notices through `Output.note` (dim on stderr for a human, in plain mode only with `--verbose`): before the window opens what will open and that a Windows passkey dialog may appear and can be cancelled; then how long Discoop waits and that Ctrl+C cancels; then that the login was detected.
  - Options: `--browser-path PATH`, `--timeout SECONDS` (30 to 1800, default 300), `--format text|json`, `--progress-json`. Exit code 8 for `--browser` with `--token`, `--trace` or `--handshake-only`, for `--browser-path`, `--timeout`, `--progress-json` or `--format json` without `--browser`, and for `--timeout` outside 30 to 1800. Exit code 2 when the window is closed, the time runs out, or Discord does not accept the token that was read (nothing is stored; the message says so instead of the misleading "stored token is invalid"). Exit code 1 when no browser can be used. Ctrl+C is 130, and the window is closed and the profile deleted first.
  - Machine-readable: `--format json` prints only one JSON object on stdout, `{"logged_in": "yes", "user": ..., "user_id": ..., "token_storage": ..., "browser": "chrome"}` (the keys of `status --format json` without `data_dir`, plus the lower-case browser id). `--progress-json` writes exactly four events as JSON lines on stderr, IDs and numbers only and never a name: `browser_launch` (lower-case browser name), `browser_open` (`timeout_seconds`), `token_captured`, `logged_in` (`user_id`). Errors stay text (`ERROR <NAME>:` and `HINT:`).
  - Config key `browser-path`: an absolute path, checked on `config set` (it must be an existing file; a folder is rejected), shown by `config list` in text and JSON. Order of precedence: `--browser-path`, then the setting, then auto-detection (`login.find_login_browser`). The TUI settings dialog does not show the key yet; it keeps the value when it saves the other settings.
  - Plain mode: `login --browser` is allowed, because the human logs in in the window and the agent never sees the password or the token. `login` without `--browser` and `login --token` stay refused with exit code 2 (ADR 0009 amended by ADR 0022).
  - Rule for AI agents (P33), in `discoop agent-guide` (new section LOGGING IN), in the skill `discoop` (new section "Logging in", hard rule 2, the exit code table and the recipe for exit code 2), in the note of `discoop --help` and in the help of `login`: never run `discoop login` or `login --token` and never handle a token or a password; tell the user in plain words that a browser window will open in which they log in themselves (a Windows passkey dialog may appear); wait for their explicit consent; only then run `discoop --plain login --browser`, optionally with `--format json --progress-json`; give the shell a timeout longer than the 5 minutes the command may take, or run it in the background; never type into or click in the window and never read the token, cookies or profile; exit code 0 is logged in, 2 is window closed or time ran out (ask whether to try again), 1 is no usable browser (ask the user to run `discoop login` or `discoop login --token`). A test keeps the guide and the skill in step.
  - New tests (`tests/test_login_browser.py`, `tests/test_login_browser_cli.py`, helper `tests/browser_rig.py`, additions to the tests of login, CLI, config, agent guide and the QR flow): `browser_login` with scripted seams, the whole login through the real engine against the fake DevTools server (token from storage and from the header, closed window, timeout, rejected token, Ctrl+C), the notices and the four events, all option checks, plain mode, exit codes, the precedence of `--browser-path`, the setting and auto-detection, the secrecy of the token in the log file and all outputs with `--debug --log`. The suite went from 1047 passed and 1 skipped to 1159 passed and 1 skipped. Nothing starts a real browser or contacts Discord.
  - `[VERIFIED]` / Unverified (2026-11-10, Windows 10, [analysis](docs/analyses/browser-login.md) section 7): Chrome `--debug` login (`source=storage`, `profile_removed=true` in 0.41–0.50 s, `GET /users/@me` 200, `WinVaultKeyring`), Edge `--browser-path` login, `--timeout 30` returning exit code `2`, and clean profile/process removal were checked on a real account. Still unverified: QR code on the web page, a real captcha, closing the window with X, Ctrl+C (130), `Esc` in TUI, the Windows passkey dialog, Edge first-run screens, `source=header`, Discord Settings > Devices, `status` the next day, hard kill, Linux, and macOS.
- **Browser login engine (P31, [ADR 0022](docs/decisions/0022-browser-login.md), [analysis](docs/analyses/browser-login.md)):** new package `src/discoop/browser_login/` for logging in through the user's own Chrome, Edge, Chromium or Brave when QR login fails (for example because Discord asks for a captcha). The engine exists and is tested against a fake DevTools server. It was added first; the entries above wire it into the CLI and the TUI.
  - Interface: `find_browser(configured)` (Chrome, Edge, Chromium, Brave in that order; Linux needs `DISPLAY` or `WAYLAND_DISPLAY`) and `await wait_for_browser_token(listener, browser=..., timeout=300, poll_interval=1)`, which returns the raw token string. The listener (`on_launching`, `on_opened(deadline)`, `on_captured`) never receives the token. Errors are `DiscoopError`: exit code 2 when the window is closed or the time is up, exit code 1 when no browser is found, it cannot start, or it does not respond as expected.
  - How it works: the browser starts as a separate instance with a fresh temporary profile (`--user-data-dir`, `--remote-debugging-port=0`, no automation or detection-evasion flag), the user logs in in that window, and Discoop reads the token over the DevTools Protocol with the existing `websockets` dependency (no new dependency). Two sources are watched at once and the first hit wins: the localStorage key `token` (DOMStorage domain, `securityOrigin` first, `storageKey` as fallback) and the `Authorization` header of the page's own requests to `https://discord.com/api/`. The caller verifies the token with Discord and stores it.
  - Cleanup in every path (success, error, timeout, task cancellation, Ctrl+C, a failed start, a second cancel during cleanup): `Browser.close`, terminate, kill, then the profile is deleted with retries (extended-length paths on Windows), all before the call returns. A hard-killed run leaves a profile with a live web session, so `discoop-browser-*` folders older than 24 hours are deleted at the next start, and an `atexit` hook handles a session whose cleanup never ran.
  - Closed-window detection: connection lost, process exited, or no page target for two consecutive polls (closing the last window is expected not to quit the app on macOS). A browser that relaunches itself (Edge 157 on Windows: the first process exits with code 0) is handled. The engine follows the page that shows `discord.com`.
  - No secrets in logs: logger `discoop.browser_login` writes short `key=value` events at DEBUG only ([ADR 0018](docs/decisions/0018-logging.md)); the `websockets` frame logger is silenced because it logs token fragments at DEBUG.
  - 178 new tests with a fake DevTools server (a real WebSocket server) and a fake browser process; no real browser is started (the suite went from 870 to 1048 tests; one of them is skipped where symbolic links need extra rights).
  - `[VERIFIED]` on 2026-11-10 with Chrome 157.0.8103.38 and Edge 157.0.4341.42 (Windows 10, headless, local pages on `127.0.0.1`, never Discord): the `DevToolsActivePort` format, that no Origin header is needed (a foreign one gets HTTP 403), `Browser.close`, both `DOMStorage` storage-id forms, that `DOMStorage.enable` is not required, the `Authorization` header in `Network.requestWillBeSent`, and six end-to-end scenarios (token from storage, from the header, page closed, browser killed, timeout, task cancelled) with no profile or process left behind. Found on the way: Edge 157 relaunches itself on Windows, and a profile path over 260 characters cannot be deleted without the `\\?\` prefix.
  - `[VERIFIED]` / `[ASSUMPTION]` (2026-11-10, Windows 10, [analysis](docs/analyses/browser-login.md) section 7): `[VERIFIED]` that `DOMStorage.getDOMStorageItems` reads Discord's `localStorage` `token` (`source=storage`) and that headed Chrome removes its temporary profile in 0.41–0.50 s (`profile_removed=true`, no WARNING). Still `[ASSUMPTION]` / unverified: whether `window.localStorage` is hidden from page scripts, `source=header`, closing a headed window with X, captcha, passkey dialog, Linux and macOS, and snap/flatpak browsers.
- **Agent skill `discoop` (2026-11-09):** `.claude/skills/discoop/SKILL.md` teaches an AI agent how to use the CLI: hard rules (always `--plain`, never log in for the user, safe mode), the `status -> servers -> channels -> threads -> messages` workflow, export layout, resume and exit code `9`, `--since-last`, `--max-tokens`, profiles, exit codes and recipes. It points to `discoop agent-guide` as the authoritative reference generated from the code. Its description triggers on any request to read, download, export or analyse Discord data. Step 0 requires running `discoop agent-guide` first; if it fails, fall back to `discoop --help` and `discoop <command> --help` to find out whether the parameter changed; information from the tool always overrides the skill.
- **Real account verification (2026-11-04, [analysis](docs/analyses/real-account-check-2026-11-04.md)):** round 2 features were tested on a real account (VUT FIT server, `safe` mode, small windows, exports in a temporary folder deleted after the run).
  - `[VERIFIED]`: `doctor` (6 checks OK), `status`, `servers`, `channels`, `threads` and forum export, script-triggered interruption (code 130) and resume from `.partial`, `--since-last`, `--zip` with `--max-tokens`, `--debug --log` logs without leaks, `--progress-json`. The user confirmed `discoop ui` and QR login in the TUI.
  - New findings: `message_count` in the thread list does not include the forum post starter message. `has_more` was `true` again on the last archived page (the window found the end).
  - **Known limitation (unfixed):** an attachment described differently by the API than by the CDN (different size and content type) will be re-downloaded upon repeated export into the same folder because ID-and-size reuse does not recognize it. Observed on a single attachment, harmless.
  - Unverified: real Ctrl+C from the console, Ctrl+C and forum selection in TUI, export of a large forum, a new reply in a thread between two `--since-last` runs, private threads and HTTP 202, export with many attachments, Linux and macOS.
- **Resilient export by channels, staging folder, and automatic resume (P26, [ADR 0017](docs/decisions/0017-reliable-export-and-partial-success.md)):**
  - The `ExportWriter` class (`src/discoop/export.py`) writes exported data channel by channel into staging folder `<target>.partial` (for zip archive `<name>.zip.partial`), without keeping the entire history in memory.
  - Atomic publishing to the target path upon full and successful completion (`close(complete=True)`). A previous finished export is never overwritten or corrupted by an interrupted run.
  - Automatic resume without a new flag: if the target `.partial` matches the request (`request_fingerprint`), the run automatically resumes the in-progress export, and finished channels and their attachments are not re-downloaded. The fingerprint also covers the `threads` (`--no-threads`) and `since_last` (`--since-last`) options: an interrupted export with threads will not be resumed by a run with `--no-threads`, and a `--since-last` run will not resume a normal one (and vice versa); it starts from scratch instead.
  - A relative time window (e.g. `--from 1d`) is calculated on resume from the creation time of the original run (`Resume.created`), so the window contents do not shift.
  - Combining `--print` with resuming a partial export where channels are already finished is rejected with exit code 8 before downloading any messages.
  - New exit code `9` (`ExitCode.PARTIAL`) in CLI when skipping an inaccessible channel (403 `NO_ACCESS`, 404 `NOT_FOUND`), an attachment download error, or a skipped thread. Files omitted by the user via `--no-files` or `--max-file-size` do not trigger code 9.
  - Extension of `manifest.json` with fields `request`, `targets`, `skipped_channels`, `interrupted`, `partial`, and `complete`.
- **Full support for threads and forum posts in export and CLI (P27, [ADR 0019](docs/decisions/0019-threads.md)):**
  - Threads are enabled by default in `discoop messages` (`request.threads = True`), with the option to disable them via the `--no-threads` flag.
  - Support for forum channels (type 15) and media channels (type 16) as full-fledged targets for `messages`; a forum with `--no-threads` is rejected with code 8 and a hint.
  - Downloading both active and archived threads via `threads/search` with `limit=25`, offset pagination, and end-of-list detection via an empty or incomplete page (based on the analysis [thread-probe-2026-11-04.md](docs/analyses/thread-probe-2026-11-04.md)).
  - Thread nesting in export: `channels/<channel>.md` contains subsections for individual threads with forum tags, `messages.md` and `messages.jsonl` are flat with thread identification, thread attachments go to `files/<parent>/`.
  - Limits `--max-messages` and `--last N` apply independently to the parent channel and to each individual thread.
  - New command `discoop threads -s SERVER -c CHANNEL [--from ...] [--to ...] [--refresh] [--format text|json]` for quickly listing threads and forum posts (id, archived, messages, last_activity, tags, name) in human, plain, and JSON formats.
  - Event `thread` for `--progress-json` containing numeric identifiers and counts without leaking names or text.
- **Incremental download `--since-last` and disk space check (P28, [ADR 0020](docs/decisions/0020-since-last.md)):**
  - New flag `discoop messages --since-last` (mutually exclusive with `--from`, `--to`, `--last`), which downloads only messages newer than the last successful export of each channel and thread.
  - Persistent file `sync-state.json` in `paths.data_dir()` separated from the SQLite cache (survives `clear_cache`), keyed by user account ID.
  - Exclusive snowflake lower bound `saved_id + 1` to prevent duplicate download of the last seen message.
  - State update occurs only after a complete and successful channel export (not on error or `truncated`).
  - Skipping inactive channels when `Channel.last_message_id <= saved_id` (the server's channel list is refreshed on `--since-last` so `last_message_id` is up to date):
    - a channel that cannot have threads, or any channel with `--no-threads`: skipped completely (0 requests),
    - a text or announcement channel with threads enabled: its own messages are not downloaded, but its thread list is retrieved and threads are downloaded as usual,
    - forum and media channels are never skipped.
    - `[ASSUMPTION]` `last_message_id` of a text channel is reliable: confirmed on two samples from the thread probe and in the real account check on 2026-11-04 (matched on 20 of 25 readable channels).
  - After an interrupted and resumed `--since-last` run, channels saved by the interrupted run retain their old state and will be re-downloaded next time (duplicates, nothing lost). The run displays a note about this.
  - Preventive check of free disk space before downloading attachments for each channel (`ExportWriter.bytes_to_download` + `shutil.disk_usage`): only counts files that will actually be downloaded (excluding those already in the export or omitted via `--no-files` or `--max-file-size`). Rejection with exit code 1 if a safety margin of at least 50 MB is not available.
- **Token splitting of export, token estimation in summary, and profiles in CLI (P29):**
  - New module `src/discoop/split.py` and CLI flag `--max-tokens N` (with `--out` as well as `--zip`, rejected with code 8 before calling API if neither is provided): splits `messages.md` into parts `parts/part-NNN.md` with headers `<!-- discoop part X of Y -->`. Splits only on boundaries of messages and channel/thread headings (a message containing a `# Heading` line remains intact). Limitation: a line in a message body that looks exactly like `[2026-01-01 10:00] x` immediately after an empty line cannot be distinguished from a message header.
  - Parts are created only upon completion of the export in the staging folder and are published alongside it (both into the folder and into zip), so a crash before completion leaves no `parts/` in the target. On repeated export to a folder, old `parts/part-*.md` are replaced with new ones (or deleted if there are none). Parts are not included in the manifest.
  - Display of a line with token estimation `tokens: ~... (estimate, about 4 characters per token)` in the export summary.
  - Named configuration profiles: flags `--profile NAME` (load values with override support) and `--save-profile NAME` (save settings before downloading), and new commands `discoop profiles` (list profiles, `--format json` support) and `discoop profiles delete NAME`.
- **Guide for AI agents and TUI improvements (P30):**
  - New command `discoop agent-guide` (module `src/discoop/agent_guide.py`): clean unstyled text for AI with exact procedure `status` → `servers` → `channels` → `messages`, dynamically generated list of all commands from the Typer application, and an exit codes table directly from `ExitCode`. Link to `agent-guide` added to the `NOTE FOR AI AGENTS` section in `--help`.
  - TUI improvements (`discoop ui`):
    - Persistent interface state in `<config_dir>/tui-state.json` (module `tui/tuistate.py`): saving and restoring channel selection by servers, global and custom time windows, `safe`/`fast` mode, `Folder`/`Name` fields, threads toggle, and channel last export dates. State is saved only after the saved account state has been loaded (an earlier write would overwrite it with default values). Disk failure does not crash the TUI; a warning is logged. The last export date is not recorded on preview.
    - Threads toggle in the export form.
    - Modal dialogs for profile management: `P` saves the current selection, time window, and mode as a profile; `p` loads a saved profile. (`L` is "load channels for all servers".) Hand-edited profiles with bad value types are tolerated by the TUI.
    - Keyboard shortcut `o` opens the last export folder in the system file explorer (`os.startfile` / `xdg-open` / `open`). It is active after a completed export and not while a task is running.
    - Dimmed, right-aligned suffix for each channel in the tree: time since last activity (`now`, `5m`, `3h`, `2d`, `4mo`, `1y`, from `Channel.last_message_id`) and, for a channel exported from this account, the last export date (`exp 11-03`, with year if from another year). In narrow rows, the export date drops first, then activity; the channel name is never truncated. Suffixes refresh after export, on state reload, and every 60 s.
    - Display of completion percentage and estimated time remaining (ETA) during download via `progress.py`.
- **Optional diagnostic logging (P24, [ADR 0018](docs/decisions/0018-logging.md)):**
  - New module `src/discoop/logs.py` with functions `setup_logging`, `teardown_logging`, and `DiscoopFormatter`. Logging is disabled by default (no handler attached to logger `discoop`); when enabled, handlers attach exclusively to it (`propagate=False`).
  - Global CLI flags `--debug` (structured log to `stderr`) and `--log FILE` (append to UTF-8 file), working both before and after the subcommand (`_hoist_mode_flags`).
  - Support for environment variables `DISCOOP_DEBUG=1` and `DISCOOP_LOG=path` (flag takes precedence).
  - Strict security filter: never logs the `Authorization` token, signed attachment URLs (`?ex=&is=&hm=`), message texts, response bodies, usernames, or server/channel names (only numeric IDs).
  - Third-party loggers (`httpx`, `httpcore`, `websockets`) are silenced to `WARNING`.
  - Logging in `api.py` (method, path without query, allowed params, HTTP status, latency in ms, response size, 429 pauses, and network retries), `scrape.py` (message pages, counts, oldest/newest message IDs), and `attachments.py` (URL host only, status, bytes written).
  - Automatic disabling of the animated spinner when `--debug` is used. `discoop ui --debug` is rejected with code 8 and a hint (the UI controls the screen), whereas `discoop ui --log FILE` is allowed.
- **System diagnostics via `discoop doctor` command (P25):**
  - New command `discoop doctor` checking 6 key points: login (`login` via `GET /users/@me`), Discord API availability (`network`, distinguishes network error from invalid token; `skipped` when not logged in), export directory writability (`export_dir` from config or current directory via `os.access` on the nearest existing parent), free disk space via `disk_usage` (`disk_space`, FAIL below 100 MB), server cache age (`cache`), and tool version (`version`).
  - Output in plain mode formatted as `check<TAB>OK|FAIL<TAB>detail`, in human mode as a table (`check`, `status`, `detail`). Exit code according to the first failed check (`AUTH_REQUIRED` 2, `NETWORK` 7, otherwise `ERROR` 1), 0 on success.
- **Machine-readable listings and JSON format (P25):**
  - Flag `--format text|json` for commands `servers`, `channels`, `status`, and `config list`.
  - Helper method `Output.json(data)` for unified JSON output on `stdout`. Diagnostic messages (e.g. cache age) go to `stderr`.
  - `servers` returns a list of objects `[{"id": "...", "name": "...", "member_count": ...}]`.
  - `channels` returns a flat list `{id, name, type, type_name, category, position}` respecting the `--type` filter.
- **JSONL progress and ETA during message download (P25):**
  - Flag `--progress-json` for `discoop messages`: emits structured JSONL lines on `stderr` for events `channel_start`, `page`, `pause`, `channel_done`, `skipped`, `warning`.
  - Calculation of completion percentage (`~42%`) and estimated time remaining (ETA, e.g. `about 3 min left`) in the human mode spinner and in verbose text output (`messages -v`).
- **New helper modules and intelligent CLI behaviour (P25):**
  - `src/discoop/progress.py`: calculation of percentage and estimated time (`fraction_done`, `window_start_id`, `eta_seconds`, `format_eta`) based on Discord snowflake IDs.
  - `src/discoop/profiles.py`: management of named profiles in `<config_dir>/profiles.json` (`load`, `save`, `delete`, `names`) with atomic write and validation.
  - `src/discoop/tokens.py`: text token estimation `estimate_tokens` and formatting `format_tokens`.
  - `src/discoop/resolve.py`: automatic typo suggestions for server or channel names (`Did you mean: ...?`) via `difflib.get_close_matches` on `NotFoundError`.
- **Research probe script for threads and forums (`prototype/probe_threads.py`):**
  - Read-only probe script and section 4 in `prototype/README.md` to verify Discord API behaviour regarding threads and forums (`threads/search`, offsets, thread types, comparison of `last_message_id`).
- **Installation from GitHub (P22, [ADR 0015](docs/decisions/0015-public-repo-and-installation.md)):** `uv tool install git+https://github.com/filbam/Discoop` provides the `discoop` command without `uv run`. README includes instructions for Windows, Linux, and macOS (installation, update, uninstallation) and a Development section. Repo `filbam/Discoop` is public.
- **Export folder and name in TUI (P21, P23, [ADR 0016](docs/decisions/0016-default-export-folder-in-tui.md)):** form row `Path` is replaced by two separate rows `Folder` and `Name` (in that order, both empty by default, hidden when Target=preview).
  - Empty `Name`: `discord-export-<date and time>` in local time, e.g. `discord-export-2026-1104-0108` (`YYYY-MMDD-HHMM`). Name is locked on `F5`. Collision of automatic name in the same minute appends `-2`, `-3`.
  - Specified `Name` is always just a name, never a path: sanitized via `safe_name` (slashes and invalid characters replaced with `_`). Does not resolve collisions; repeated export into it continues. Zip gets `.zip` suffix (never `.zip.zip`).
  - Empty `Folder`: default folder `discoop` in the user's Documents (`platformdirs.user_documents_dir()`), identically across Windows, Linux, and macOS. Config `export-dir`, if set, takes precedence. Folder is created on first export.
  - Non-empty `Folder`: `~` expands to user home, absolute path is used as-is, relative path is located inside the default folder. The default folder is permanently changed in Settings (`F2`, `Export folder`); in the `Folder` field only for a single export.
  - Placeholders show the actual default folder (long path is truncated from the left to keep the end) and name. They refresh along with the CLI command row every 30 s. Paths in `--out`/`--zip` are absolute and use slashes. The log shows the actual path (`Saving to ...`).
  - CLI has not changed: `discoop messages --out/--zip` remains relative to the current directory or `export-dir`. Description of `export-dir` key mentions TUI default folder.
  - New `paths.documents_dir()` and `paths.default_export_dir()`, new `TailInput` in `widgets.py`.
- **Interactive terminal user interface (`discoop ui`, TUI) and shared service layer ([ADR 0013](docs/decisions/0013-tui-and-shared-service-layer.md)):**
  - **Command `discoop ui` and flag `--ui`:**
    - Full visual terminal environment built on Textual library for convenient interactive keyboard control (arrows, Enter, Space).
    - In `--plain` mode or outside an interactive terminal, exits with code 8 (`BAD_ARGS`). Bare `discoop` without arguments continues to print help.
    - Lazy import of the `Textual` library: regular CLI commands incur no TUI framework initialization overhead.
  - **Layout ([ADR 0014](docs/decisions/0014-tui-keyboard-one-tree.md)):**
    - Single tree (servers, categories, channels; all collapsed by default), Export panel on the right (selection list and form), log at the bottom, CLI command row, and Footer with key hints.
    - In a narrow window (< 95 columns), one panel is shown at a time.
    - Controlled primarily via keyboard (arrows, Space, Enter, Tab, `/` filter); mouse is supplementary. Key table is in ADR 0014.
    - Buttons for loading servers and channels individually or in bulk (`R`, `r`, `L`) with `safe` rate and instant cancel via Esc.
  - **Advanced export management and task scheduling:**
    - Setting global time window (`--from`/`--to`), download mode (`safe`/`fast`), and export target (folder or ZIP).
    - Ability to set an individual time window for a specific selected channel (per-channel custom window).
    - Automatic grouping of channels by matching time window: channels with the same window form a single task; with multiple tasks, exports are stored in subfolders (`target/01-7d/`, ...) or numbered archives (`target-01-7d.zip`).
    - Live CLI command line in the bottom bar of the TUI showing the exact equivalent command `discoop messages ...`.
    - Built-in preview of messages for the selected channel directly in the interface.
  - **Built-in Help (`F1` / `?`):**
    - Modal help with two tabs: TUI usage guide and full live `discoop --help` output including subcommands generated from the Typer application.
  - **Shared service layer (`src/discoop/service.py`):**
    - Unified orchestration of business logic (`list_servers`, `list_channels`, `load_all`, `run_messages`) for both CLI and TUI. No duplication in handling Discord API, cache, or export.
  - New package `src/discoop/tui/` (`app.py`, `state.py`, `bridge.py`, `modals.py`, `widgets.py`, `discoop.tcss`).
- **Two download modes (`safe` and `fast`):**
  - **`safe` mode (default):**
    - Mimics natural human behaviour and browser scrolling to reduce the risk of account suspension.
    - Pages messages in smaller batches (25 messages per request instead of 100).
    - Random interval (jitter) between 2.0 and 4.5 s between requests.
    - Longer "reading" pause of 8.0 to 15.0 s every 5 to 8 pages with a notification in progress bar and verbose output.
    - Random pause of 3.0 to 6.0 s when moving to the next channel.
    - Random pause of 1.0 to 3.0 s between downloading individual attachments from Discord CDN.
    - On `429 Rate Limit`, automatically waits `retry_after` and doubles intervals for the rest of the run.
  - **`fast` mode:**
    - Original fast mode: 100 messages per request, fixed interval from `delay` (default 1.0 s), without reading pauses and without waiting between files from CDN.
  - **New CLI flags for `discoop messages`:**
    - `--safe`: forces safe mode with random intervals.
    - `--fast`: forces fast mode.
    - `--delay SEC`: sets base request interval (in safe mode, scales random intervals).
  - **New configuration setting:**
    - `discoop config set mode safe|fast`: permanent change of the default mode.
  - The used mode (`safe` / `fast`) is recorded in `manifest.json` in the export (`query.mode`).
- **Implementation step 3: downloading attachments, export to folder and zip, manifest.**
  - **Export to folder and zip:** `discoop messages --out DIR` and `--zip FILE`.
    - Structure: `manifest.json`, `messages.md`, `messages.jsonl`, `channels/<channel>.md`, and `files/<channel>/<attachment_id>_<name>`.
    - Paths in `messages.md` and `messages.jsonl` are relative to the export directory (`files/...`), in `channels/*.md` relative to that file (`../files/...`). Images (`image/*`) are embedded directly in Markdown as `![name]`(`path`) `size`.
    - Repeated export to an existing folder or zip reuses already downloaded complete attachments (`present`) and does not re-download them.
    - Downloading occurs via temporary `.part` files, and `.zip` is built in a staging folder and replaces the older archive only upon full completion.
    - Protection against overwriting other data: non-empty folder or file that is not a discoop export (missing manifest with `"tool": "discoop"`) is rejected with code 8 before calling API.
  - **Downloading attachments from CDN:**
    - Downloading runs via a separate HTTP client **without token** (Discord CDN does not require authentication). `DiscordAPI` rejects calls outside API base.
    - Refreshing expired signatures (`ex` in the past or within 60 s) and URLs rejected by CDN (403, 404, 410) via `POST /attachments/refresh-urls` in batches of 50 at the rate configured in settings (`delay`).
    - A failed attachment (network error, failed URL refresh, redirect limit) does not abort the export; it is recorded in the manifest as `failed` and an error summary is printed to stderr.
    - Safe filenames for Windows, Linux, and macOS: truncated to 100 characters and 200 bytes, preserving extension, trimming trailing dots and spaces, prefixing `_` for reserved Windows names (`CON`, `NUL`, ...), deduplication, and safe channel directories (max 50 characters, `_<id>` on collision).
  - **New flags and formats:**
    - `--print`: prints messages to console in addition to export (with local paths to downloaded files); without it, only a summary is printed on export.
    - `--no-files`: export without downloading attachments (recorded in manifest as `skipped`).
    - `--max-file-size`: omit attachments larger than specified size in MB (default 50 MB, `0` = unlimited).
    - `--format md` and `--format jsonl` in console even with `--print`.
    - `discoop config set export-dir <folder>`: default folder for relative `--out`/`--zip` paths.
  - New modules `attachments.py`, `export.py`, tests `test_attachments.py`, `test_export.py` (223 tests total).
- `discoop messages`: super reactions are noted next to reaction count (`🔥5 (2 super)`), in JSON under `reactions[].super`.
- **Implementation step 2: `discoop messages`** prints channel messages to console.
  - **Selection:** `-c` name, ID, or pattern (`isc-*`), repeatable. Server via `-s` or `default-server`,
    bare channel ID does not require server.
  - **Time window:** `--from`/`--to` (date, datetime, `48h`/`7d`/`2w`, `now`, `--from all`), default 24 h.
    `--last N` returns N newest messages. Window boundaries convert to snowflakes, paging in batches of 100 via `before`.
  - **Formats:** `text` (token-efficient for agents, coloured in human mode) and `json`. Mentions, custom emoji,
    and timestamps are rewritten to readable text. Attachments are in output only as name, size, and URL.
  - `--max-messages` (default 5000 per channel, then warning and `truncated`) and `--include-system`.
  - **Errors:** `403` with code 50001/50013 → code 5, other `403` (anti-abuse, Cloudflare) → code 1, `404` → code 4,
    bad input → code 8 before calling API. With multiple channels, inaccessible channel is skipped with a warning.
  - New modules `snowflake.py`, `scrape.py`, `normalize.py`, `render/text.py`, `render/jsonout.py`.
  - 161 tests (90 new), Discord replaced in them by `httpx.MockTransport` with anonymized messages.
- ADR 0011: threads enabled by default, default window 24 h, default format in agent mode `text`
  (decisions 4 through 6 from design).
- ADR 0010: work is done by agents, the main Claude directs, checks, and commits. Rules in `CLAUDE.md`,
  "Working with agents" section.
- **Implementation step 1:** `discoop servers`, `discoop channels`, `discoop config`.
  - Lists are stored in local SQLite cache and refreshed via `--refresh`, on first use,
    or once automatically when a name is not found.
  - **Search by name:** first ID, then exact name, then case-,
    accent-, and emoji-insensitive match. Glob patterns ready for `messages`. Ambiguous name exits with code 3 and candidate list.
  - **`channels`:** tree by categories in Discord order, `--flat`, `--type`. In agent mode,
    tab-separated lines.
  - **`config`:** keys `default-server` (stores server ID) and `delay`.
  - **Login and logout** clear cache.
  - 71 tests.
- **First prototype:** Python package `discoop` (uv, Typer, Rich).
  - `discoop login`: QR code in terminal via remote auth gateway, or `--token` from hidden prompt/stdin.
    Optional anonymized `--trace`. In agent mode, login is rejected.
  - `discoop status` and `discoop logout`.
  - Modes `--agent`/`--human`:
    - help with note for AI agents,
    - errors `ERROR <CODE>` / `HINT` and stable exit codes.
  - Token is stored in OS keyring; on Linux without Secret Service, in a `0600` file.
  - REST client with pacing, retry on 429 and 5xx, and 401 → code 2.
  - Tests (42): crypto, full QR flow against fake gateway, secret-free trace, CLI, token store.
- `prototype/probe.py`: one-off verification of open API endpoints.
- ADR 0006–0009: Python, English in the tool, fallback `login --token`, login in agent mode.
- Discord web client data analysis: [docs/analyses/discord-analysis.md](docs/analyses/discord-analysis.md).
- `discoop` tool design: [docs/design.md](docs/design.md).
- Documentation structure:
  - rules in `CLAUDE.md`,
  - `CHANGELOG.md` and `README.md`,
  - requirements (`docs/requirements.md`) and journal (`docs/journal.md`),
  - decisions ADR 0001–0004 in `docs/decisions/`.
- `.gitignore` (Python, local settings, Discord exports).
- Requirements P13 (Windows, Linux, macOS) and P14 (QR login in terminal).
- Login analysis (QR remote auth, email/password, MFA, passkey): [docs/analyses/discord-login.md](docs/analyses/discord-login.md).
- ADR 0005: QR login in terminal without browser.

### Changed
- **The TUI login dialog shows hints and points captcha failures to browser login (2026-11-10, P32):**
  - `_guarded` and `_login_failed` in `LoginModal` (`src/discoop/tui/modals.py`) now show both `message` and `hint` (wrapping cleanly in `.dialog-error` via `discoop.tcss`) instead of dropping hints.
  - QR login failures with `CaptchaRequired` show `"Discord asked for a captcha, which cannot be solved in a terminal."` together with `"Press b to log in through a browser window instead."` and put focus on `#row-login-browser`.
  - When Discord rejects a token captured from the browser (`ExitCode.AUTH_REQUIRED`), the TUI shows the same message and hint as the CLI (`"Discord did not accept the token read from the browser window."` and `"Run \`discoop login --browser\` again. If it keeps failing, use \`discoop login --token\`."`) and stores nothing.
- **Login texts and plain-mode behaviour (2026-11-10, P32, P33, [ADR 0022](docs/decisions/0022-browser-login.md)):**
  - The captcha error of QR login is now a `CaptchaRequired` (a `DiscoopError`, exit code 1, same message: "Discord asked for a captcha, which cannot be solved in a terminal."). Its hint (`BROWSER_HINT`) recommends `discoop login --browser` first and `discoop login --token` as a last resort. Before, the hint only named `--token`. In the TUI, `LoginModal` catches `CaptchaRequired` and points to `b` (see above).
  - `TOKEN_HINT`, the hint of the other QR login failures, names both: "If QR login keeps failing, use `discoop login --browser` (a browser window where you log in yourself) or, as a last resort, `discoop login --token`." Before: "If QR login keeps failing, use `discoop login --token`."
  - `AUTH_HINT`, the hint of every exit code 2, now reads: "Run `discoop login` (or `discoop login --browser`). AI agents: tell the user a browser window will open in which they log in themselves, wait for their consent, then run `discoop login --browser`; never run `discoop login` or `login --token` yourself." Before: "Run `discoop login`. AI agents: ask the user to run it in their own terminal."
  - The plain-mode refusal of `login` and `login --token` has new texts, exit code 2 as before. Message: "Login needs the human user: QR login shows a code to scan with their phone, and a token must not pass through an AI." Hint: "Tell the user that a browser window will open in which they log in themselves; after they agree, run `discoop login --browser`. Or ask them to run `discoop login` in their own terminal." [ADR 0009](docs/decisions/0009-login-in-agent-mode.md) is amended by ADR 0022: `login --browser` is the one login allowed in plain mode.
  - The first line of the help of `login` (it is also the line in the command list of `agent-guide`), `GETTING STARTED`, the note for AI agents in `--help` and the help of `--token` name the three ways to log in (QR code, `--browser`, `--token` as the last resort). The note for AI agents no longer says to ask the user to run `discoop login`; it carries the rule of P33 (see Added).
  - `discoop agent-guide` and the skill: the exit code table, the workflow step 1, the rules and the recipe for exit code 2 no longer say "ask the user to run `discoop login`" alone; they say never to run `login` or `login --token`, and to ask for consent before `login --browser`. The CLI command `config set` help mentions that `browser-path` is stored as an absolute path.
  - Documentation: `docs/design.md` (sections 3, 4.1, 4.6, 4.7, 4.8, 6.1, 10 to 13 and 15), `README.md` and `docs/handover.md` describe the three ways to log in, the key `browser-path` and the rule for AI agents; the stale `auth.py` entry and the stale "log in once in a browser window" help draft are corrected.
- **Resilient export, code 9, and per-channel processing (2026-11-04, [ADR 0017](docs/decisions/0017-reliable-export-and-partial-success.md)):**
  - CLI returns `ExitCode.PARTIAL = 9` on a partial result (inaccessible channel 403 `NO_ACCESS` / 404 `NOT_FOUND` with multiple targets, failed attachment, or skipped thread). Code 0 remains reserved for complete success or intentional user filters (`--no-files`, `--max-file-size`).
  - Attachment downloading and URL refreshing from CDN in `ExportWriter` proceed continuously channel by channel, instead of in a single global batch at the end of the export.
  - In TUI, after an interruption or partial result, the automatically generated name is locked in the `Name` field so pressing `F5` again resumes the in-progress `<target>.partial`.
- **Forums and media channels as message targets (2026-11-04, [ADR 0019](docs/decisions/0019-threads.md)):**
  - Forum channels (type 15) and media channels (type 16) are full-fledged targets for `discoop messages` (downloading their threads). Removed "threads come in a later version" limitation. A forum combined with `--no-threads` is rejected with code 8.
- **Addendum (2026-11-04): forums and media channels can also be selected in TUI.** `SelectionState.is_selectable` accepts `FORUM_TYPES` in addition to `MESSAGE_TYPES` (categories remain non-selectable). When Threads = no and a forum is selected, the form displays a warning (`#threads-warning`) and starting with `F5` is rejected with a message before calling Discord, instead of failing with `BAD_ARGS` from the service (`forums_without_threads` in `tui/state.py`). The log for a channel with threads also indicates their count. Help corrected: voice and stage channels can be selected. Verified only with tests against fake Discord (`tests/test_tui_forums.py`).
- **ADR 0014 updated (2026-11-04):** section "Addendum 2026-11-04" with keys `P` (save profile), `p` (load profile), and `o` (open last export folder), and with channel line suffixes in the tree. The original decision and its status have not changed.
- **Test suite expansion:** number of automated tests grew from 511 (last recorded state, after round 1) to 870 (359 more; 642 tests were already in commit `3769158` before the round 2 brief, the rest is from round 2; new tests cover resilient export, threads, sync state, TUI, token splitting, profiles, and agent guide). All run offline against fake Discord (`httpx.MockTransport`). Partial verification on a real account from 2026-11-04 is in the first bullet of the "Added" section.
- **CLI cleanup and test expansion (2026-11-04):**
  - Unused code was removed from `src/discoop/cli.py` (`_export_target`, `_export`, `_message_targets`, `_progress`, `_unreadable`, `_local_time`).
  - Test suite expanded to 511 automated tests (85 new tests covering diagnostic logging, doctor, JSON formats, profiles, helper modules, and typo suggestions).
- **TUI redesigned according to [ADR 0014](docs/decisions/0014-tui-keyboard-one-tree.md) (2026-11-04)** based on user testing:
  - Layout: single tree instead of three columns, Export panel, log always at the bottom. Replaced original "Discord-inspired" layout from ADR 0013.
  - Appearance: `ansi-dark` theme (terminal colours), Ctrl+P toggles theme. CSS without hex colours, elements 1 line high (`compact=True`), without emojis or large buttons.
  - New `tui/widgets.py` (`ChoiceRow`, `InputRow`, `ActionRow`, `ConfirmRow`, `FormPanel`, `FilterInput`, `SelectedList`, `ChannelTree`, `TextView`, `display_name()`).
  - Help, Settings, Login, Preview, and TimeWindow dialogs share a uniform appearance. `TextView` renders only visible lines (0.1–0.4 s for 5000 messages vs 1.5–8.7 s with `Static`), mouse text selection is therefore disabled in Help and Preview.
  - Rules: cursor movement does not trigger Discord calls, only one network operation runs at a time, Esc terminates pauses immediately (including during `L`), selection changes neither cursor nor expanded state.
  - New: `X` clears entire selection, selection is cleared after changing login, `e` and saving a window on an unselected channel also selects it, Esc in tree clears active filter, Target=preview hides Attachments and Max MB, QR login replaces the form with the code (under 27 lines without border or Footer).
  - Run summary reports channels, messages, skipped, truncated, and attachment status.
  - 376 tests, new `tests/test_tui_modals.py`.
- **Renaming "agent mode" to "plain mode" (`--plain`, [ADR 0012](docs/decisions/0012-rename-agent-mode-to-plain.md)):**
  - Global flag `--plain` provides clean text output without colours, Rich tables, or effects, with errors and notifications on stderr and stable exit codes.
  - Help and documentation explicitly state that plain mode is ideal for AI agents and automated scripts (fewer tokens, simple parsing).
  - Flag `--agent` and environment variable `DISCOOP_AGENT` are preserved for backward compatibility (new variable is `DISCOOP_PLAIN`).
- Access analysis (sections 1 and 7) and design (section 9): `403` on a channel without `VIEW_CHANNEL` verified by user test on 2026-11-03. Exact code (`50001` or `50013`) is not shown in output.
- Design 4.5: `messages` behaviour after user testing (embeds without duplicate URL, reactions, trimmed text).
- Design: decisions 4 through 6 accepted (ADR 0011). Section 4.5 describes implemented `messages` and deviations; section 9 describes mapping `403`/`404` errors according to channel access analysis.
- Discord API error messages include the JSON error code (`… (code 50035)`).
- Design and journal: decision 9 (computing channel access) deferred with low priority.
- `CLAUDE.md`: current project state instead of "design, no code yet".
- Analyses updated with prototype results:
  - `discord-analysis.md`, section 15,
  - `discord-login.md`, section 7: real QR login without captcha.
- Design: points verified by [PROTOTYPE] are now [VERIFIED].
- Analysis moved from `docs/discord-analysis.md` to `docs/analyses/discord-analysis.md`.
- Design reworked for login and cross-platform OS support:
  - login via QR in terminal instead of Playwright,
  - data paths via `platformdirs`,
  - keyring with fallback for Linux,
  - new open decisions 7 and 8.
- CLAUDE.md and ADR 0003: warning about passkey dialog on `discord.com/login`.

### Fixed
- **Round 2 review (2026-11-04, before release):**
  - Export resume fingerprint ignored `threads` and `since_last`: an interrupted export with threads resumed even with `--no-threads` (and vice versa for `--since-last`). Now includes them.
  - `split_markdown` split even in the middle of a message containing a `# Heading` line. Now splits only on actual boundaries of messages and headings.
  - `--max-tokens` worked only with `--out`, rejecting `--zip`. Now works with both, and parts pass through staging into the export (a crash leaves no `parts/` in the target).
  - `--since-last` for a text channel with threads did not skip anything. Now skips the channel's own messages (nothing new), but continues reading its threads.
  - Disk space check no longer accesses private writer attributes and avoids reading the old zip repeatedly.
  - Modules `split`, `syncstate`, and `tui/tuistate` reported errors via Python `warnings` (`UserWarning` to terminal). Now logged, and `split` and `syncstate` additionally report via a `warning` event printed by the CLI. `profiles.load()` still issues a `UserWarning` on corrupted files for now.
  - TUI: startup race condition could overwrite `tui-state.json` with default values before the state was loaded. `format_activity` returned `0y ago`. Disk failure when saving state no longer crashes the TUI.
  - `service.run_messages` was a single function of about 420 lines, split into small functions without changing behaviour.
- **TUI (2026-11-04):**
  - Empty buttons (`height: 1` with tall border), complete tree rebuild on every selection (cursor jumped to the top), stuttering.
  - Categories were always expanded. A category with no selectable channels displayed `[✓]`. Enter on a category both expanded and selected it.
  - Navigating servers called the network, and concurrent workers bypassed safe rate.
  - Preview sent `--print` and `--no-files` without `--out`, which the service rejected. Saving preview overwrote the file.
  - API pauses could not be interrupted, "Load all" could not be stopped, `q` did not stop the run, `space` and `e` took effect regardless of focus.
  - An invalid token showed a green `@user`. Token verification blocked the UI thread, logout occurred without confirmation, token was saved prior to verification.
  - Config settings (`mode`, `delay`, `export-dir`) did not take effect in the TUI. Mode in Settings was free text. Enter in time window field did not save.
  - Message "finished successfully" even with skipped channels.
  - Preview and Help treated square brackets as markup, Help did not match keys, log was not visible without scrolling.
  - Variation selectors in names broke alignment (`display_name()`).
  - `WindowSpec.slug()`/`label()` on `from_=None` and zip path ending in a slash.
  - `filter_channels` matched numbers as substring of ID, now matches only full ID.
  - `TuiEvents` guessed arguments via `*args`; removed dead fallback copies of classes in `state.py` and `bridge.py`.
- **`discoop messages` output** after user test on 2026-11-03 (3 new regression tests, 164 total):
  - Embed does not repeat URL already shown in the message. A GIF sent as a bare URL had `[image]` with the same
    URL below the text. Only tag with title remains, embed without title is omitted. JSON preserves full embeds.
  - Leading and trailing empty lines in message text and rich embed descriptions are stripped, `\r\n` converted to `\n`.
    In human mode, there is always exactly one empty line between messages.
  - Rich embed without URL and title no longer has an extra space after `[embed]`.
