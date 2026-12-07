"""iTerm2 Scripts-menu helper: enable the current session for
iterm-takeover-mcp control.

Install: copy this file to
    ~/Library/Application Support/iTerm2/Scripts/tag_current_session.py
Then, in iTerm2: Scripts > tag_current_session. It sets
user.mcp_enabled=true on the current session — the mark the MCP
server requires before it will drive a session. Only you can run
this; the MCP server itself has no way to set the mark.
"""

import iterm2


async def main(connection):
    app = await iterm2.async_get_app(connection)
    window = app.current_terminal_window
    if window is None or window.current_tab is None:
        return
    session = window.current_tab.current_session
    if session is not None:
        await session.async_set_variable("user.mcp_enabled", "true")


iterm2.run_until_complete(main)
