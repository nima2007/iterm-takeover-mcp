# iterm-takeover-mcp

An MCP server for taking over an **existing** iTerm2 session, one you
opened yourself, and driving it from an AI agent.

The workflow it exists for: you SSH into a machine yourself (nested hops,
interactive auth, jump hosts, whatever your setup takes), and *then* the
agent takes over that live session. The agent never dials its own SSH
connection and never needs your credentials; it types into the session
you already authenticated, over iTerm2's official Python API.

## Design

This server is deliberately thin and opinionated. It is built around
one workflow (taking over a session you opened yourself) and a few
choices that follow from it:

- **Deterministic targeting.** Sessions are addressed by stable session
  ID, or implicitly by the `user.mcp_enabled` tag when exactly one
  session carries it. Focus is irrelevant.
- **Real run semantics.** `run` waits for the command to finish and
  returns only the new output plus the command's actual exit code
  (sentinel-based). On timeout it reports `still_running` with the
  output so far instead of hanging or failing.
- **Scrollback-aware reads.** `read` returns output new since your last
  read, scrollback included, built for monitoring long-running
  commands and daemons.
- **Verified file writes.** `write_file` creates a file from exact
  content, typed as a heredoc (collected by the shell, never executed
  line by line), then reads back its SHA-256. A success result means
  the bytes on the machine match what the agent sent.
- **No guardrails inside an enabled session.** No permission tiers,
  no approval workflow. This server is for machines and sessions you
  fully control; don't point it at anything you wouldn't hand to the
  agent directly.
- **Human-enabled, and enforced.** A session can be driven only if
  you enabled it from inside that session (`user.mcp_enabled`). No
  tool can create that mark, and the server refuses unenabled
  sessions even when an agent addresses them by explicit ID, so you
  always have panes the agent cannot read or touch.
- **Audited, not gated.** Every tool action is appended to a local
  audit log (below), so you can review afterwards exactly what the
  agent did in your session.

## Requirements

- macOS with iTerm2, **Python API enabled**:
  *Preferences → General → Magic → Enable Python API*
- Python 3.10+

## Install

With uv:

```bash
git clone https://github.com/nima2007/iterm-takeover-mcp.git
cd iterm-takeover-mcp
uv sync
```

Without uv, using a plain virtual environment (requires Python 3.10+
already installed):

```bash
git clone https://github.com/nima2007/iterm-takeover-mcp.git
cd iterm-takeover-mcp
python3 -m venv .venv
.venv/bin/pip install -e .
```

## Register with your MCP client

This is a standard stdio MCP server. Any MCP client can launch it.
What every registration below comes down to is one command:

- **uv install:** command `uv`, args
  `["run", "--directory", "/path/to/iterm-takeover-mcp", "iterm-takeover-mcp"]`
- **venv install:** command
  `/path/to/iterm-takeover-mcp/.venv/bin/iterm-takeover-mcp`, no args

### Muse Code

```bash
# uv install
muse mcp add iterm-takeover --user -- uv run --directory /path/to/iterm-takeover-mcp iterm-takeover-mcp

# venv install (no uv involved when the server starts)
muse mcp add iterm-takeover --user -- /path/to/iterm-takeover-mcp/.venv/bin/iterm-takeover-mcp
```

(If you run commands longer than 5 minutes, add `"tool_timeout_sec": 1800`
to the server's entry in `~/.config/muse/settings.json`; `run`
accepts timeouts up to 1800s.)

### Other clients

Most other clients (Claude Desktop, Cursor, and many more) take the
same JSON shape in their MCP settings file, for example
`claude_desktop_config.json` or `mcp.json`:

```json
{
  "mcpServers": {
    "iterm-takeover": {
      "command": "/path/to/iterm-takeover-mcp/.venv/bin/iterm-takeover-mcp",
      "args": []
    }
  }
}
```

(For the uv install, use `"command": "uv"` with the args shown above.
VS Code spells the top-level key `"servers"` instead of
`"mcpServers"`.)

## Use

