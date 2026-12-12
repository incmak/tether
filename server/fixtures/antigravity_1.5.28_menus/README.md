# Antigravity 1.5.28 menu, picker, and status captures (B1304)

Captured from Antigravity CLI 1.5.28 in a private tmux server at 120 and 50 columns without sending a prompt to the model.
Account emails are replaced with `user@example.com`, workspace paths with `~/workspace/project`, log timestamps with `20260101_000000.log`, and installed skill rows with `/example-skill-1`.

- `<model>_<effort>_<mode>_idle_w{120,50}.ansi`: idle composer and footer status column across all four modes (`auto`, `plan`, `default`, `accept_edits`) for `Gemini 4 Neon` (`low`, `medium`, `high`, `xhigh`), `Gemini 4 Carbon` (`medium`), and `Gemini 4 Hydrogen` (`high`). At 50 columns in `accept-edits` mode, `agy` omits the status column beside `? for shortcuts` when the two would not fit with a 2-space gap.
- `neon_high_<mode>_draft_w{120,50}.ansi`: plain composer with `/rename b1304 probe` (no menu open), showing the right-aligned status column in each mode.
- `neon_high_auto_slash_w{120,50}.ansi`: bare `/` slash menu open in `auto` mode with `esc to cancel` and `auto · Gemini 4 Neon · high`.
- `neon_high_{auto,plan,accept_edits}_help_menu_w{120,50}.ansi` and `neon_medium_accept_edits_help_menu_w50.ansi`: `/help` slash menu open. At 50 columns, `accept-edits · Gemini 4 Neon · high` fits with an exact 2-space gap after `esc to cancel`, while `accept-edits · Gemini 4 Neon · medium` omits the status column and shows `esc to cancel` alone.
- `neon_high_auto_model_menu_w120.ansi`: `/model` slash menu open in `auto` mode.
- `neon_high_auto_model_picker_w{120,50}.ansi` and `neon_medium_accept_edits_model_picker_w50.ansi`: `/model` Switch Model picker open with effort slider and status footer.
- `neon_high_auto_help_panel_w{120,50}.ansi`: `/help` panel open with status footer.
