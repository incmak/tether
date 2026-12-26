# Antigravity 1.6.0 chooser captures

Captured on 17 Dec 2026 on a private tmux server (`capture-pane -p -e` without `-J`), in a trusted scratch folder.
The folder and the account email are replaced at the same width. The terminal file links (OSC 8) are removed.

agy 1.6.0 adds an Agent View and a counter. While a chooser is open, its last row ends with
`⚑ 1 needs you · alt+[ agents`. The rest of each chooser is as in 1.5.30 to 1.5.32.

- From 85 columns the text follows the mode, model and effort. From 80 columns down it takes their place.
- Below 43 columns agy cuts `esc to cancel` to keep the new text whole (`command_four_42`). At 30 columns no hint is
  left. At 29 and 28 columns the two-space gap goes too, and Tether keeps the card read-only for Approve.
- Two agy programs that both wait each show 1. An idle composer, a working turn and the slash menu do not show it.

Files, at 120 and 50 columns: `create`, `edit` and `access` (auto mode, `.env`), `command_four` and `command_short`
(`--mode accept-edits`), `mcp` (a test server `tetherprobe` with one tool, `noop`) and `url`
(`browser_navigate` to `http://127.0.0.1:9/o1`). `command_four_43`, `_42`, `_30` and `_28` are one chooser in a pane
resized to that width.

Checked live on 1.6.0 (O1): the real `/mobile/api/approval` handler (in process, private tmux) answered Yes and No on
each of the seven choosers at both widths.
