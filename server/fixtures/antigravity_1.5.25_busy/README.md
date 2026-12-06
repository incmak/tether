# Antigravity busy composer captures

The captures use Antigravity CLI 1.5.25 with `agy --sandbox` on a private tmux server at 120 and 50 columns.
They replace the folder with `/workspace/agyrun` and the account email with `user@example.com`.
Both replacements are padded to the original width.

- `busy_before_send` and `busy_narrow50` show an empty composer during generation.
- `busy_draft` shows a draft during generation.
- `queued`, `queued_multiline`, `queued_long`, and `queued_narrow50` show one queued prompt and an empty composer.
