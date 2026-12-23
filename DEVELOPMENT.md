# Development guide

This guide covers local development and manual integration testing for letee. See the [README](https://github.com/julsemaan/letee/blob/main/README.md) for user-facing installation and usage instructions.

## Set up

Install [uv](https://docs.astral.sh/uv/getting-started/installation/), then run:

```sh
make dev-install
```

This creates `.venv` with the dev tools and links the working copy's `letee` and `agent-status` into `~/.local/bin`. uv won't overwrite an existing `letee` or `agent-status`, so remove an earlier install first with `sh install.sh --uninstall` or `pip uninstall letee agent-status`.

Dev dependencies live in the `dev` group in `pyproject.toml`. After changing dependencies, run `uv lock` and commit `uv.lock`. CI fails on a stale lock.

## Verify changes

Run the checks that match your change:

```sh
make test          # unit tests
make lint          # Ruff
make coverage      # branch coverage (85% minimum)
make build-check   # build distributions and validate metadata
make check         # all quality gates
```

Unit tests are safe to run next to a live letee: `tests/__init__.py` points `TMUX_TMPDIR`, the config dir and the agent-status dir at a throwaway directory. That only works when tests load as the `tests` package, so use `make test` or `python -m unittest` from the repo root, not `discover -s tests` without `-t .`.

## OSC 7501 discovery investigation

Historical gate: native Codex discovery was blocked on lifecycle validation.
The investigation below is retained as evidence, not a claim of accurate discovery.

The user subsequently explicitly approved an experimental opt-in implementation
with stale status and real Codex validation outstanding, superseding the original
lifecycle gate for this limited scope. `experimental_native_codex` now defaults to
true; explicit `false` still opts out. Native reports override plugin Codex only
on reporting panes; without a reliable empty-pane capability probe, clear
restores plugin fallback. Reports
can remain stale indefinitely, including across foreground replacement. There
are no fabricated timestamps, ownership heuristics, new services or polling
changes. Accurate lifecycle discovery still requires the validation below.

Implementation checks: `make test` passed 1307 tests and `make lint` passed using
`PATH=/tmp/letee-osc7501.W1NzHp/venv/bin:$PATH`. No host app, manual tmux run or
E2E test was used for implementation validation.

Tested tmux master revision `b2a01282069146476ceca974ff255437ff00865e`
from https://github.com/tmux/tmux, built with `sh autogen.sh`,
`./configure --prefix=<scratch>/install`, `make -j4`, and `make install`.
System tmux was not replaced. Every tmux invocation used an absolute scratch
socket with `-S`, scratch `TMUX_TMPDIR`, and no inherited `TMUX`.
The server started with `-f /dev/null`; its panes ran
`/bin/bash --noprofile --norc`, without OSC 133 integration.

Results from synthetic TUI reports, repeated in a fresh disposable server:

- `ESC ] 7501 ; app=codex:state=<state> ESC \\` exposes the name and state
  through `pane_program_name` and `pane_program_state` independently per pane.
- `working`, `blocked`, `idle`, `done`, and `error` round-trip correctly.
  `state=clear` empties both fields.
- A reporting command that exits without clearing leaves `codex|working`.
  A long-running Python reporter also leaves `codex|working` after SIGSTOP
  and SIGKILL, including after the shell regains the foreground.
- Starting an unrelated `sleep` afterward still exposes `codex|working`.
  Its foreground PGID differs from the shell PGID. The check used by
  `sessions._foreground_pgid` therefore cannot establish report ownership.
- `display-message -a` lists the populated state but omits it after clearing.
  It is not a capability probe for an empty pane.

To reproduce the stale-report case, run a foreground process in an isolated
pane that writes `\x1b]7501;app=codex:state=working\x1b\\`, then sleeps.
SIGKILL that process from outside the pane, query the two format fields,
and start an unrelated foreground job. Both queries still return the old
report. Always stop only the scratch server and verify the original host
sockets afterward. The host sockets `letee.inner` and `letee@v1` were unchanged.

A foreground-job existence check alone is insufficient. A future attempt
needs verified ownership of the reporting foreground job, including across
job replacement between polls, plus a capability check independent of field
contents. Codex was not installed in the validation environment, so ordinary
shared-daemon Codex and external-editor lifecycle behavior remain unverified.
Do not describe this prototype as accurate discovery until these gates pass.

Follow-up in the `osc7501-codex` worktree rebuilt the same pinned revision
under `/tmp/letee-osc7501.W1NzHp` and reproduced these results. An additional
check replaced the killed Python reporter with a nonreporting Python foreground
job. Both `pane_current_command=python3` and `codex|working` remained visible.
Checking the foreground command name therefore does not establish ownership
either. Saving a PID after observing a report cannot fix the first-sample case:
the report may already belong to a previous process. PID changes between later
polls can reject some stale reports, but cannot associate the initial report
with its writer. This does not rule out a future ownership mechanism.

Source inspection of this revision confirms that `input_program_status` stores
name, state and message on the pane, without a reporter PID or generation.
`input_osc_7501` receives terminal bytes, not writer identity. The `?` response
is a terminal-side capability handshake, not a discovery-side format probe.
Neither field presence nor foreground process existence passes the gate.

Decision: stop before native discovery implementation. No reliable ownership
check was established, and Codex remains unavailable for shared-daemon,
clean-exit and editor-handoff validation. Reopen after a mechanism can tie a
report to its live foreground owner even on the first poll and after replacement
between polls, then validate ordinary Codex. Do not replace that requirement
with a command-name heuristic or assume clean-exit clearing covers SIGKILL.

To reproduce same-command replacement, set `TMUX_BUILD` to the absolute scratch
build directory containing `install/bin/tmux` at the pinned revision above, then
run this self-contained check. It requires Python 3 and Bash, never launches
letee, and removes only its own disposable server and files.

```sh
TMUX_BUILD=/absolute/scratch python3 - <<'PY'
import os
from pathlib import Path
import signal
import subprocess
import tempfile
import time

host = Path(f"/tmp/tmux-{os.getuid()}")
def sockets():
    return sorted(p.name for p in host.iterdir()) if host.exists() else []

before = sockets()
tmux = Path(os.environ["TMUX_BUILD"]) / "install/bin/tmux"
assert tmux.is_absolute() and tmux.is_file(), tmux
with tempfile.TemporaryDirectory(prefix="letee-osc7501-") as directory:
    root = Path(directory)
    env = dict(os.environ, TMUX_TMPDIR=directory)
    env.pop("TMUX", None)
    command = [str(tmux), "-S", str(root / "sock")]
    def tm(*args):
        return subprocess.check_output(command + list(args), env=env, text=True).strip()
    def send(text):
        tm("send-keys", "-t", "smoke:0.0", text, "Enter")
        time.sleep(0.5)
    def fields():
        return tm("display-message", "-p", "-t", "smoke:0.0",
                  "#{pane_current_command}|#{pane_program_name}|#{pane_program_state}")

    reporter = root / "report.py"
    reporter.write_text(
        "import os, time\n"
        "print('\\x1b]7501;app=codex:state=working\\x1b\\\\', end='', flush=True)\n"
        f"open({str(root / 'pid')!r}, 'w').write(str(os.getpid()))\n"
        "time.sleep(300)\n"
    )
    try:
        tm("-f", "/dev/null", "new-session", "-d", "-s", "smoke",
           "/bin/bash --noprofile --norc")
        send(f"python3 {reporter}")
        original = fields()
        assert original.endswith("|codex|working"), original
        os.kill(int((root / "pid").read_text()), signal.SIGKILL)
        time.sleep(0.5)
        send("python3 -c 'import time; time.sleep(300)'")
        replacement = fields()
        assert replacement == original, (original, replacement)
        print("Same-command replacement retains stale report:", replacement)
    finally:
        subprocess.run(command + ["kill-server"], env=env, check=False)
        assert sockets() == before, "Host socket listing changed"
        print("Host socket listing unchanged")
PY
```

A scratch-installed uv allowed the earlier `make test` to pass all 1302 tests
and `make lint` to pass. No E2E tests ran.

## Install script

`install.sh` pins uv in `UV_VERSION`. To bump it, pick a release from [uv's releases](https://github.com/astral-sh/uv/releases) (0.8.5 or newer) and update the variable, plus the `setup-uv` `version` pins in `.github/workflows/`. CI's `installer` job runs shellcheck and install, upgrade, source replacement and uninstall checks on Linux and macOS.

`sh install.sh --branch NAME` downloads the explicit remote branch archive, then runs its `tools/fetch_tmux.py` using managed Python and `uv run --no-project`. This stages and verifies bundled tmux without creating a development environment or applying the checkout's lockfile, including under `UV_LOCKED=1`. Preparation must succeed before uv replaces the installed tool. The non-editable install copies package files before the temporary source and cache are deleted.

Every install uses `uv tool install --force` so same-version branch updates and switching back to PyPI replace the previous contents. Without `--branch`, `LETEE_VERSION` still pins a published release. Existing command ownership checks apply to both modes. uv's forced replacement is not transactional. A package-build or dependency-download failure during replacement can leave the commands unavailable; rerun the installer to repair the installation.

Run `shellcheck install.sh`, `make test` and `make lint` after installer changes. Unit tests fake external commands. CI uses real uv with controlled branch archives to check published-to-source, same-version source updates and return-to-release behavior, including installed bundle contents and permissions after cleanup.

To smoke-test locally, use a container, never the host:

```sh
docker run --rm -v "$PWD:/src:ro" debian:stable-slim sh -c 'apt-get update -qq && apt-get install -yqq curl ca-certificates >/dev/null && sh /src/install.sh && ~/.local/bin/letee version && sh /src/install.sh --uninstall'
```

## Vendored tmux

We bundle tmux `next-3.9`, build `20261212-264e7494`, from [tmux-builds preview](https://github.com/tmux/tmux-builds/releases/tag/preview). The four platform archives and `LICENSES.tar.gz` are committed under `release-assets/` so builds do not depend on the rolling upstream release. `make fetch-tmux` verifies their pinned hashes and stages them locally into the ignored `letee/_vendor/tmux/`. Missing or invalid archives fail without downloads or changes to source archives.

To update manually, replace all five archives, update the build and SHA-256 pins in `tools/fetch_tmux.py`, adjust the `.gitignore` allowlist, and update the tmux build text in `.github/workflows/build-publish.yaml` together. Remove the previous platform archives from Git. Keep the release attachment paths unchanged.

Validate with:

```sh
sha256sum release-assets/*20261212* release-assets/LICENSES.tar.gz
make fetch-tmux
make test
make lint
make coverage
uv run python -m ruff check tools/fetch_tmux.py
```

Use the new build identifier in the checksum command after an update. Run `make build-check` in CI or an isolated build container. Its binary version check invokes tmux without an explicit socket, so do not run it unchanged on the host. The wheel and sdist must contain the extracted bundle, not the raw archives.

## Vendored tmux-resurrect

`letee/_vendor/tmux_resurrect/` is a copy of [tmux-resurrect](https://github.com/tmux-plugins/tmux-resurrect) at the commit in its `PROVENANCE` file, plus the patches listed there. Re-apply those patches after every update. It holds only `scripts/`, `strategies/`, `save_command_strategies/` and `LICENSE.md`; letee runs the scripts by path and never loads `resurrect.tmux`. To update it, check out the new commit in a scratch directory, replace those four entries with `cp -a` so the executable bits survive, update `PROVENANCE`, and run `make test build-check`. `tools/check_dist.py` fails if a script is missing or loses its executable bit in the wheel or sdist.

## Session coordination

`letee.operations` owns server-scoped session transactions. CLI commands and sidebar workers submit intent there rather than acquire `sessions_lock` themselves. Reload tracking, validate automatic work, prepare attachments, and publish launches within one transaction. Never nest lock acquisitions or wait for a transaction on the curses thread. Status synchronization and startup-marker cleanup run in workers too.

The coordination rules are:

- Intentional kill, removal, and rename invalidate queued restoration. Automatic work rechecks persisted launch identity, per-target revision, and tracking under the lock. Renaming A to B and back to A still invalidates previously queued work for A. Explicit navigation may select an intentionally removed target again.
- Every attachment launch gets a new persisted identity, even for the same target. Delayed overlays, status samples, and startup cleanup cannot modify a newer launch.
- A completion releases only its own pending request, even if its launch is obsolete. Obsolete results cannot update current UI state or clear newer pending work.
- Attachment startup retains its deadline and discovery-freshness checks. A cached discovery sample cannot confirm a newly launched attachment. `_awaiting_discovery` remains necessary because pane respawn confirms launch, not session creation.
- Killing the active session retains the expected-pane-death handshake. Successful kill or rename persists tracking even if subsequent pane updates fail.

Keep regression scenarios for queued restoration versus kill/remove/rename, same-target relaunch versus delayed results, slow preparation, slot lookup under the lock, and CLI create remaining untracked. Run `make test`, not host E2E tests.

The coordination migration stays in this PR because extracting the partially migrated callers would leave restoration safeguards incomplete. A future prerequisite extraction should move operations, persistence, and all CLI/sidebar callers together, with the coordination regressions; leave automatic restoration and discovery-specific policy in the feature PR. Do not consolidate CLI and sidebar startup paths without proving their deadline and freshness behavior equivalent.

## End-to-end tests

WARNING: These tests are not working (yet). Only use `make test` for now.

End-to-end tests interact with tmux and must run in Docker:

```sh
make test-e2e-docker
```

Do not invoke `pytest` directly or run end-to-end tests against host tmux. Docker is required; do not replace the Docker guard with mocks or host-side workarounds.

## Manual SSH latency testing

Use `tools/ssh_latency_proxy.py` to test letee against a slow SSH connection without root access or global network shaping. Add a separate alias so normal host connections remain unaffected:

```sshconfig
Host dev-slow
    HostName dev.example.com
    User me
    ProxyCommand python3 /absolute/path/tools/ssh_latency_proxy.py --delay-ms 300 %h %p
```

Configure letee to use the delayed alias:

```toml
hosts = ["dev-slow"]
persistent_ssh = false
```

`--delay-ms` adds one-way delay, so `300ms` approximates `600ms` RTT. `--delay-ms 1500` is slow enough that discovery only connects once its timeouts escalate; watch `timeout_factor` in `discovery.request_starting` diagnostics. Set `persistent_ssh = false` so letee's OpenSSH multiplexing does not bypass the proxy after the first connection. Run a direct smoke test with:

```sh
ssh dev-slow
```

### Reconnecting SSH sessions

Use a separate alias and marker file to disconnect active `ProxyCommand` connections. While the marker exists, new proxy connections fail too. This does not produce TCP `connection refused`: the proxy exits before connecting, so OpenSSH reports that the remote connection closed during key exchange.

```sshconfig
Host dev-reconnect
    HostName dev.example.com
    User me
    ProxyCommand python3 /absolute/path/tools/ssh_latency_proxy.py --disconnect-while-file /tmp/letee-dev-reconnect.outage %h %p
```

Configure letee to use the alias with persistent SSH enabled:

```toml
hosts = ["dev-reconnect"]
persistent_ssh = true
```

Start letee, then run this loop in another terminal:

```sh
outage=/tmp/letee-dev-reconnect.outage
rm -f "$outage"
for cycle in 1 2 3 4 5; do
    touch "$outage"
    sleep 3
    rm -f "$outage"
    sleep 8
done
```

The right pane should reconnect after each cycle without another sidebar click.

### Pausing SSH traffic

Use `--timeout-while-file` to pause forwarding in both directions without closing the SSH connection. Removing the marker resumes forwarding if SSH has not given up.

```sshconfig
Host dev-timeout
    HostName dev.example.com
    User me
    ProxyCommand python3 /absolute/path/tools/ssh_latency_proxy.py --timeout-while-file /tmp/letee-dev-timeout.outage %h %p
```

You can combine both modes in one `ProxyCommand`. Use separate marker files. The disconnect marker takes precedence: it rejects a new connection at startup and closes an active connection even while the timeout marker exists.

```sshconfig
Host dev-reconnect-timeout
    HostName dev.example.com
    User me
    ProxyCommand python3 /absolute/path/tools/ssh_latency_proxy.py --disconnect-while-file /tmp/letee-dev-disconnect.outage --timeout-while-file /tmp/letee-dev-timeout.outage %h %p
```

## Diagnostic coverage

Enable and collect logs as described in [usage](docs/usage.md#debug-logging). Events describe decisions, not terminal contents. Pair short IDs with `run_id` and `server`. `event_id` identifies a record; `operation_id`/`parent_operation_id` describe nested work. Run-qualified `error_id` values link repeated observations of an exception object, including each entry in `causes`, even through `raise ... from None`. UTC timestamps help compare processes; monotonic timestamps and durations describe local ordering. File order is not a cross-process causal order.

### Mechanism, event and test inventory

These are representative unit checks, not proof that every branch emits an event. Test names below are methods in `tests/test_<module>.py`. Operation names appear on `operation_start`/`operation_end`, with duration and outcome on completion.

| Mechanism | Events or operation names | Representative test |
| --- | --- | --- |
| Sink lifecycle and exception chains | `error`, `operation_start`/`operation_end`; sink warnings go to stderr | diagnostics: `test_error_chain_ids_link_translation_without_messages_or_source`, `test_serialization_flush_and_close_failures_are_safe`, `test_setup_failures_close_descriptor_and_warn_without_details`, `test_recording_and_error_capture_failures_never_replace_application_error` |
| Queue bounds and unexpected threads | `dropped_records` on subsequent records; `error` with `operation="thread"`, followed by the original thread hook | diagnostics: `test_slow_sink_bounds_flush_shutdown_and_queue_growth`, `test_unexpected_thread_capture_delegates_to_original_hook`, `test_warning_failure_does_not_escape` |
| Config, names and persisted sessions | `error` with reason/handling; `config.sessions_missing` | config: `test_validation_branches_report_specific_safe_exit_reasons`, `test_timing_numeric_overflow_logs_safe_fallback_and_exit`, `test_filesystem_failures_are_logged_and_reraised_unchanged`, `test_invalid_favorite_reports_safe_line_number`; names: `test_rejections_report_only_safe_reason_codes` |
| Bundled tmux selection and invocation | `tmux.command`, `tmux.bundle_fallback`, `error` for timeout, execution or unchecked nonzero status | tmux: `test_platform_fallbacks_report_safe_reasons`, `test_subprocess_failures_preserve_behavior_and_report_decisions`, `test_unchecked_nonzero_status_is_returned_and_reported` |
| CLI errors and server probes | `cli.server_tmux`/`cli.legacy_tmux`, `error` with `operation="cli"` or probe name; CLI flushes before returning or propagating | main: `test_cli_reported_errors_flush_diagnostics_without_private_exception_payloads`, `test_cli_propagation_flushes_and_retains_original_exception_privately`, `test_server_probe_and_legacy_cleanup_exceptions_are_private_fallbacks` |
| SSH agent, authentication and grouping | `sessions.agent_*`, `sessions.authentication`, `sessions.ssh_config`, `sessions.group_hosts`, `sessions.probe_hosts`, `ssh_preparation*` | sessions: `test_agent_directory_and_lock_failures_capture_fallback`, `test_lock_acquisition_failure_closes_open_file_and_keeps_fallback_observable`, `test_agent_start_failure_still_probes_for_concurrent_agent`, `test_parallel_authentication_retains_action_context`; cockpit: `test_authentication_group_probe_and_retry_have_distinct_origins` |
| Session mutation and local fallbacks | `sessions.command`, `sessions.create`/`kill`/`rename`/`kill_agent`, `sessions.overlay_*`, `error` with stage | sessions: `test_remaining_local_handlers_capture_only_safe_error_metadata`, `test_pane_parse_failures_are_observable`, `test_unlock_failure_preserves_error_and_closes_lock` |
| Remote tmux resolution | `sessions.remote_tmux` with outcome `cached`, `resolved`, `missing` or `unreachable`; never the remote path or output | inner_tmux: `test_miss_resolves_through_login_shell_and_caches`, `test_missing_letee_raises_install_hint_and_caches_nothing` |
| Remote install from the missing screen | `remote_install.install` with outcome `installed` or `failed` and `returncode`; never installer output or remote paths | remote_install: `test_install_records_outcome` |
| Remote agent termination and overlay | `sessions.kill_agent.remote` stage/category/query/signal counts; `sessions.overlay_source.remote` ignored status | sessions: `test_remote_helper_failures_preserve_messages_and_emit_safe_stage_counts`, `test_remote_failures_log_metadata_without_sensitive_error_text`, `test_remote_overlay_reports_ignored_failure_and_preserves_create_status` |
| Discovery parsing and bounded reads | `discovery.panes_parsed`, `discovery.agents_parsed`, `discovery.local_agents_read`, `discovery.source_result`, `discovery.output_read` | discovery: `test_invalid_timestamps_are_counted_without_values`, `test_local_read_error_has_safe_frames`, `test_remote_reader_emits_bounded_failure_summary`, `test_remote_metadata_is_allowlisted_and_capped`, `test_diagnostic_trailers_do_not_reduce_original_payload_budget`, `test_remote_reader_status_distinguishes_missing_python_and_failure` |
| Discovery requests, retry and cleanup | `discovery.request_*`, `discovery.scheduled`/`rescheduled`, `discovery.poll_state`; operations `discovery.master_check`/`process_cleanup` | discovery: `test_precheck_failure_and_cancellation_finish_attempt_with_context`, `test_tempfile_failure_finishes_attempt_and_closes_first_file`, `test_cleanup_failure_propagates_under_request_context`, `test_idle_state_changes_and_heartbeat_are_not_per_tick` |
| Status worker and stale-result rejection | `status_requested`, `status_worker_*`, `status_result`, `status_refresh_requested`/`status_discard_requested`; request/sample/snapshot IDs and generation | sidebar: `test_status_unexpected_future_failure_is_correlated_and_propagated`, `test_failed_status_submission_preserves_snapshot_and_request_trace`, `test_status_sample_trace_accepts_and_discards_without_changing_snapshot` |
| Keyboard/mouse to asynchronous effects | `input_received`, mouse decisions, `effect_requested`/`submitted`/`worker_*`/`result`/`applied`/`error`; input/action IDs | sidebar: `test_mouse_press_trace_correlates_receive_map_submit_and_completion`, `test_queued_navigation_actions_keep_distinct_ids`, `test_action_context_reaches_cockpit_switch` |
| Entries, rendering and idle progress | `entries_built`, `sidebar_entry_draw`, `sidebar_render`, `sidebar_heartbeat`; nested operations `sidebar_draw`/`sidebar_refresh`; entry/render IDs | sidebar: `test_accepted_status_links_discovery_requests_to_visible_entries`, `test_draw_and_refresh_failures_retry_with_inherited_render_correlation`, `test_unchanged_render_is_deduplicated_but_heartbeat_repeats` |
| Layout repair and terminal fallbacks | `layout_*`, `error` with handling/operation | cockpit: `test_layout_parse_and_tty_failures_are_ignored_privately`, `test_layout_signal_failures_abort_repair_privately`; sidebar: `test_layout_repair_handled_and_unexpected_failures_are_diagnosed`, `test_fallback_handlers_capture_types_without_exception_text` |
| Automatic recovery and effect failures | `restoration_requested`/`deferred`/`backoff`/`result`/`reset`, `effect_*`, correlated `error` | sidebar: `test_background_recovery_without_input_links_failure_backoff_and_retry`, `test_effect_worker_failure_preserves_context_through_collection`, `test_restoration_wrapped_timeout_records_cause_and_overlay_fallback`, `test_restoration_deferral_heartbeat_and_launch_reset_do_not_change_retry_equality` |
| Right-pane switch and attachment lifetime | `switch_*`, `attachment_requested`/`started`/`exited`; switch/attachment IDs, pane PID as exit generation | cockpit: `test_attachment_lifecycle_uses_unique_identity_and_omits_shell_command`, `test_pane_death_diagnostics_capture_identity_before_native_recovery`; main: `test_attachment_exit_callback_records_captured_state_without_tmux_queries` |

Discovery request IDs do not affect snapshot equality, checked by `test_snapshot_correlation_does_not_affect_equality` and `test_repeated_identical_results_do_not_change_with_new_request_ids`. Status and discovery request IDs identify different layers. `status_worker_completed` and `status_result` carry a `discovery_requests` map keyed by `local` and remote host, with `None` for pending sources. Accepted request/sample/snapshot IDs continue into `entries_built`, render events and `sidebar_entry_draw`. Draw and refresh errors inherit that trace plus entry/render IDs; refresh is a child of the draw operation. Do not infer complete parent-operation propagation across every worker.

### Measuring remote switching

Use opt-in local debug logging. Match `switch_requested` to the input and
`switch_completed` by switch ID. A physical `attachment_id` survives a swap.
The persisted `launch_id` changes on each navigation. Match `cache_promoted`
to `attachment_verify_start`, `attachment_input_ready` and
`attachment_paste_ready` by launch and attachment. Promotion means the tmux
queue committed, not that the terminal painted. Check `cache_miss`,
`cache_parked`, `cache_evicted`, `attachment_control`, verification failures,
timeouts and `attachment_paste_failed` separately.

Check `attachment_child_exit` before counting a fast sample. It records SSH's
exit status before cleanup, even when the tmux `attachment_exited` hook cannot
attribute a dead process. The historical status-1 exit followed first output
by 197 ms but had no PID or attachment ID. The trace cannot establish its cause.

### Benchmark procedure

Use user-collected measurements or an approved isolated environment. Never
launch the app against developer sockets. Collect at least 30 successful
samples per scenario: first visit, warm return, eviction miss, same and
different hosts, paste on/off and persistence off. Report failures separately
from p50 and p95. Measure actual repaint using a visible destination marker,
input response with a harmless echo, and first successful paste independently.
On a hit, check that the pane and SSH PID survive and no interactive SSH,
login shell, overlay upload or new tmux client starts.

Repeat with 10, 25, 50 and 100 warm clients, quiet and busy, including 50
across 20 hosts. Raise the limits for the test. Record memory, CPU, processes,
FDs, PTYs, SSH channels, traffic and cleanup after eviction, idle expiry,
detach and quit. Include discovery traffic: the active host polls every
0.5 seconds and healthy inactive hosts every 10 seconds. Expect one control
channel per cockpit and master in addition to the interactive channels.

### One-shot attachment diagnostics

`clipboard.setup` records total bridge setup time. Its child operations separate
`daemon`, `identity`, `remote_prepare`, `daemon_wait`, `control_path`, and `forward`
costs under the `clipboard.` prefix. `daemon` measures spawning, while
`daemon_wait` measures readiness time left after remote preparation runs in
parallel with Node startup. `clipboard.forward_cancel` measures cleanup separately.
Setup ends before the interactive attachment starts; fallback has outcome
`fallback`, rather than counting as successful image-paste setup.

Within each attachment's `run_id`, subtract the `monotonic_ns` of
`attachment_start` from `attachment_first_output` for setup plus relay startup.
Subtract `attachment_relay_start` instead to exclude bridge setup. These events
measure first SSH output, not a fully rendered screen or the earlier sidebar
input. Compare median and slowest warm samples. Logs contain no clipboard
contents, tokens, or attachment commands.

The installed console script routes preparation through `letee.entrypoint` and
stdlib-only `letee.paste_paths`, without loading the full CLI. Refresh the console
script after changing its entry point, using `uv sync` for development installs.
Update the remote installation too to get this import reduction; older compatible
remotes still handle the unchanged preparation command through their full CLI.

### Exception audit and limits

`test_background_remote_recovery_reaches_screen_without_input_or_switching_active_local` follows an unavailable remote through recovery, accepted sampling and drawing while a local session remains active. `test_expected_exit_and_future_cancellation_are_not_failed_operations` and `test_successful_help_exit_is_not_reported_as_failure` distinguish normal exits and cancellation from failures. Remote discovery trailers use a separate 512-byte allowance, so diagnostic metadata does not reduce the existing 1 MiB payload limit.

No `suppress` remains in `letee/*.py`. Handlers report errors directly or through enclosing operations, aggregate parser rejections/read failures, or annotate cleanup decisions such as `term_wait_timed_out`, `term_group_missing` and `kill_group_missing`. The embedded remote reader reports counts, not per-file exceptions. Both remote kill-helper handlers now emit allowlisted stage/category and query/signal counts; missing or invalid metadata is reported separately. Unexpected thread exceptions are captured when the default logger is enabled, then delegated to the previous `threading.excepthook`.

Additional audit checks cover synchronous discovery timeouts, master-check exceptions and missing process groups in `test_synchronous_timeouts_return_unavailable_with_correlated_safe_events`, `test_master_check_exceptions_log_safe_inconclusive_fallback` and `test_term_missing_group_is_ignored_and_cleanup_still_reaps`. Logger cleanup and expected queue waits are checked by `test_startup_cleanup_failure_warns_once_and_leaves_logging_disabled`, `test_writer_empty_queue_wait_is_expected_and_does_not_warn` and `test_exception_reference_eviction_is_bounded_and_close_releases_references`.

The inventory groups handler boundaries rather than listing every rendering or navigation branch. Tests exercise a reduced queue limit and drain timeout, not the production constants. Attachment tests validate generated hooks, generation guards, diagnostic-only failures and callback parsing, not live tmux hook delivery during rapid respawns. There is no stable automated end-to-end reconnect/diagnostics proof; use the manual SSH scenarios above.

The append-only sink has a 4096-item queue. Enqueue never waits for capacity: excess records are dropped and later accepted records include the cumulative `dropped_records` count. `flush()` and shutdown each wait at most one second for draining or joining; a full queue can return immediately. A blocked writer can outlive shutdown as a daemon. Sink failures and capacity/time limits share one stderr warning per logger, so later failures may be silent; a failed warning is swallowed to avoid recursion. There is no rotation, total file-size bound or cross-process ordering guarantee. Crashes, dropped records and sink failures can lose events; flush is not an fsync guarantee. Initialization failure disables that logger until its configuration changes or the process restarts.

Error capture retains at most 64 exception-object references for ID reuse, cleared on close; an evicted object can receive a new ID. Each record limits chains to eight exceptions and the last 24 frames per exception, using basenames without messages, source text or locals. These bounds do not limit arbitrary event fields or bytes retained by an individual exception.

## Preparing a release

Use GitHub UI to create release PR:

1. Open **Actions → Prepare release**.
2. Select `main` as workflow branch and click **Run workflow**.
3. Leave **Version** blank for next patch version, or enter explicit `MAJOR.MINOR.PATCH` version.
4. Click **Run workflow**.

Workflow creates `release/v<version>`, commits `pyproject.toml` and `letee/__init__.py`, pushes branch, and opens PR to `main`.

Enable **Settings → Actions → General → Allow GitHub Actions to create and approve pull requests** so workflow can open PRs with built-in `GITHUB_TOKEN`.

Merging release PR starts build, PyPI publication, and GitHub release automatically.
