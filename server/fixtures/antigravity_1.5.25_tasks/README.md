# Antigravity background task captures

The captures use Antigravity CLI 1.5.25 on a private tmux server at 120, 50 and 40 columns.
The workspace is `/workspace/agyrun`. The account email is `user@example.com`, padded to the original width.
Task log links use `/redacted` for the home path and an all-zero UUID for the brain directory.
Both replacements keep the original length, including where the UUID spans two rows.

- `idle_*` shows an idle composer above one or two running tasks. Antigravity truncates long commands with `...` instead of wrapping them.
- `working_*` shows a working composer above running tasks, including the turn Antigravity starts when a task finishes. The finished task leaves the panel.
- `overlay_*` shows the `/tasks` overlay at 120 and 40 columns.
