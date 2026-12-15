# Antigravity 1.5.31 working mode captures

Captured from Antigravity CLI 1.5.31 (`agy --sandbox --model gemini-4-neon --effort low`) on a private tmux server
(`capture-pane -p` and `capture-pane -p -e`) at 120x40 and 50x40 during an active generation turn (B1508).
Account emails and paths are replaced with `user@example.com` and `/workspace/repo`, and OSC 8 terminal links are stripped.

- `working_{auto,plan,default,accept_edits}_120`: Shift+Tab cycles all four modes while working (`esc to cancel` footer).
- `working_draft_{auto,plan}_120`: Shift+Tab cycles modes while working with an unsent draft and keeps the draft intact.
- `working_queued_{auto,plan}_120`: Shift+Tab cycles modes while working with a queued message (`  Press up to edit queued messages` footer).
- `working_plan_50`: 50-column working screen without a queued message still shows `plan · Gemini 4 Neon · low`.
- `working_queued_50`: 50-column working screen with a queued message drops the mode status text; Tether must refuse it.
