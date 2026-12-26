# Claude Code 2.1.358 reply text captures

Captured from Claude Code 2.1.358 (`claude --model haiku`) on a private tmux server (`capture-pane -p -e`) at 120x40
and 48x40 (B1290), and at 60x40 (B1698). Workspace paths are replaced with `/workspace/probe-repo` and OSC 8 terminal links are stripped.

While Claude writes reply text it shows no spinner row. The session registry reads `busy` in all of these frames.
- `text_*`: an empty input box. The mode row shows `esc to interrupt`, then `← for agents` for the first seconds
  (`text_agents_*`), or after the task count and cut at the pane edge (`text_task_48`).
- `draft_*`, `shell_draft_*`: a typed draft hides the hint.
- `*_notice_*`, `*_effort_*`: the first seconds of a session, with the tmux focus-events notice or the effort badge under
  the mode row.
- `pill_*`: Down moved the focus to the tasks pill. Claude still writes, but Escape only leaves the pill.
- `bypass_*`, `dontask_*`: the same frames in bypass permissions and don't ask mode (B1698). `*_task_*` has a background
  shell. At 48 columns Claude puts the `…` directly after `esc to interrupt` (`bypass_text_48`).

No turn runs in these frames:
- `ended_*`: after a turn, with a background shell (`ended_task_120`) or a draft that reads `esc to interrupt` (`ended_draft_*`).
- `interrupted_*`: just after Stop, with the draft kept.
- `quote_120`: Claude's reply repeats the mode row with the hint.
- `prompt_*`: an open permission prompt.
- `bypass_*`, `dontask_*`: before the first turn (`*_fresh_*`), and the `ended`, `interrupted` and `quote` frames of
  these modes.
