Claude Code 2.1.358, auto mode, 120 columns, captured in a private tmux (B1678).

A test `ask` rule raised a permission dialog for `printf b1678; sleep 20`. A test PermissionRequest hook stayed open,
as the ask bridge does.

- `dialog.txt`: the dialog waits for an answer. Claude shows no input box and no spinner row.
- `approved_running.txt`: Enter approved the call in the terminal and the command runs. The spinner row names the hook
  that is still open before the time. Claude writes no transcript record and runs no hook until the command ends.
- `approved_running_50.txt`, `approved_running_40.txt`: the same state in split panes 50 and 40 columns wide. Claude
  wraps the spinner row over two and three rows.
- `hook_before_dialog.txt`: a removal check stopped a call while a second call ran beside it. Claude waits for the hook
  and draws no dialog until the hook ends. Paths are shortened. The spinner row looks the same as in
  `approved_running.txt`, so that row alone does not prove an answer.

With one hook, the same row reads `(running PermissionRequest hook · 2s · ↓ 57 tokens)`.
