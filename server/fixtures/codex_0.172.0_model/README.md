# Codex 0.172.0 composer and model captures

The first four captures come from the Codex canary runs on 2026-12-04. The review draft comes from the reviewer incident on 2026-12-07. Paths were scrubbed with same-length replacements to preserve wrapping.

- `fresh_default_120.ansi` and `fresh_default_60.ansi` show the empty composer before the first turn. The footer shows `default` effort.
- `effort_wrapped_60.ansi` shows the reasoning level card with detail text that wraps at 60 columns.
- `redraw_after_switch_60.ansi` shows a clipped and indented footer during a model switch. The composer must refuse this frame.
- `review_pointer_draft_120.ansi` shows a wrapped review pointer, a blank row, and a Tether delivery ID. Only the status and warning rows appear below the draft.
- `effort_details_120.ansi` is a live capture of 2026-12-07 (private tmux, 120 columns): the reasoning level card with each detail on one row and More reasoning as the current level.
- `limit_notice_draft_120.ansi` is a live capture of 2026-12-07 (B1172 test tab, 120 columns): an unsent Tether review request with the right-aligned "⚠ weekly limit: 25% left · /status" notice over the composer and the `fast` speed in the footer.
- `limit_notice_draft_60.ansi` is the same kind of capture at 60 columns (private tmux, after one finished turn). The notice drops its "· /status" tail.
