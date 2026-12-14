# Claude Code 2.1.346 question screens (B1485)

Captured on 14 Dec 2026 from Claude Code 2.1.346 in a private tmux server with a throwaway HOME (`/tmp/b1485h`) and a
local fake Anthropic API that sends the AskUserQuestion calls in `asks.json`. No account or model was used. Widths
120 and 47. `.ansi` is styled (`capture-pane -e`), `.txt` plain.

2.1.346 redrew the question: "Ask · Size" (one question) or "Ask  Size ✔   Color   Submit" (several; the current tab
is bold and reversed), a last "Type something else" row, no "Chat about this" row, "[ ]"/"[✔]" boxes and an unnumbered
"Submit" row for multi-select, and one row of lower-case key hints that a narrow pane wraps or shortens.

- `ask_single_*`, `ask_single_cursor2_*` (cursor on 2), `ask_single_cursor_free_*` (cursor on the own-answer row).
- `ask_multi_*`, `ask_multi_checked1_cursor2_*` (1 checked, cursor on 2), `ask_multi_cursor_submit_*`.
- `ask_long_*`: a question that wraps, with the "│" gutter.
- `ask_two_*` (question 1 of 2), `ask_two_q2_*` (question 2, question 1 answered), `ask_two_review_*` (Submit tab).
