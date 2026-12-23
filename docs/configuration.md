# Configuration

## Configuration files

Letee stores its configuration in `~/.config/letee/`:

- `config.toml` contains the shared configuration
- `wrapper.tmux.conf` contains the small wrapper used to start the outer tmux server

Letee creates both files on first run. To create them without launching the cockpit, run:

```sh
letee init
```

A complete configuration file with the defaults is:

```toml
hosts = []
prefix = "C-s"
sidebar_width = 40
sidebar_collapse_mode = "compact"
status_timeout = 5
agent_panel_resize_step = 5
persistent_ssh = true
remote_session_cache_size = 20
remote_session_cache_size_per_host = 6
ssh_image_paste = true
tmux_config_overlay = true
session_restore = true
session_restore_pane_contents = true

[timing]
ssh_connect_timeout = 2
remote_command_timeout = 3
remote_command_max_timeout = 10
local_command_timeout = 2
ssh_auth_timeout = 60
ssh_master_check_timeout = 0.5
ssh_keepalive_interval = 5
ssh_keepalive_count_max = 3
retry_initial_delay = 1
retry_max_delay = 5
session_save_interval = 60
session_restore_timeout = 30
```

The `LETEE_CONFIG_DIR` environment variable can override `~/.config/letee` when you need a different configuration directory.

## Options