1. Open your session in iTerm2 and SSH in as usual.
2. Enable the pane for control, from inside it. Only you can do
   this; no tool can:

   ```bash
   printf '\033]1337;SetUserVar=%s=%s\007' mcp_enabled $(echo -n true | base64)
   ```

   Typing that per pane gets old, so either make it a shell function
   that also badges the pane (enabled panes become visibly marked,
   private ones stay unbadged):

   ```bash
   # ~/.zshrc or ~/.bashrc
   tagme() {
     printf '\033]1337;SetUserVar=%s=%s\007' mcp_enabled "$(echo -n true | base64)"
     printf '\033]1337;SetBadgeFormat=%s\007' "$(echo -n 'MCP' | base64)"
   }
   untagme() {
     printf '\033]1337;SetUserVar=%s=%s\007' mcp_enabled "$(echo -n false | base64)"
     printf '\033]1337;SetBadgeFormat=%s\007' ""
   }
   ```

   Or copy `scripts/tag_current_session.py` and
   `scripts/untag_current_session.py` from this repo into
   `~/Library/Application Support/iTerm2/Scripts/` and enable or
   disable the current pane from iTerm's Scripts menu instead. The
   helpers badge and un-badge the pane just like the shell functions
   (the badge is set by typing the badge printf into the pane, so
   run them at a shell prompt). The Scripts menu needs iTerm's
   Python runtime first, a one-time install from Scripts, Manage,
   Install Python Runtime. The download is a full bundled Python,
   so give it a few minutes.

   Or bind the full printf text to a key, so nothing needs to exist
   on any remote machine and it works at any SSH depth. In iTerm,
   Settings, Keys, Key Bindings, add a binding, press your shortcut
   (Ctrl+Cmd+M to tag, Ctrl+Cmd+U to untag are free on most setups),
   set the action to Send Text, paste one line, and press Return at
   the end of the field so the command executes when you hit the key:

   ```bash
   printf '\033]1337;SetUserVar=%s=%s\007' mcp_enabled "$(echo -n true | base64)"; printf '\033]1337;SetBadgeFormat=%s\007' "$(echo -n 'MCP' | base64)"
   ```

   ```bash
   printf '\033]1337;SetUserVar=%s=%s\007' mcp_enabled "$(echo -n false | base64)"; printf '\033]1337;SetBadgeFormat=%s\007' ""
   ```

   The key binding needs a shell prompt in the pane, since the text
   has to run as a command in the innermost shell. If a pane is
   mid-program, use the Scripts menu helper instead. One more
   caveat: plain SSH chains pass the sequence untouched, but tmux
   in the middle swallows it unless passthrough is turned on, so
   use the Scripts menu for a pane inside tmux too.
3. Run your agent in a *different* terminal/app, and ask it to work in
   the session. First smoke test: ask it to run `hostname; whoami; pwd`
   The hostname should be your innermost SSH host.

One habit to keep: tell the agent not to run `exit`/`logout` unless you
asked. Leaving the innermost shell silently lands it on an intermediate
host.

## Tools

| Tool | What it does |
| --- | --- |
| `list_sessions` | All sessions with IDs, ttys, names, tag and focus status |
| `run` | Run a single-line shell command; wait; return new output + exit code; `still_running` + partial output on timeout |
| `write_file` | Create/overwrite a file with exact content; verified by SHA-256 read-back; optional chmod +x |
| `read` | Output new since the last read of that session (scrollback included) |
| `send` | Raw text (optional Enter), never waits; interactive programs, daemons, prompts |
| `send_control` | Ctrl-C / Ctrl-Z / Ctrl-D / Esc / telnet escape / Enter / Tab |

`run`'s sentinel is queued as terminal input right after your command,
so `run` assumes the session is sitting at a shell prompt. If a program
is in the foreground (REPL, editor, daemon), use `send`/`send_control`
and poll with `read`.

`run` is deliberately single-line, so putting a script or config file
on the machine is `write_file`'s job. The workaround agents reach for
otherwise, encoding the file as base64 to fit it on one `run` line,
works but leaves an unreadable blob in the audit log and the terminal.
`write_file` keeps both readable and proves the write landed intact.

## Audit log

Every tool action is appended as one JSON line to
`~/.local/share/iterm-takeover-mcp/audit.jsonl` (created with `0600`
permissions). Each line carries a UTC timestamp, the tool, and the
session ID, plus per-tool detail:

- `run`: the full command, its status, and its exit code. The output
  itself is *not* stored, only its length and a truncated SHA-256, so
  you can verify what came back against the terminal's scrollback
  without the log duplicating it.
- `write_file`: the path, line and byte counts, and the content's
  SHA-256, plus the read-back hash when it differs. The content
  itself is not stored.
- `send`: character count and a 100-character preview (this is the
  interactive channel, where prompts (occasionally sensitive ones)
  get answered).
- `read`, `list_sessions`, `send_control`: what was asked and how
  much came back.

Treat the file like your shell history: it can contain sensitive
command text. To move it, set `ITERM_TAKEOVER_AUDIT_LOG` to a path in
the server's environment; set it to `off` to disable logging.

## Troubleshooting

**Client says the server failed to start.** First check whether the
process ever ran:

```bash
tail -5 ~/.local/share/iterm-takeover-mcp/startup.log
```

- A fresh `started` line means the process did start, and the failure
  is in the client's spawn or handshake. Check the registered
  command and `args` in the client's settings, and that the client
  can read the install location (a repo under a protected folder
  like `~/Documents` is a known suspect on macOS).
- No fresh line means the process never started at all. Run the
  binary directly to see the real error:

  ```bash
  echo '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2024-11-05","capabilities":{},"clientInfo":{"name":"test","version":"0"}}}' | /path/to/iterm-takeover-mcp/.venv/bin/iterm-takeover-mcp
  ```

  A healthy reply starts with `{"jsonrpc":"2.0","id":1,"result":`.
  (Blank lines fed to the server on stdin are invalid JSON and will
  print errors. That is normal for a stdio server, not a failure.)

One note for reading handshake replies: the `serverInfo.version`
field reports the installed MCP library version (e.g. `1.30.0`), not
this project's version. The project's version is in the startup log
and in `pyproject.toml`.

## License

MIT
