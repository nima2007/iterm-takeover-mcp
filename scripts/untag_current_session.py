"""iTerm2 Scripts-menu helper: disable iterm-takeover-mcp control
for the current session.

Install: copy this file to
    ~/Library/Application Support/iTerm2/Scripts/untag_current_session.py
Then, in iTerm2: Scripts > untag_current_session. It sets
user.mcp_enabled=false on the current session and clears the pane's
"MCP" badge (by typing the badge-clearing printf into the pane, so
run it at a shell prompt). Afterwards the MCP server refuses to
drive the session again until you re-enable it.
"""

import iterm2

CLEAR_BADGE_CMD = "printf '\\033]1337;SetBadgeFormat=%s\\007' \"\"\r"


async def main(connection):
    app = await iterm2.async_get_app(connection)
    window = app.current_terminal_window
    if window is None or window.current_tab is None:
        return
    session = window.current_tab.current_session
    if session is not None:
        await session.async_set_variable("user.mcp_enabled", "false")
        await session.async_send_text(CLEAR_BADGE_CMD)


iterm2.run_until_complete(main)
