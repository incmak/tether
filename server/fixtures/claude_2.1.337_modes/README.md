# Claude Code 2.1.337 permission-mode footers (B722, B1010)

Captured 2026-12-05 on a throwaway Tether tab: Claude Code 2.1.337, `--model claude-haiku-5-5`, in a scratch git
repository `probe-repo` on branch `master`. The tab answered one prompt (`ready`) and was idle for every capture.

Each screen has two files from the same settled screen:

- `NAME.ansi`: `tmux capture-pane -p -e` (styled).
- `NAME.txt`: `tmux capture-pane -p` (plain).

All panes are 40 rows. `*_120col` is 120 columns, `*_60col` is 60 columns (`tmux resize-window -x 60`).

## Footer rows

The last row under the input box is the mode line. The row above it is the user's custom status line
(`Haiku 5.5 | ctx … | 7d …% | probe-repo | master`; at 60 columns it ends `| probe-repo |…`).

| Files | Mode line (same at 120 and 60 columns) |
|---|---|
| `idle_manual_*` | `  ⏸ manual mode on` |
| `idle_accept_edits_*` | `  ⏵⏵ accept edits on (shift+tab to cycle)` |
| `idle_plan_*` | `  ⏸ plan mode on (shift+tab to cycle)` |
| `idle_auto_*` | `  ⏵⏵ auto mode on (shift+tab to cycle)` |

- The Shift+Tab cycle on this install is: auto → manual → accept edits → plan → auto.
- Manual mode is Claude's `default` permission mode (ask before each tool). The 2.1.337 binary lists the
  default mode with the title `Manual` and the footer text `manual mode`. Its mode line has no
  `(shift+tab to cycle)` hint.
- No screen has a notice above the input box. (An earlier take showed `tmux focus-events off · …` there; it was gone
  by the capture.)
- The 60-column screens were taken right after `resize-window -x 60`, before Tether's window-size floor put the window
  back to 120. In every pair the `.ansi` file with SGR codes removed equals the `.txt` file, so each pair is one frame.

## Sanitizing

Replacements keep the same length, so column widths do not change. The welcome banner folder is
`~/workspace/probe-00/xxxxxxxxxxxxxxxxxxxxxxxxxxprobe-repo` at 120 columns and
`~/…/workspace-00-xxxxxxxxxxxxx/probe-repo` at 60 columns.
