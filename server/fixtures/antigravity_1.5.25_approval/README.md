# Antigravity command approval captures

The captures use Antigravity CLI 1.5.25 with `agy --sandbox` on a private tmux server at 120 and 50 columns
(`capture-pane -p -e`). The agent was asked to run `sleep 2`.
They replace the folder with `/workspace/agyrun` and the account email with `user@example.com`.
Both replacements are padded to the original width.

- `command_120` and `command_50` show the "Run this command?" chooser with the cursor on `1. Yes, run command`.
  At 50 columns rows 2 and 3 wrap.
