# Claude Code 2.1.346 screens (B1485)

Captured on 14 Dec 2026 from Claude Code 2.1.346 in a private tmux server with a throwaway HOME (`/tmp/b1485h`) and a
local fake Anthropic API that scripts the tool calls. No account or model was used. Widths: 120 and 47 columns.
Each frame is kept as `.ansi` (styled, `capture-pane -e`) and `.txt` (plain).

2.1.346 writes key names in lower case ("esc to close", "enter/space to close") and leads the Bash permission footer
with Tab ("tab to amend · esc to cancel").

- `bash_permission_*`: Bash permission card for `mkdir -p out1 && sleep 120`, default mode.
- `permissions_allow_120`, `permissions_ask_selected_120`: `/permissions`, Allow tab and Ask tab with a row selected.
- `btw_answer_*`: `/btw test` with a finished answer.
- `tasks_list_two_*`: `/tasks` with two background shells. At 47 columns Claude drops the "↑/↓ to navigate" hint.
- `tasks_detail_one_*`: `/tasks` detail of one shell. At 47 columns "enter/space to close" wraps.
