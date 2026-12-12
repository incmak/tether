# Antigravity MCP tool call captures

The captures use Antigravity CLI 1.5.30 (auto mode, Gemini 4 Neon) on a private tmux server (`capture-pane -p -e`),
in a trusted scratch folder with a test MCP server `tetherprobe` that has one tool, `noop`. The agent was asked to
call the tool with `call_mcp_tool`.
They replace the folder with `/workspace/agyrun` and the account email with `user@example.com`.
In the banner both replacements are padded to the original width. In other rows they are not.
The terminal file links (OSC 8) are removed; their visible text stays.

agy asks "Allow calling this tool?" under the `MCP` title, a rule and the `server/tool` heading, with six rows:

1. `Yes, allow tool call`
2. `Yes, and always allow tool 'server/tool' in this conversation`
3. `Yes, and always allow tool 'server/tool' (Persist to settings.json)`
4. `No, deny tool call`
5. `No, and always deny tool 'server/tool' in this conversation`
6. `No, and always deny tool 'server/tool' (Persist to settings.json)`

The footer is `↑/↓ Navigate · tab Amend`. The agent arguments are not on the screen.

- `mcp_120` and `mcp_50`: the chooser with row 1 selected. At 50 columns rows 2, 3, 5 and 6 wrap; the wrapped
  rows start at the left edge.
- `mcp_row4_50` and `mcp_row6_50`: the same chooser after Down 3 and Down 5 times: row 4 or row 6 is selected.
- `mcp_review_120`: the footer ends with ` · ctrl+r Review` while agy has an artifact to review.
- `mcp_long_50`: a tool with a long name (`noop_with_a_long_name_for_wrap_checks`). The heading wraps over two rows,
  so Tether keeps it read-only.
- `mcp_short_120x14`: a 14-row pane. agy drops the `MCP` title, so Tether keeps it read-only.
- `mcp_two_first_120` and `mcp_two_second_120`: one turn with two calls to the same tool. The second chooser looks
  the same as the first; Tether gives it a new id because the transcript grew.

Tether answers row 1 (Allow once) and row 4 (Deny) only. Rows 2, 3, 5 and 6 change standing permissions (row 3 and
row 6 write agy settings), so the card sends them to the terminal. Any other variant of this screen gets no keys.