| Option | Default | Description |
| --- | --- | --- |
| `hosts` | `[]` | List of SSH aliases or `user@host` entries to discover. |
| `prefix` | `"C-s"` | Outer tmux prefix. It must be one non-empty, printable, whitespace-free tmux key token, such as `C-s`, `C-g`, or `F1`. |
| `sidebar_width` | `40` | Expanded sidebar width in columns. It must be an integer of at least eight in compact mode, including when `sidebar_collapse_mode` is omitted. Hidden mode accepts any positive integer. |
| `sidebar_collapse_mode` | `"compact"` | `"compact"` makes the toggle switch between expanded and a fixed five-column strip. `"hidden"` retains expanded/hidden toggling by zooming the right pane. |
| `status_timeout` | `5` | Number of seconds that sidebar feedback remains visible. It must be a positive integer. |
| `agent_panel_resize_step` | `5` | Percentage points changed by `[` and `]`. It must be an integer from 1 through 100. |
| `persistent_ssh` | `true` | Enables letee's OpenSSH connection reuse options. |
| `remote_session_cache_size` | `20` | Maximum warm remote terminals per cockpit, including the foreground terminal. |
| `remote_session_cache_size_per_host` | `6` | Maximum warm terminals sharing one SSH master, including aliases and named cockpits. |
| `ssh_image_paste` | `true` | Tries the profile's SSH clipboard bridge for each remote attachment. Requires the hardened `ssh-paste-image` package on the laptop and bridge support in remote letee. Falls back to ordinary attachment if optional setup fails. |
| `tmux_config_overlay` | `true` | Sources letee's tmux settings on managed local and remote tmux servers. |
| `session_restore` | `true` | Saves `letee.inner` sessions and restores them after a restart. See [restore after a restart](https://github.com/julsemaan/letee/blob/main/docs/usage.md#restore-after-a-restart). The local cockpit's setting applies to remote hosts too. |
| `session_restore_pane_contents` | `true` | Saves and restores what each pane showed, including scrollback. Like `session_restore`, the local setting applies to remote hosts. |

`agent_panel_resize_step` affects the current sidebar process only. With the default, `[` and `]` change the Agents share from `40%` to `45%` to `50%`. Rerun `letee` after changing configuration other than `hosts`.

Configuration, hosts, prefix, dimensions, timeout, and SSH settings are shared by named cockpits. Tracked sessions, their order, active target, alerts, and cockpit panes are isolated per outer server. See the [usage reference](https://github.com/julsemaan/letee/blob/main/docs/usage.md) for the server and persistence model.

## Remote session cache

Both limits take nonnegative integers. Set either to `0` to disable parking without changing SSH connection reuse. The limits don't restrict how many sessions you can track. Letee keeps only terminals you visit and drops the least recently used parked terminal first. Parked terminals expire after 10 minutes.

Each warm terminal uses an SSH session channel. Each cockpit also uses one control channel per master. OpenSSH normally allows 10 channels per connection. Lower the per-host limit if your server allows fewer, or if multiple cockpits compete with discovery and restore commands. The defaults are starting points, not measured capacity limits.

Update letee on both ends to enable parking. Older remotes and `persistent_ssh = false` use a new attachment on every switch.

## Remote image paste

With the [profile integration](https://github.com/julsemaan/profile/blob/master/profile/pi-terminal.md)
installed on both machines, start a fresh cockpit. Image paste is enabled by
default; set `ssh_image_paste = false` on the laptop to disable it. Copy a screenshot, then use `/ssh-paste` or Alt+Shift+V inside
remote Pi. The laptop needs Node.js and `wl-paste` or `xclip`; SSH must allow
reverse Unix-socket forwarding.

Outside Pi, run `letee paste-image` in a remote Letee Bash pane. It saves the image
privately and prints its absolute path, so you can check it with:

```sh
image=$(letee paste-image) && file "$image"
```

The command uses Python's standard library. No Node.js, Pi, Docker, or profile
helper files are needed on the remote host. Existing shells resolve the bridge
from their current tmux session automatically. Text-only or empty clipboards and
disconnected bridges return a nonzero status without printing clipboard contents.
Saved host-side images remain in `/tmp` until you or the system removes them.

In a local Letee pane, `letee paste-image` starts the laptop daemon for one
request instead of using a bridge. It needs the same laptop setup: Node.js,
`wl-paste` or `xclip`, and the profile `ssh-paste-image` package.

With a warm-capable remote, the terminal opens before the bridge is ready. Each verified visit starts a local daemon and gets a fresh token and reverse Unix-socket forward. Switching away or detaching stops the daemon. Cleanup cancels only that forward and leaves the SSH master running. If paste fails immediately after a switch, try again once the connection is ready.

Only one visit can own image paste on a remote tmux server at a time. A missing daemon, forward failure or competing owner leaves the terminal usable. Running Pi reads updated credentials from a directory tied to the live session. Restart Pi if it started before the session had a paste directory or if you upgraded from the older bridge.

Older remotes use the original setup before attachment, with ordinary SSH as the fallback. With `persistent_ssh = false`, the bridge uses a dedicated transport.

Enabling this grants the remote sandbox clipboard-read permission. The extension
reads only on explicit paste actions, but any process with its socket and token
can request clipboard contents. Only images and text are supported, not files
listed in the clipboard. Ordinary terminal text paste is unchanged.

## Timing

The optional `[timing]` table uses the defaults shown above. Omitted keys keep their defaults. Settings load once per process; restart letee, including its sidebar, after editing them.

All values are seconds except `ssh_keepalive_count_max`, which counts unanswered keepalive messages. Durations must be positive and finite. `ssh_connect_timeout`, `ssh_keepalive_interval`, and `ssh_keepalive_count_max` must be positive integers. Booleans, unknown timing keys, `retry_initial_delay` greater than `retry_max_delay`, and `remote_command_max_timeout` less than `remote_command_timeout` are rejected.

`remote_command_timeout` limits automated remote commands and batch startup checks. Interactive startup authentication uses `ssh_auth_timeout` instead. `local_command_timeout` limits local tmux commands, SSH utilities, and agent probes/startup commands, including tmux and process queries in the remote kill-agent helper. `ssh_master_check_timeout` limits control-master checks. Deadlines apply to each subprocess, not the entire multi-command operation. Remote kill-agent gives the enclosing SSH process `remote_command_timeout + 2 * local_command_timeout` to cover both helper queries plus SSH overhead; each helper query still uses `local_command_timeout`. Attached sessions and interactive menus have no total runtime limit. Sidebar feedback still uses the separate `status_timeout` setting.

Failed discovery requests retry independently per host. Automatic recreation of absent tracked sessions retries independently per target, including when overlay upload fails but discovery is healthy. Active-session restoration has separate retry state. Delays start after each attempt finishes and double up to `retry_max_delay`: by default, 1, 2, 4, then 5 seconds. Success resets the corresponding backoff. Consecutive discovery failures for a host also double its discovery timeouts up to `remote_command_max_timeout`, so slow links get time to connect: by default 3, 6, then 10 seconds, with `ConnectTimeout` at 2, 4, then 7 seconds. Success resets them; refresh does not. Set `remote_command_max_timeout` equal to `remote_command_timeout` to turn this off. Explicit discovery refresh resets discovery backoff, and changing the active host can bypass its delay once. Explicit navigation bypasses automatic retry delays. Removing a target from tracking and leaving it inactive discards its recreation retry state. User-requested create, rename, kill, and authentication operations are not automatically retried.

Healthy discovery still polls local and active hosts every 0.5 seconds and inactive hosts every 10 seconds.

`session_save_interval` is the longest a running sidebar waits between saves of a host whose panes haven't changed, and how long it waits after a failed save. `session_restore_timeout` limits a restore or save, which can take longer than other remote commands.

## Prefix and terminal flow control

`C-s` normally sends XOFF when terminal `IXON` flow control is enabled. Attached tmux disables flow control on the outer tty, so the outer prefix works without global `stty` changes. Readline, Emacs, or Vim `C-s` commands require `C-s C-s` to forward a literal `C-s`. The inner tty may still treat it as XOFF, in which case `C-q` resumes output.

To use the old prefix instead, set:

```toml
prefix = "C-g"
```

Rerun `letee` after changing it.

## Keybinding customization

The `[keybindings]` table customizes the outer prefix layer. The `[sidebar_keybindings]` table customizes keys handled inside the sidebar. Partial tables merge with the defaults, so omitted actions keep their default values.

```toml
[keybindings]
focus_agents = "prefix+a"
focus_sessions = "prefix+s"
find_work = "prefix+f"
previous_agent = "prefix+Left"
next_agent = "prefix+Right"
previous_session = "prefix+Up"
next_session = "prefix+Down"
add_session = "prefix++"
remove_active = "prefix+r"
kill_active = "prefix+x"
jump_alert = "prefix+j"
focus_right = "prefix+w"
toggle_sidebar = "prefix+h"
quit = "prefix+q"
help = "prefix+?"
detach = "prefix+d"

[sidebar_keybindings]
navigate_down = "j"
navigate_up = "k"
rename = "e"
remove = "r"
kill = "x"
move_up = "K"
move_down = "J"
resize_inc = "["
resize_dec = "]"
```

Outer values are tmux key tokens such as `a`, `+`, `C-a`, `M-x`, `Left`, `Right`, `Up`, `Down`, `M-Left`, `C-Up`, or `F1`. Prefix a value with `prefix+` to require the outer prefix. For example, `prefix+a` means `C-s` then `a` when `prefix = "C-s"`, while `prefix+C-a` means the outer prefix followed by `C-a`. A value without `prefix+`, such as `C-a`, binds globally without `C-s` using tmux `bind-key -n`.

| Action | Default | Description |
| --- | --- | --- |
| `find_work` | `"prefix+f"` | Open Find without expanding or restarting the sidebar. |

`previous_session` and `next_session` cycle through tracked sessions in persisted manual order, wrapping at either end. `previous_agent` and `next_agent` cycle through displayed agents across tracked sessions. `focus_agents` and `focus_sessions` select the active entry without switching targets, falling back to the top row when no active entry matches.

Sidebar values are single printable ASCII characters such as `j` or `[`. The following action aliases are also accepted for compatibility:

- outer: `agents`, `sessions`, `add`, `remove`, `kill`, `alert`, `right`, `toggle`, `hide`, and `hide_sidebar`
- sidebar: `down`, `up`, `reorder_up`, `reorder_down`, `increase`, `decrease`, `resize_increase`, and `resize_decrease`

Prefer the canonical action names shown in the configuration example.

### Migrating Up/Down prefixes

The new session-navigation defaults are a breaking change for existing `prefix = "Up"` or `prefix = "Down"` configurations. Letee rejects the conflicting default at startup to preserve forwarding the prefix by pressing it twice.

For an `Up` prefix, override `previous_session`:

```toml
prefix = "Up"

[keybindings]
previous_session = "prefix+M-Up"
```

For a `Down` prefix, override `next_session`:

```toml
prefix = "Down"

[keybindings]
next_session = "prefix+M-Down"
```

Add the override to your existing `[keybindings]` table if present. Replacement bindings must not duplicate other bindings or conflict with your prefix. Rerun `letee` after editing the configuration.

### Validation rules

- Unknown keys in either table fail with an error naming the offending action.
- Two actions in the same table may not use the same binding. In the outer table, `a` and `prefix+a` are different bindings because one is global and one uses the prefix table.
- Outer and sidebar bindings may not use the reserved session slots `1` through `9`.
- An outer binding may not use the effective key that equals the configured `prefix`, such as `prefix+C-s` when `prefix = "C-s"`.
- Outer bindings must be a non-empty, printable, whitespace-free tmux key token such as `a`, `+`, `C-a`, `Left`, `Right`, `Up`, `Down`, or `F1`, optionally prefixed with `prefix+`. Arrow tokens accept `C-`, `M-`, and `S-` modifiers.
- Sidebar bindings must be exactly one printable ASCII character.

These inputs stay fixed and cannot be remapped: `Enter`, `Esc`, `Ctrl-C`, arrow keys, `Backspace`, mouse events, confirmation `y/N` prompts, internal function keys `F3` through `F12`, and session slots `1` through `9`.

Bindings load once at startup. After editing `~/.config/letee/config.toml`, rerun `letee` to apply outer and sidebar changes. Sidebar changes also require a sidebar restart. `letee` does that automatically when it recreates the cockpit.

## Remote hosts

`hosts` contains SSH aliases or `user@host` entries. Keep ports, keys, proxies, IPv6, and other connection settings in `~/.ssh/config`. Letee compares hosts as written, so `dev` and `julien@dev` are separate hosts, and listing the same login twice shows its sessions twice.

For example:

```toml
hosts = ["my-remote-machine"]
```

Changes to `hosts` apply while letee runs, whether you edit the file or use `add host` and `r` in the Add session picker. In-app edits keep the file's comments and layout. Hosts added at runtime skip the interactive SSH check that runs at startup, so their key must already be in the SSH agent or work without a passphrase. Otherwise the host shows `auth failed`; load the key with `ssh-add` or restart letee. Tracked sessions on a removed host stay tracked and show as unavailable until you add the host back.

By default, letee makes OpenSSH reuse one authenticated transport per host with `ControlMaster=auto`, `ControlPersist=10m`, and `ControlPath=~/.ssh/letee-%C`. Later discovery polls, switches, creates, and kills avoid repeating TCP setup, key exchange, and authentication. Control sockets remain for 10 minutes after the last use.

Fresh starts reuse healthy managed masters, including those used by other named cockpits. Startup refreshes remote letee capabilities separately. Reopening letee does not apply changes to an existing connection's SSH settings. Wait for the master to expire or deliberately replace it when no other cockpit needs it.

Interactive startup blocks before opening the cockpit while it groups hosts by effective `IdentityAgent`, or by `IdentityFile` when no agent applies. It warms one host from each group sequentially, trying the next group host after a warm-up failure, then probes remaining hosts together without sharing the terminal. Failed probes retry through sequential interactive SSH checks, so enter passphrases when OpenSSH asks. With persistence enabled, these checks use the same managed connection as discovery and attachments. Hosts that still fail remain unavailable, and diagnostics suggest running `ssh <host>` directly. Non-TTY startup skips these SSH checks and reports why. With no configured hosts, letee prints no SSH setup output.

Letee reuses a reachable inherited `SSH_AUTH_SOCK`. When none is usable, it starts or reuses the persistent fallback agent socket `~/.ssh/letee-agent.sock`. Unlocked keys survive later letee launches while that agent stays alive. Shared SSH options include `AddKeysToAgent=yes`, so successfully used file-backed keys are cached in the agent. Hardware-backed keys and keys requiring confirmation can still prompt for each use. Grouping reduces concurrent prompts but cannot override token or agent confirmation policy.

New letee SSH connections use `ConnectTimeout=2`, `ServerAliveInterval=5`, and `ServerAliveCountMax=3` by default. The `[timing]` settings above control these values. Keepalive detects dead connections and keeps idle sessions active through network and NAT timeouts; it remains enabled when `persistent_ssh` is disabled. Existing persistent masters retain their previous keepalive settings until replaced.

To omit letee's persistence options, set:

```toml
persistent_ssh = false
```

SSH configuration still applies, so this opt-out does not disable multiplexing configured there.

Hosts take an optional `user@` prefix. The user and the host must each match the pattern below and must not start with `-`. The whole entry is at most 64 characters.

```text
[A-Za-z0-9_.-]+
```

## Tmux configuration overlay

By default, letee layers a small tmux configuration over your normal tmux configuration on its dedicated `letee.inner` server on each local and remote host:

```toml
tmux_config_overlay = true
```

Your normal system and user tmux configuration loads first, exactly as without letee. Letee never uses `tmux -f` for managed inner sessions. The overlay then sets only:

- Catppuccin Mocha colors for existing status elements, pane borders, messages, menus, and copy mode
- `mouse on`
- `set-clipboard on`
- `allow-passthrough on`
- bell monitoring with audible bells and no visual bell
- right-click menus that stay open after release, like the sidebar menu (tmux 3.2 or newer)

Apart from mouse bindings, no keybindings, prefix, indexes, history settings, or `status-left`/`status-right` content are changed. The overlay is a plain tmux configuration file with native settings only. It uses no TPM plugins, fonts, scripts, or network access. The full effect needs tmux 3.4 or newer. Older tmux reports an error for the few newer options and applies the rest.

Tmux configuration is server-wide. Once applied to `letee.inner`, the overlay covers all sessions there, including sessions created outside letee. It does not apply to the ordinary tmux default server. For local servers the packaged file is sourced directly. For SSH hosts it is copied to `~/.config/letee/tmux-overlay.conf` on the remote machine with private permissions, then sourced on create, attach, and exact-pane jumps.

Like `set-clipboard on` generally, the overlay permits processes in local and remote panes to set the system clipboard through OSC 52. See the clipboard security warning below.

To opt out:

```toml
tmux_config_overlay = false
```

Disabling the overlay stops future application but cannot undo settings already loaded into a running tmux server. Restart that server, or source your own tmux configuration in it, to restore previous behavior.

## Moving from older letee versions

Older letee versions used the ordinary tmux default server for inner sessions. Those sessions keep running, but current letee neither discovers nor changes them. The Add session screen searches all sessions discovered on each host's `letee.inner`, including sessions already tracked by the current server. Letee automatically creates tracked names from older versions on `letee.inner` when their host is reachable. These are new sessions, not migrations of the old sessions or their processes. Overlay settings previously applied to the default server remain there until that server restarts or reloads its configuration.

## Hyperlinks

In Ghostty, use Ctrl+Shift+click to open a link when tmux mouse mode is enabled. For local and SSH attachments, letee forwards the `hyperlinks` capability only when the outer tmux client reports it in `client_termfeatures`. Otherwise it keeps the existing `clipboard` declaration. This does not change terminal capability settings on running servers. The full Ghostty path has not been verified.

## Clipboard

Native tmux copy mode forwards copied text through nested sessions using OSC 52. The physical terminal must support and enable OSC 52 clipboard access. Letee declares inner clients as `clipboard` capable and sets the outer server option `set-clipboard on`. With the config overlay enabled, letee also sources `set-clipboard on` on managed tmux servers after your configuration loads, so it overrides an explicit `set-clipboard off` there. Set `tmux_config_overlay = false` to keep your inner configuration's `set-clipboard off` effective.

> **Security:** `set-clipboard on` permits processes in local and remote panes to set the system clipboard through OSC 52. Only connect to trusted hosts and run trusted pane processes.
