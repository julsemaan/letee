# Agent discovery

Letee finds coding agents through JSON status files written by the `agent-status` plugin. Native Codex discovery is enabled by default where supported and does not need the plugin. Install the plugin for other agents and unsupported servers, local or remote.

## Experimental native Codex

Native OSC 7501 discovery is enabled by default. Opt out with this letee config:

```toml
experimental_native_codex = false
```

This requires experimental tmux on the local or remote reporting server, tested
at pinned master revision `b2a01282069146476ceca974ff255437ff00865e`, and Codex
emitting OSC 7501. Native entries work without remote Python or an agent-status
directory. The default plugin path is unchanged for other agents and servers.

Native `working`, `blocked`, `idle`, `done`, and `error` map to `working`,
`input-required`, `idle`, `idle`, and `failed`. Unknown states remain
unknown. Entries use stable pane identity and have no fabricated timestamps,
so no native working-duration estimate is available.

Warning: tmux can retain status indefinitely after exit, suspension, SIGKILL,
and replacement by an unrelated foreground process. This experiment does not
establish reporter ownership. Real Codex lifecycle validation, including shared
daemon, clean exit and editor handoff, is still outstanding.
The kill action targets the current foreground job in the pane. Check the pane
first: killing a stale native entry can terminate an unrelated replacement job.

Only panes actually reporting Codex override duplicate plugin Codex entries.
Empty fields cannot establish tmux support. Clearing the native report removes
the native entry and restores plugin fallback, even if that plugin status is
old. Unsupported servers always retain plugin fallback. No polling interval or
background service changes are involved.

## Install the plugin

Run this on each machine where letee is installed:

```sh
letee agents install
```

It installs the plugin into each supported agent on PATH (Claude Code, Codex, Pi, and OpenCode), prints one line per agent, and is safe to re-run. Then restart your agents. In Codex, open `/hooks` and trust the agent-status hooks.

The Claude Code and Codex hooks run on the Python behind the `agent-status` command, which the letee install script provides. Without that command on PATH, they need `python3` 3.10 or newer instead.

### Manual install

Use these commands if letee isn't installed on the machine.

#### Claude Code

```sh
claude plugin marketplace add julsemaan/agent-status
claude plugin install agent-status@agent-status
```

Restart Claude Code.

Claude sessions embedded through the Agent SDK, such as pi's claude-bridge, don't show as separate agents, because the app embedding them already reports for that pane. If you installed the plugin before agent-status 0.1.36, update it with `claude plugin update agent-status@agent-status`.

#### Codex

```sh
codex plugin marketplace add julsemaan/agent-status
codex plugin add agent-status@agent-status
```

Start Codex, open `/hooks`, trust the hooks, and send a prompt. Codex asks again when an upgrade changes the hook command.

#### Pi

```sh
pi install npm:agent-status-pi
```

Run `/reload` or restart pi.

#### OpenCode

Add this to `~/.config/opencode/opencode.json`, then restart OpenCode:

```json
{
  "$schema": "https://opencode.ai/config.json",
  "plugin": ["agent-status-opencode"]
}
```

## How discovery works

Letee reads status files from these locations, in order:

1. `$AGENT_STATUS_DIR`
2. `$XDG_STATE_HOME/agent-status`
3. `~/.local/state/agent-status`

It accepts running agents updated within 60 seconds and matches each record to its exact tmux socket and pane ID. Only agents inside tracked sessions appear. Press `C-s a` to open the Agents view.

When several agents report the same pane, such as subagents running inside a parent agent, letee shows the one that started first. This needs the agent-status plugins from the release that adds `runtime.started_at`, so update the plugins you already have installed.

For agent states, ordering, alerts, exact-pane navigation, and termination, see the [agent reference](https://github.com/julsemaan/letee/blob/main/docs/agents.md).
