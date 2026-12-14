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
- `trust_*`: the folder-trust card at first start in a new folder (B1482, from `claude_screen_canary.py`). The folder
  sat inside a folder with a `.git` entry, so the card names "the repository". `/srv/user` replaces the home folder
  (same length, so the wrap is unchanged).
- `canary_permission_*`: the Bash permission card the screen canary opens (`mkdir -p canary-out && true`), same scrub.
