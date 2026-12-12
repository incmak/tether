# Antigravity Stop captures (B911)

The captures use Antigravity CLI 1.5.25 with `agy --sandbox` on a private tmux server at 120 and 50 columns.
They replace the folder with `/workspace/agyrun` and the account email with `user@example.com`.
Both replacements are padded to the original width.

- `idle_start` shows the empty composer after start. Stop must refuse.
- `idle_draft` shows a typed draft before Enter. Stop must refuse: Escape would change the draft.
- `working` shows a generating turn. Stop sends Escape.
- `idle_after_stop` shows the composer after Stop interrupted the turn.
