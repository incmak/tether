Claude Code 2.1.337 in auto mode, Sonnet 5.5, captured on 2026-12-07 in a private tmux (B1125).
The prompt asked for `echo ${(f)"$(printf 'a\nb')"}`. Auto mode's safety check showed a permission prompt with a
2:00 countdown ("⚠ Claude Code will automatically block this request in M:SS, to avoid holding up an unattended
session") and denied the call when it reached 0:00. Nobody answered the prompt.

- countdown-120: 120 columns, 1:02 left.
- countdown-last-second-120: 120 columns, 0:01 left.
- denied-120: 120 columns, 3 s later: the prompt is gone and the call reads "permission denied".
- countdown-60: 60 columns, the notice wraps onto two rows.

The folder path is replaced with ~/project.
