# Claude Code 2.1.337 idle screens (B577 Sleep, R8)

Live captures from a throwaway tab in a folder named `project`, 2026-12-05, `tmux capture-pane -e -p`.
The banner folder is replaced with `~/project`. The footer is a custom status line that ends with the folder name.

- `idle_120col.ansi`: idle after one reply, 120 columns.
- `idle_60col.ansi`: the same tab at 60 columns. Sleep ran from this width and freed the agent.
- `draft_60col.ansi`: the same tab at 60 columns with `keep this draft` typed and not sent. Sleep must refuse.
