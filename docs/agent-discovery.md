# Agent discovery

Letee finds coding agents through JSON status files written by the `agent-status` plugin. Install the plugin in every agent you want to see, on every machine that runs them, local or remote.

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

For agent states, ordering, alerts, exact-pane navigation, and termination, see the [agent reference](https://github.com/julsemaan/letee/blob/main/docs/agents.md).
