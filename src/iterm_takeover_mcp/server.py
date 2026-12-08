"""MCP server for taking over an existing iTerm2 session.

Design, in one paragraph: you open the terminal session yourself (for
example an SSH login, possibly through nested hops, with whatever
interactive auth that takes), tag it, and this server lets an MCP client
drive *that* session over iTerm2's official Python API. Sessions are
addressed by their stable session ID, or implicitly by the
``user.mcp_enabled`` tag when exactly one session carries it. There are
no permission tiers and no approval workflow: if a session is tagged or
named, the tools can drive it. That is deliberate: this server exists
for machines and VMs its owner fully controls. One boundary is real,
though: a session is drivable only if the human enabled it from
inside the session (user.mcp_enabled). No tool can create that mark,
and the resolver refuses unenabled sessions even when addressed by
explicit ID, so the owner always has panes the agent cannot touch.
Every tool action is appended to a local audit log (on by default;
see the README). The server also writes one line to a startup log
each time the process starts and stops, so a client reporting "the
server failed to start" can be checked against evidence.

Tools:
    list_sessions   every session, with IDs, ttys, and tag status
    run             run a shell command, wait for it, return new output
                    and the real exit code (sentinel-based); on timeout
                    returns status "still_running" plus output so far
    write_file      create/overwrite a file with exact content, typed
                    as a heredoc and verified by reading back the
                    file's SHA-256 and comparing it to the content's
    read            return output since the last read (per-session
                    snapshot diff, scrollback included)
    send            send raw text (optionally + Enter), never waits
    send_control    send a control character (Ctrl-C, Ctrl-Z, Esc, ...)

Requires iTerm2's Python API: Preferences -> General -> Magic ->
"Enable Python API".
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import pathlib
import re
import sys
import uuid
from datetime import datetime, timezone
from typing import Any

import iterm2
from mcp.server.fastmcp import FastMCP

__version__ = "2.1.0"

mcp = FastMCP(
    "iterm-takeover-mcp",
    instructions=(
        "Drive an existing iTerm2 session that the user opened and tagged "
        "themselves (typically an SSH session). Use list_sessions to see "
        "sessions and their tags, run to execute shell commands and get "
        "their output and exit code, write_file to create files on the "
        "machine with exact content (verified by SHA-256; use it instead "
        "of encoding a file into a run command), read to collect new output from "
        "long-running processes, send/send_control for interactive "
        "programs. Only sessions the user enabled from inside the "
        "session can be driven; there is no tool to enable one, so do "
        "not ask for IDs as a workaround; ask the user to enable the "
        "session at their terminal instead. Never run exit/logout in a "
        "taken-over session unless the user asked for it: leaving the "
        "innermost shell may silently land you on an intermediate host."
    ),
)

# ---------------------------------------------------------------------------
# Connection: one persistent connection to iTerm2, created lazily and
# recreated once if it has died.
# ---------------------------------------------------------------------------

_connection: iterm2.Connection | None = None
_app: iterm2.App | None = None
_conn_lock = asyncio.Lock()


async def _get_app() -> iterm2.App:
    global _connection, _app
    async with _conn_lock:
        if _app is not None:
            return _app
        _connection = await iterm2.Connection.async_create()
        _app = await iterm2.async_get_app(_connection)
        return _app


async def _drop_connection() -> None:
    global _connection, _app
    async with _conn_lock:
        _connection = None
        _app = None


async def _call(fn):  # type: ignore[no-untyped-def]
    """Run fn(app), retrying once on a fresh connection if it fails."""
    try:
        return await fn(await _get_app())
    except Exception:
        await _drop_connection()
        return await fn(await _get_app())


async def _resolve_session(session_id: str | None) -> iterm2.Session:
    """Resolve the target session via _call. Resolution has no side
    effects, so retrying it on a fresh connection is always safe,
    unlike retrying a tool that may already have sent text."""
    return await _call(lambda app: _resolve(app, session_id))


# Per-session locks: serialize operations that type into a session, so
# two tool calls can never interleave keystrokes in the same pane.
_session_locks: dict[str, asyncio.Lock] = {}


def _session_lock(session_id: str) -> asyncio.Lock:
    lock = _session_locks.get(session_id)
    if lock is None:
        lock = _session_locks[session_id] = asyncio.Lock()
    return lock


# ---------------------------------------------------------------------------
# Audit log: one JSON line per tool action, appended to a local file.
# On by default. Location: $ITERM_TAKEOVER_AUDIT_LOG, or
# ~/.local/share/iterm-takeover-mcp/audit.jsonl. Set the variable to
# "off" to disable. The file is created 0600: like your shell history,
# it can contain sensitive command text; treat it accordingly.
# ---------------------------------------------------------------------------

_AUDIT_ENV = "ITERM_TAKEOVER_AUDIT_LOG"


def _audit_log_path() -> pathlib.Path | None:
    raw = os.environ.get(_AUDIT_ENV)
    if raw is not None:
        if raw.strip().lower() in ("", "off", "none", "disable", "disabled"):
            return None
        return pathlib.Path(raw).expanduser()
    return (
        pathlib.Path.home()
        / ".local"
        / "share"
        / "iterm-takeover-mcp"
        / "audit.jsonl"
    )


def _audit(event: dict[str, Any]) -> None:
    """Append one event to the audit log. Never raises: auditing must
    not break the tool it records."""
    try:
        path = _audit_log_path()
        if path is None:
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        record = {"ts": datetime.now(timezone.utc).isoformat(), **event}
        line = json.dumps(record, ensure_ascii=False) + "\n"
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            os.write(fd, line.encode("utf-8"))
        finally:
            os.close(fd)
    except Exception:
        pass


def _output_fingerprint(output: str) -> dict[str, Any]:
    """Outputs are fingerprinted, not stored: an audit trail needs to
    show what ran and whether it succeeded, and the terminal's own
    scrollback retains what the command printed."""
    return {
        "output_chars": len(output),
        "output_sha256": hashlib.sha256(output.encode("utf-8")).hexdigest()[:12],
    }


# ---------------------------------------------------------------------------
# Startup log: one line when the server process starts, one when it
# stops, so a client that reports "the server failed to start" can be
# answered with evidence instead of a guess. A fresh "started" line
# means the process did start and the failure is in the client's
# spawn/handshake; no fresh line means the process never ran at all
# (check the registered command/path and whether the client can read
# the install location). Same directory and 0600 file as the audit
# log; set $ITERM_TAKEOVER_STARTUP_LOG to "off" to disable. Never
# raises, and writes to a file, never to stdout, so it cannot corrupt
# the MCP stream.
# ---------------------------------------------------------------------------

_STARTUP_ENV = "ITERM_TAKEOVER_STARTUP_LOG"


def _startup_log_path() -> pathlib.Path | None:
    raw = os.environ.get(_STARTUP_ENV)
    if raw is not None:
        if raw.strip().lower() in ("", "off", "none", "disable", "disabled"):
            return None
        return pathlib.Path(raw).expanduser()
    return (
        pathlib.Path.home()
        / ".local"
        / "share"
        / "iterm-takeover-mcp"
        / "startup.log"
    )


def _startup_log(event: dict[str, Any]) -> None:
    try:
        path = _startup_log_path()
        if path is None:
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        record = {"ts": datetime.now(timezone.utc).isoformat(), **event}
        line = json.dumps(record, ensure_ascii=False) + "\n"
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            os.write(fd, line.encode("utf-8"))
        finally:
            os.close(fd)
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Session lookup / resolution
# ---------------------------------------------------------------------------

_UUID_RE = r"[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}"
_ITERM_SID_RE = re.compile(rf"^w\d+t\d+p\d+:(?P<uuid>{_UUID_RE})$")
_TERMID_RE = re.compile(rf"^w\d+t\d+p\d+\.(?P<uuid>{_UUID_RE})$")

TAG_VARIABLE = "user.mcp_enabled"
TAG_HINT = (
    "A session is enabled for control by running this inside it, "
    "only the human at the terminal can do this:\n"
    "    printf '\\033]1337;SetUserVar=%s=%s\\007' mcp_enabled $(echo -n true | base64)"
)


def _normalize_session_id(sid: str) -> str:
    for pat in (_ITERM_SID_RE, _TERMID_RE):
        m = pat.match(sid)
        if m:
            return m.group("uuid")
    return sid


def _all_sessions(app: iterm2.App) -> list[iterm2.Session]:
    sessions: list[iterm2.Session] = []
    for window in app.windows:
        for tab in window.tabs:
            sessions.extend(tab.sessions)
    return sessions


def _active_session(app: iterm2.App) -> iterm2.Session | None:
    window = app.current_terminal_window
    if not window or not window.current_tab:
        return None
    return window.current_tab.current_session


async def _is_tagged(session: iterm2.Session) -> bool:
    try:
        value = await session.async_get_variable(TAG_VARIABLE)
    except Exception:
        return False
    return bool(value) and str(value).lower() not in ("false", "0", "no", "")


async def _resolve(app: iterm2.App, session_id: str | None) -> iterm2.Session:
    """Resolve the target session: explicit ID wins; otherwise the one
    tagged session; otherwise a helpful error. Either way, the session
    must be enabled (user.mcp_enabled set by the human from inside it);
    an unenabled session is refused even when addressed by ID."""
    if session_id:
        session = app.get_session_by_id(_normalize_session_id(session_id))
        if session is None:
            session = app.get_session_by_id(session_id)
        if session is None:
            raise RuntimeError(
                f"Session '{session_id}' not found. Call list_sessions for live IDs."
            )
        if not await _is_tagged(session):
            raise RuntimeError(
                f"Session {session.session_id} is not enabled for control. "
                + TAG_HINT
            )
        return session

    tagged = [s for s in _all_sessions(app) if await _is_tagged(s)]
    if len(tagged) == 1:
        return tagged[0]
    if not tagged:
        raise RuntimeError("No session is enabled for control. " + TAG_HINT)
    ids = ", ".join(s.session_id for s in tagged)
    raise RuntimeError(
        f"{len(tagged)} sessions are tagged ({ids}); pass session_id to pick one."
    )


# ---------------------------------------------------------------------------
# Reading session text, including scrollback, by absolute line number.
# Line numbers are stable: the first available line is `overflow`, and
# the end is overflow + scrollback height + visible height.
# ---------------------------------------------------------------------------

_MAX_LINES_PER_FETCH = 5000


async def _line_span(session: iterm2.Session) -> tuple[int, int]:
    """(first_available_line, one_past_last_line) in absolute numbers."""
    info = await session.async_get_line_info()
    start = info.overflow
    end = start + info.scrollback_buffer_height + info.mutable_area_height
    return start, end


async def _fetch_text(session: iterm2.Session, first: int, last: int) -> str:
    """Text of absolute lines [first, last)."""
    if last <= first:
        return ""
    async with iterm2.Transaction(session.connection):
        start, end = await _line_span(session)
        first = max(first, start)
        last = min(last, end)
        if last <= first:
            return ""
        lines = await session.async_get_contents(first, last - first)
    return "\n".join(line.string for line in lines)


async def _tail_text(session: iterm2.Session, max_lines: int = _MAX_LINES_PER_FETCH) -> tuple[str, int, int]:
    """(text, first_line, last_line) for the most recent max_lines lines."""
    start, end = await _line_span(session)
    first = max(start, end - max_lines)
    return await _fetch_text(session, first, end), first, end


# ---------------------------------------------------------------------------
# Tools
# ---------------------------------------------------------------------------


@mcp.tool()
async def list_sessions() -> str:
    """List all iTerm2 sessions with their IDs, ttys, names, and whether
    each is tagged for takeover (user.mcp_enabled)."""

    async def _impl(app: iterm2.App) -> str:
        active = _active_session(app)
        rows: list[dict[str, Any]] = []
        for window in app.windows:
            for tab in window.tabs:
                for session in tab.sessions:
                    tty = await session.async_get_variable("session.tty")
                    if tty is None:
                        tty = await session.async_get_variable("tty")
                    rows.append(
                        {
                            "id": session.session_id,
                            "tty": tty or "",
                            "name": await session.async_get_variable("session.name") or "",
                            "window_id": window.window_id,
                            "tab_id": tab.tab_id,
                            "tagged": await _is_tagged(session),
                            "active": session is active,
                        }
                    )
        _audit({"tool": "list_sessions", "sessions": len(rows)})
        if not rows:
            return "No iTerm2 sessions found."
        lines = []
        for r in rows:
            flags = []
            if r["tagged"]:
                flags.append("tagged")
            if r["active"]:
                flags.append("active")
            suffix = f"  [{', '.join(flags)}]" if flags else ""
            lines.append(
                f"{r['id']}  {r['tty']}  window {r['window_id']} tab {r['tab_id']}"
                f"  {r['name']}{suffix}"
            )
        return "\n".join(lines)

    return await _call(_impl)


@mcp.tool()
async def run(
    command: str,
    session_id: str | None = None,
    timeout_sec: float = 120,
) -> str:
    """Run a shell command in the target session and wait for it.

    Sends the command, then a sentinel echo; when the sentinel prints,
    returns only the new output and the command's real exit code. If the
    command is still running at timeout, returns status "still_running"
    with the output so far; the command keeps running in the session;
    use read to collect more output and send_control to interrupt it.

    The sentinel is queued as terminal input right after the command, so
    this assumes the session is at a shell prompt. For interactive
    programs and daemons, use send instead.

    Args:
        command: The command line to execute (single line).
        session_id: Target session ID. Omit to use the tagged session.
        timeout_sec: Seconds to wait before reporting still_running.
    """
    if "\n" in command:
        raise ValueError(
            "run takes a single-line command; use write_file to create "
            "a file, or send for raw multi-line input."
        )
    timeout_sec = max(1.0, min(float(timeout_sec), 1800.0))

    # Resolution is side-effect free and may retry the connection. The
    # send/wait phase below must NOT be retried as a whole: if anything
    # failed after the command was typed, starting over would execute
    # the command a second time.
    session = await _resolve_session(session_id)
    app = await _get_app()

    async with _session_lock(session.session_id):
        base_lines, base_first, _ = await _snapshot(session)
        # The command is typed onto the prompt line: the last non-blank
        # line at baseline. Absolute line indices are stable addresses:
        # lines keep their index as they scroll into the history buffer,
        # and new lines only ever append at the end. But note the span
        # *end* cannot be used as a baseline: output first fills blank
        # grid lines that the baseline span already covers, changing
        # existing lines in place instead of appending new ones.
        baseline_prompt = base_first
        for i in range(len(base_lines) - 1, -1, -1):
            if base_lines[i].strip():
                baseline_prompt = base_first + i
                break

        marker = f"__TAKEOVER_DONE_{uuid.uuid4().hex[:10]}_"
        marker_re = re.compile(re.escape(marker) + r"(\d+)")

        await session.async_send_text(command + "\r")
        await session.async_send_text(f"echo {marker}$?\r")

        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout_sec
        exit_code: int | None = None
        while True:
            text, _, _ = await _tail_text(session)
            m = marker_re.search(text)
            if m:
                exit_code = int(m.group(1))
                break
            # Session closed underneath us?
            if app.get_session_by_id(session.session_id) is None:
                lines, first, _ = await _snapshot(session)
                output = _extract_output(
                    lines, first, baseline_prompt, command, marker
                )
                _audit(
                    {
                        "tool": "run",
                        "session": session.session_id,
                        "command": command,
                        "status": "session_closed",
                        **_output_fingerprint(output),
                    }
                )
                return (
                    "status: session_closed\n"
                    f"session: {session.session_id}\n---\n{output}"
                )
            if loop.time() >= deadline:
                break
            await asyncio.sleep(0.25)

        lines, first, _ = await _snapshot(session)
        output = _extract_output(lines, first, baseline_prompt, command, marker)
        if exit_code is not None:
            _audit(
                {
                    "tool": "run",
                    "session": session.session_id,
                    "command": command,
                    "status": "completed",
                    "exit_code": exit_code,
                    **_output_fingerprint(output),
                }
            )
            return (
                "status: completed\n"
                f"exit_code: {exit_code}\n"
                f"session: {session.session_id}\n---\n{output}"
            )
        _audit(
            {
                "tool": "run",
                "session": session.session_id,
                "command": command,
                "status": "still_running",
                "timeout_sec": timeout_sec,
                **_output_fingerprint(output),
            }
        )
        return (
            "status: still_running\n"
            f"session: {session.session_id}\n"
            "note: command is still running in the session; use read to "
            "collect more output, send_control to interrupt it.\n---\n"
            f"{output}"
        )
async def _snapshot(
    session: iterm2.Session, max_lines: int = _MAX_LINES_PER_FETCH
) -> tuple[list[str], int, int]:
    """(lines, absolute index of lines[0], one-past-last absolute index)
    for the most recent max_lines lines of the session."""
    text, first, end = await _tail_text(session, max_lines)
    return (text.split("\n") if text else []), first, end


def _extract_output(
    lines: list[str],
    first: int,
    baseline_prompt: int,
    command: str,
    marker: str,
) -> str:
    """The command's output from a session snapshot: the lines after the
    line the command was typed on, up to the sentinel echo line (or the
    end of the snapshot if the sentinel has not printed yet)."""
    # Locate the typed-command line: the first line at or after the
    # baseline prompt line that contains the command text. The sentinel
    # echo line also contains text, so exclude marker lines here.
    cmd_idx: int | None = None
    for i, line in enumerate(lines):
        if first + i < baseline_prompt - 1:
            continue
        if marker in line:
            continue
        if command in line:
            cmd_idx = i
            break
    start = cmd_idx + 1 if cmd_idx is not None else None
    if start is None:
        # No echo found (e.g. the shell did not echo input): fall back to
        # everything after the baseline prompt line.
        start = max(0, baseline_prompt - first + 1)

    # Collect lines until the sentinel *output* line (marker + digits,
    # alone on its line). Lines that merely contain the marker are the
    # sentinel command being echoed, whether by the shell at its prompt or as
    # a bare line by the tty line discipline when the queued input
    # arrives while the command is still starting (a timing race that
    # otherwise truncates the output to nothing). Skip those.
    marker_out_re = re.compile(r"^\s*" + re.escape(marker) + r"\d+\s*$")
    out: list[str] = []
    for line in lines[start:]:
        if marker_out_re.match(line):
            break
        if marker in line:
            continue
        out.append(line)
    while out and not out[-1].strip():
        out.pop()
    return "\n".join(out)


def _shell_quote(value: str) -> str:
    """Single-quote a string for a POSIX shell (bash, zsh, sh)."""
    return "'" + value.replace("'", "'\\''") + "'"


@mcp.tool()
async def write_file(
    path: str,
    content: str,
    session_id: str | None = None,
    make_executable: bool = False,
    timeout_sec: float = 120,
) -> str:
    """Create or overwrite a file in the target session, verified.

    Types the content into the session as a quoted heredoc (the shell
    collects the lines; they are not executed), then reads back the
    file's SHA-256 and compares it with the content's hash. Status
    "ok" means the bytes on the machine are exactly the content given
    here. Use this to put a script or config file on the machine.
    run is single-line by design and send has no completion signal,
    so never encode content (base64 or otherwise) to squeeze it into
    a run command; that leaves an unreadable blob in the audit log
    and in the terminal.

    The content lands as given, with two normalizations: line endings
    become LF, and a trailing newline is added if one is missing.
    Like run, this assumes the session is at a shell prompt.

    Args:
        path: Destination path on the machine the session is logged
            into (absolute, or relative to the shell's directory).
        content: The file's full text content.
        session_id: Target session ID. Omit to use the tagged session.
        make_executable: Also chmod +x the file (for scripts).
        timeout_sec: Seconds to wait for the write and its
            verification to finish.
    """
    if not path or "\n" in path or "\r" in path:
        raise ValueError("path must be a single non-empty line.")
    timeout_sec = max(1.0, min(float(timeout_sec), 1800.0))

    content = content.replace("\r\n", "\n").replace("\r", "\n")
    payload = content if (not content or content.endswith("\n")) else content + "\n"
    payload_bytes = payload.encode("utf-8")
    expected_sha = hashlib.sha256(payload_bytes).hexdigest()
    line_count = payload.count("\n")

    delimiter = f"__TAKEOVER_WRITE_{uuid.uuid4().hex[:12]}__"
    while delimiter in payload:
        delimiter = f"__TAKEOVER_WRITE_{uuid.uuid4().hex[:12]}__"

    quoted = _shell_quote(path)
    verify_command = (
        f"sha256sum {quoted} 2>/dev/null || shasum -a 256 {quoted}"
    )

    # Resolution is side-effect free. The typing phase below must NOT
    # be retried as a whole (same rule as run): retyping would append
    # a second heredoc to whatever the shell is now doing.
    session = await _resolve_session(session_id)
    app = await _get_app()

    async with _session_lock(session.session_id):
        base_lines, base_first, _ = await _snapshot(session)
        baseline_prompt = base_first
        for i in range(len(base_lines) - 1, -1, -1):
            if base_lines[i].strip():
                baseline_prompt = base_first + i
                break

        marker = f"__TAKEOVER_WROTE_{uuid.uuid4().hex[:10]}_"
        marker_re = re.compile(
            re.escape(marker) + r"(\d+)\.(\d+)\.(\d+)"
        )

        await session.async_send_text(f"cat > {quoted} <<'{delimiter}'\r")
        if payload:
            chunk = ""
            for piece in payload.split("\n")[:-1]:
                line = piece + "\n"
                if len(chunk) + len(line) > 8000:
                    await session.async_send_text(chunk.replace("\n", "\r"))
                    chunk = ""
                chunk += line
            if chunk:
                await session.async_send_text(chunk.replace("\n", "\r"))
        await session.async_send_text(f"{delimiter}\r")
        await session.async_send_text("__tw_cat_rc=$?; __tw_chmod_rc=0\r")
        if make_executable:
            await session.async_send_text(f"chmod +x {quoted}\r")
            await session.async_send_text("__tw_chmod_rc=$?\r")
        await session.async_send_text(verify_command + "\r")
        await session.async_send_text("__tw_verify_rc=$?\r")
        await session.async_send_text(
            f"echo {marker}$__tw_cat_rc.$__tw_chmod_rc.$__tw_verify_rc\r"
        )

        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout_sec
        codes: tuple[int, int, int] | None = None
        while True:
            text, _, _ = await _tail_text(session)
            m = marker_re.search(text)
            if m:
                codes = (
                    int(m.group(1)),
                    int(m.group(2)),
                    int(m.group(3)),
                )
                break
            if app.get_session_by_id(session.session_id) is None:
                _audit(
                    {
                        "tool": "write_file",
                        "session": session.session_id,
                        "path": path,
                        "lines": line_count,
                        "bytes": len(payload_bytes),
                        "sha256": expected_sha,
                        "make_executable": make_executable,
                        "status": "session_closed",
                    }
                )
                return (
                    "status: session_closed\n"
                    f"path: {path}\n"
                    f"session: {session.session_id}\n"
                )
            if loop.time() >= deadline:
                break
            await asyncio.sleep(0.25)

        lines, first, _ = await _snapshot(session)
        region_start = max(0, baseline_prompt - first + 1)
        for i in range(len(lines) - 1, -1, -1):
            if lines[i].strip() == delimiter:
                region_start = i + 1
                break
        region_lines = [
            line for line in lines[region_start:] if marker not in line
        ]
        region_text = "\n".join(region_lines).strip()
        actual_sha: str | None = None
        for line in region_lines:
            if "sha256sum" in line or "shasum" in line:
                continue  # the verify command's own echo line
            hex_match = re.search(r"\b([0-9a-f]{64})\b", line)
            if hex_match:
                actual_sha = hex_match.group(1)
                break

        header = (
            f"path: {path}\n"
            f"bytes: {len(payload_bytes)}\n"
            f"lines: {line_count}\n"
            f"session: {session.session_id}\n"
        )
        audit_event: dict[str, Any] = {
            "tool": "write_file",
            "session": session.session_id,
            "path": path,
            "lines": line_count,
            "bytes": len(payload_bytes),
            "sha256": expected_sha,
            "make_executable": make_executable,
        }
        if actual_sha is not None:
            audit_event["actual_sha256"] = actual_sha

        if codes is None:
            _audit({**audit_event, "status": "timeout"})
            return (
                "status: timeout\n"
                + header
                + "note: no completion marker within the timeout. The "
                "input is queued in order, so the write may still land; "
                "check with read. If the shell is sitting at a "
                "continuation prompt (the session was not at a shell "
                "prompt when the write started), send_control C clears "
                "it.\n---\n"
                + region_text
            )
        cat_rc, chmod_rc, verify_rc = codes
        audit_event.update(
            {"cat_rc": cat_rc, "chmod_rc": chmod_rc, "verify_rc": verify_rc}
        )
        if cat_rc != 0:
            _audit({**audit_event, "status": "error"})
            return (
                "status: error\n"
                + header
                + f"note: the write command exited {cat_rc}; the file "
                "was not written, or not completely.\n---\n"
                + region_text
            )
        if make_executable and chmod_rc != 0:
            _audit({**audit_event, "status": "chmod_failed"})
            return (
                "status: chmod_failed\n"
                + header
                + f"note: the file was written, but chmod +x exited "
                f"{chmod_rc}.\n---\n"
                + region_text
            )
        if actual_sha is None:
            _audit({**audit_event, "status": "unverified"})
            return (
                "status: unverified\n"
                + header
                + f"expected_sha256: {expected_sha}\n"
                + f"note: the write succeeded but no SHA-256 could be "
                f"read back (verify exit {verify_rc}), so the content "
                "is not confirmed.\n---\n"
                + region_text
            )
        if actual_sha != expected_sha:
            _audit({**audit_event, "status": "hash_mismatch"})
            return (
                "status: hash_mismatch\n"
                + header
                + f"expected_sha256: {expected_sha}\n"
                + f"actual_sha256: {actual_sha}\n"
                + "note: the file on the machine differs from the "
                "content sent. It was left in place.\n---\n"
                + region_text
            )
        _audit({**audit_event, "status": "ok"})
        result = "status: ok\n" + header + f"sha256: {expected_sha}\n"
        if make_executable:
            result += "executable: true\n"
        return result


# Per-session snapshots for read diffing: session_id -> last seen lines.
# A line-count cursor is not enough: output can change existing screen
# lines in place (filling blank grid lines) without appending new ones,
# so read diffs the session text itself.
_snapshots: dict[str, list[str]] = {}


@mcp.tool()
async def read(session_id: str | None = None, reset: bool = False) -> str:
    """Return session output that is new since the last read of that
    session (scrollback included), and remember the new state.

    First read of a session returns its current screen. Use this to
    monitor long-running commands and daemons started with run (after a
    still_running result) or send.

    Args:
        session_id: Target session ID. Omit to use the tagged session.
        reset: If true, forget the remembered state and return the
            current screen.
    """

    async def _impl(app: iterm2.App) -> str:
        session = await _resolve(app, session_id)
        sid = session.session_id
        lines, _, _ = await _snapshot(session)

        if reset or sid not in _snapshots:
            _snapshots[sid] = lines
            start, end = await _line_span(session)
            first = max(start, end - session.grid_size.height)
            text = await _fetch_text(session, first, end)
            result = text if text else "(no output)"
            _audit(
                {"tool": "read", "session": sid, "returned_chars": len(result)}
            )
            return result

        old = _snapshots[sid]
        _snapshots[sid] = lines
        new_lines = _diff_new_lines(old, lines)
        if not new_lines:
            _audit({"tool": "read", "session": sid, "returned_chars": 0})
            return "(no new output)"
        result = "\n".join(new_lines)
        _audit({"tool": "read", "session": sid, "returned_chars": len(result)})
        return result

    return await _call(_impl)


def _diff_new_lines(old: list[str], new: list[str]) -> list[str]:
    """Lines of `new` that were added or changed relative to `old`,
    from the first difference onward. Trailing blank lines are ignored
    on both sides (they are grid padding, not content)."""
    import difflib

    def trimmed(xs: list[str]) -> list[str]:
        xs = list(xs)
        while xs and not xs[-1].strip():
            xs.pop()
        return xs

    old_t, new_t = trimmed(old), trimmed(new)
    if old_t == new_t:
        return []
    matcher = difflib.SequenceMatcher(a=old_t, b=new_t, autojunk=False)
    out: list[str] = []
    diverged = False
    for tag, _i1, _i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            if diverged:
                out.extend(new_t[j1:j2])
            continue
        diverged = True
        if tag in ("insert", "replace"):
            out.extend(new_t[j1:j2])
    while out and not out[-1].strip():
        out.pop()
    return out


@mcp.tool()
async def send(
    text: str,
    session_id: str | None = None,
    press_enter: bool = False,
) -> str:
    """Send raw text to the target session without waiting. Use for
    interactive programs, prompts, and daemons, anything where there is
    no shell command to wait for.

    Args:
        text: The text to type into the session.
        session_id: Target session ID. Omit to use the tagged session.
        press_enter: Append a carriage return after the text.
    """

    session = await _resolve_session(session_id)
    async with _session_lock(session.session_id):
        await session.async_send_text(text + ("\r" if press_enter else ""))
    _audit(
        {
            "tool": "send",
            "session": session.session_id,
            "chars": len(text),
            "preview": text[:100],
            "press_enter": press_enter,
        }
    )
    return f"Sent {len(text)} character(s) to session {session.session_id}"


_CONTROL_CODES: dict[str, int] = {
    "]": 29,  # telnet escape
    "ESCAPE": 27,
    "ESC": 27,
    "ENTER": 13,
    "TAB": 9,
}


@mcp.tool()
async def send_control(character: str, session_id: str | None = None) -> str:
    """Send a control character to the target session: a letter A-Z for
    Ctrl-<letter> (C = Ctrl-C, Z = Ctrl-Z, D = Ctrl-D, L = Ctrl-L), or
    one of: ] (telnet escape), ESC, ENTER, TAB.

    Args:
        character: The control character to send.
        session_id: Target session ID. Omit to use the tagged session.
    """

    async def _impl() -> str:
        key = character.strip().upper()
        if key in _CONTROL_CODES:
            code = _CONTROL_CODES[key]
            label = key
        elif len(key) == 1 and "A" <= key <= "Z":
            code = ord(key) - 64
            label = f"Ctrl-{key}"
        else:
            raise ValueError(
                f"Unsupported control character '{character}'. Use a letter "
                "A-Z, ], ESC, ENTER, or TAB."
            )
        session = await _resolve_session(session_id)
        async with _session_lock(session.session_id):
            await session.async_send_text(chr(code))
        _audit(
            {
                "tool": "send_control",
                "session": session.session_id,
                "character": label,
            }
        )
        return f"Sent {label} to session {session.session_id}"

    return await _impl()


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def main() -> None:
    _startup_log(
        {
            "event": "started",
            "version": __version__,
            "pid": os.getpid(),
            "argv0": sys.argv[0] if sys.argv else "",
            "cwd": os.getcwd(),
            "stdin_is_tty": sys.stdin.isatty(),
            "home_set": "HOME" in os.environ,
        }
    )
    try:
        mcp.run()
    except Exception as exc:  # noqa: BLE001 - logged, then re-raised
        _startup_log({"event": "error", "error": repr(exc)})
        raise
    finally:
        _startup_log({"event": "stopped", "version": __version__})


if __name__ == "__main__":
    main()
