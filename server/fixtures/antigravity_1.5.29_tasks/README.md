# Antigravity 1.5.29 task, step-checklist, busy, and permission captures

The captures use Antigravity CLI 1.5.29 on a private tmux server at 120 and 50 columns.
The workspace path is scrubbed to `/workspace/agyrun` and the account email to `test.user@example.com` (same width).

- `idle_1_task_*`, `idle_1_long_task_*`, `idle_3_tasks_*`, `idle_5_tasks_120`: idle composers above 1, 3, and 5 running background tasks (with 5 tasks capped at 3 visible rows plus `  ↓ 2 more`, and the `... · N task(s) · /tasks` footer at 120 columns).
- `busy_no_tasks_*`, `busy_turn_with_tasks_*`, `busy_queued_with_tasks_*`: busy turns with and without running tasks, tips, and queued messages.
- `busy_steps_no_tasks_*`, `busy_steps_queued_*`, `busy_3_tasks_*`, `busy_10steps_5tasks_120`: busy turns with `update_steps` checklists (`  ⎿  ` header, `✓`/`–`/`✗`/`●`/`○` glyphs, optional `     ⋮ N more` overflow row) above the composer, with and without queued rows and background tasks.
- `overlay_tasks_*`: the `/tasks` panel while a background task is running (`... · 1 task(s) · /tasks` status footer).
- `permission_*`: real `"Requesting permission for: ... Run this command?"` 4-option command approvals in default mode.
