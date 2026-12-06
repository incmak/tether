# Antigravity queue captures

These captures use Antigravity CLI 1.5.25 with `agy --sandbox` on a private tmux server.
The panes have 120 or 50 columns and 20 or 40 rows. A stalled network proxy kept the agent busy.
The captures replace the folder with `/workspace/agyrun` and the account email with `user@example.com`.
Spaces pad both replacements to the original width.

- `h20_queued14` and `h20_queued15` show the spinner above the queue.
- `h20_queued16` shows the queue after the spinner scrolls off. From `h20_queued17` on, each send scrolls the oldest row off.
- `h40_queued14` shows the spinner, tip, and full queue.
- `h40_queued10_no_hint_w120` shows a queue footer with no send hint on the last queued row and no model in the footer.
