# Claude Code 2.1.358 captures: notices under the permission mode row (B1701)

Captured from Claude Code 2.1.358 (`claude --model haiku`) on a private tmux server (`capture-pane -p -e`). The number
in each name is the pane width. The time zone in the usage row was replaced with another of the same length.

- `focus_events_*`: "tmux focus-events off" on its own row, as Claude shows it after start.
- `usage_*`: "You've used 83% of your weekly limit". Narrow panes cut the row with "…", also before "limit".
- `usage_cut_count_*`: a background shell and a monitor. As the last part, Claude cuts the counts with no "…"
  (`1 shell, 1 monito`, `1 shell,`, `1`).
- `shell_effort_*`: a shell-mode draft with "◐ medium · /effort" under the hint, or right of it.
