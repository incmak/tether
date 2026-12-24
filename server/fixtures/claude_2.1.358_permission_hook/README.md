Claude Code 2.1.358, auto mode, 120 columns, captured in a private tmux (B1678).

A test `ask` rule raised a permission dialog for `printf b1678; sleep 20`. A test PermissionRequest hook stayed open,
as the ask bridge does.

- `dialog.txt`: the dialog waits for an answer. Claude shows no input box and no spinner row.
- `approved_running.txt`: Enter approved the call in the terminal and the command runs. The spinner row names the hook
  that is still open before the time. Claude writes no transcript record and runs no hook until the command ends.

With one hook, the same row reads `(running PermissionRequest hook · 2s · ↓ 57 tokens)`.
