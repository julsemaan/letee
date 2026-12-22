# Agent integrations

## Requirement

Letee discovers coding agents by reading JSON status files written by the `agent-status` plugin. The plugin is required except for experimental native Codex discovery, which is enabled by default where supported. Install it in every other coding agent you want letee to discover, local or remote.

The Claude Code and Codex plugin hooks run on the Python behind the `agent-status` command, which the letee install script provides. Without that command on PATH, they need `python3` 3.10 or newer.

For a concise setup and discovery checklist, see the local [agent discovery guide](https://github.com/julsemaan/letee/blob/main/docs/agent-discovery.md). The rest of this file documents how discovered agents are displayed and controlled.

## Experimental native Codex

Native OSC 7501 discovery is enabled by default. Set
`experimental_native_codex = false` in letee's TOML config to opt out.
This requires an experimental tmux build on each reporting machine, tested at revision
`b2a01282069146476ceca974ff255437ff00865e`, and a Codex that emits OSC 7501.
It does not require Python or the plugin for native entries.

Reports can remain stale indefinitely after exit, suspension, forced termination,
or replacement by another foreground process. Real Codex shared-daemon,
clean-exit and editor-handoff lifecycle behavior remains unverified.
Native entries have no timestamps or working-duration estimate.
The kill action targets the pane's current foreground job, not a verified Codex
process. Check the pane before killing a native entry: a stale entry may refer
to an unrelated replacement job.

Native reports override plugin Codex only in the reporting pane. Other agents
and unsupported servers retain plugin discovery. There is no reliable empty-pane
capability probe, so clearing a report restores plugin fallback, which may show
old plugin status. Unknown native states display as unknown, not idle.
See [agent discovery](agent-discovery.md#experimental-native-codex) for mappings.

## Set up a supported agent

On each machine with letee installed, run:

```sh
letee agents install
```

It installs the plugin into every supported agent on PATH and is safe to re-run. Restart your agents afterwards. The sections below cover what each agent needs and the manual commands for machines without letee.

### Claude Code

```sh
claude plugin marketplace add julsemaan/agent-status
claude plugin install agent-status@agent-status
```

Start or restart Claude Code. The plugin uses hooks only. It does not add model tools or an MCP server. It emits 20-second heartbeats while the session runs.

### Codex

```sh
codex plugin marketplace add julsemaan/agent-status
codex plugin add agent-status@agent-status
```

Start Codex in a repository, open `/hooks`, and trust the agent-status hooks. Codex asks again when an upgrade changes the hook command. The first prompt starts a detached sidecar that emits 20-second heartbeats.

### Pi

```sh
pi install npm:agent-status-pi
```

Run `/reload` or restart pi.

### OpenCode

Add the agent-status plugin to `~/.config/opencode/opencode.json`:

```json
{
  "$schema": "https://opencode.ai/config.json",
  "plugin": ["agent-status-opencode"]
}
```

Start or restart OpenCode. OpenCode installs the plugin from npm automatically.

Run `letee`. Agents appear in the Agents sidebar after their status files are available. Press `C-s a` to open that view. Only agents in tracked sessions appear.

For the first-run workflow, see the [README](https://github.com/julsemaan/letee/blob/main/README.md). For all navigation and session controls, see the [usage reference](https://github.com/julsemaan/letee/blob/main/docs/usage.md).

## Discovery

Letee reads agent-status JSON files from these locations, in order:

1. `$AGENT_STATUS_DIR`
2. `$XDG_STATE_HOME/agent-status`
3. `~/.local/state/agent-status`

Local and remote agents are considered active when their running status was updated within 60 seconds. Letee correlates each agent with an exact tmux socket and pane ID. This keeps two agents with the same name or ID in different panes separate.

Agents are discovered automatically, but only agents in tracked sessions appear. Agents cannot be added, removed, or reordered as favorites.

## Agent rows and ordering

An agent row shows the agent name and a second line in the form `<session> · <window name>`. The host remains available for targeting but is not rendered. The active agent name and location stay orange independently of keyboard selection.

Working agents show the duration after their status, such as `working 3m`. The duration uses `task.status_timestamp` when it is usable and falls back to `runtime.updated_at`. If neither optional timestamp is usable, letee omits the duration. Other states do not show a duration.

The default Priority order groups known non-idle states before idle and unknown states. Within each group, the most recently observed state transition comes first, followed by tracked session order, numeric window and pane IDs, and agent ID. A bell uses the same recency event as the transition that produced it. Acknowledging the bell clears the marker without changing the order.

Session order ignores transition recency. It sorts by tracked session order, numeric window and pane IDs, and agent ID. Press `Left` or `Right` on the ordering row to switch between Priority and Session.

Each row starts with a semantic status icon. Working uses an animated Braille spinner. Focused selection replaces the icon with `›`, and moving focus away restores it. The icon and status text share their semantic color; the selection cursor stays orange. Attention states remain bold. Idle and canceled states remain dim without color.

| State | Unicode icon | ASCII icon |
| --- | --- | --- |
| `working` | animated Braille spinner | animated `\|/-\` spinner |
| `submitted` | `◷` | `.` |
| `idle` | `○` | `o` |
| `completed` | `✓` | `+` |
| `input-required` | `?` | `?` |
| `auth-required` | `⚿` | `@` |
| `failed` | `✕` | `x` |
| `rejected` | `⊘` | `!` |
| `canceled` | `−` | `-` |
| `unknown` | `?` | `?` |

Set `LETEE_ASCII=1` to use ASCII icons, spinner frames, the `>` selection cursor, and `BELL` alert markers. Letee also selects ASCII output when the preferred terminal encoding is not UTF-8.

## Exact-pane navigation

Select an agent and press `Enter` to switch to its exact tmux server, window, and pane. Letee uses the recorded tmux socket and pane ID, so it does not rely on the selected session's current window.

`C-s j` navigates the Agents view and jumps to the first agent using the current Agents ordering without selecting the sidebar pane. An agent is eligible if it has a stored bell alert, regardless of its current state, or its current state is `input-required`, `auth-required`, `failed`, or `rejected`, even without a bell. A healthy hidden sidebar stays hidden, including when the agent is in another session. If the cockpit or sidebar is invalid, letee recreates it and may restore the normal split layout. It clears only that agent's alert after a successful exact-pane switch. If no agent is eligible, letee reports `no agents need attention` in Agents and leaves the right pane focused.

## Terminating an agent

With Agents focused, press `x` on the selected agent. Confirm the action. Letee sends `SIGTERM` to the foreground process group in the exact pane and leaves the pane and its interactive shell alive. The same action is available from the agent's native tmux `Kill` menu with a right-click.

Idle panes are protected. If the foreground process group is the pane shell's group, letee refuses the action instead of terminating the shell. The same exact-pane and shell protection rules apply to local and remote agents.

## Agent alerts

When a tracked agent changes from `working` to one of these states, letee beeps once and marks that exact pane and agent:

- `idle`
- `completed`
- `input-required`
- `auth-required`
- `failed`
- `rejected`
- `canceled`

The marker is a red `!` in both normal and ASCII mode. Initial discovery does not create an alert.

The marker survives later state changes until one of these happens:

- the exact pane opens
- the pane is already active during discovery
- the agent disappears from discovery
- the sidebar restarts

Alerts are tied to the exact pane and agent ID. Two panes with the same agent ID remain separate.
