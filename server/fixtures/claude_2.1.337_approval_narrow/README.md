# Claude Code 2.1.337 Bash permission dialog, 50 columns

Captured 2026-12-05 by the B679 live probe in a private tmux server.

- `permission_50_plain.txt`: `tmux capture-pane -p` (the respond_approval path).
- `permission_50_styled_plain.txt`: `capture-pane -e -p` then `prompt_actions.plain` (the live_status path).

The two differ only in trailing spaces at a style boundary. The approval id must be the same for both.
The folder path is replaced with `/workspace/probe123` (same length).
