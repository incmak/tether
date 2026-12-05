# Codex 0.172.0 queued follow-up inputs

These frames came from a throwaway Codex 0.172.0 TUI tab on Linux on
2026-12-05. Each frame uses `tmux capture-pane -e -p`. The pane is 120
columns by 40 rows except where noted.

- `queued_three.ansi` shows `say hi`, a wrapped prompt, and a prompt with
  a line break. The composer is empty.
- `queued_three_60col.ansi` shows the same queue at 60 columns.
- `after_pull_multiline_60col.ansi` shows `line one` and `line two` on
  separate composer rows after the pull-back at 60 columns.
- `queued_two.ansi` shows `say hi` and the wrapped prompt.
- `after_pull_wrapped.ansi` shows the wrapped prompt in the composer.
- `queued_paste.ansi` shows `say hi` and the first three rows of a
  1,499-character paste. The ellipsis row marks the cut.
- `after_pull_paste.ansi` shows all 14 rows of the pasted text in the
  composer.
- `queued_with_draft.ansi` shows `say hi` in the queue and `my draft` in
  the composer.
- `working_empty_queue_after_key.ansi` shows a working turn with an
  empty queue after `S-Left`.

`tmux send-keys S-Left` moves the last queued entry to the composer and
puts the cursor at the end. Line breaks stay in the composer. The key
replaces any existing draft, so Tether requires an empty composer. With
an empty queue, the key does nothing during idle and working turns,
with or without a draft.

A large bracketed paste appears as `[Pasted Content N chars]` before
Tab queues it. The queue preview and the pulled-back composer use the
text itself. Tether keeps any draft that contains `[Pasted Content ` or
`[Image #` in Codex because it cannot move the attachments to the page.

The composer wraps at `width - 3`: at 120 columns a 117-column row fits
and a 118-column row wraps (live check, 2026-12-05). The queue preview
wraps at `width - 4`: a 116-column entry row fits at 120 columns.

## Cursor traces

These checks use a 120-column pane on 2026-12-05. The captures contain
the screen rows. Read the cursor separately with
`tmux display -p '#{cursor_x} #{cursor_y}'`. Composer text starts at
`x=2` after the prompt marker or the two spaces on a continuation row.

| Draft | Key and cursor position |
| --- | --- |
| A 114-column line on row 35, then a typed break and `tail line` on row 36 | Start `(11,36)`, Home `(2,36)`, Left `(116,35)`, Home `(2,35)` |
| The same screen rows with a space in place of the typed break | Start `(11,36)`, Home `(2,35)` |
| A 117-column row with `zz` soft-wrapped onto the next row | Start `(4,36)`, Home `(2,35)` |
| One logical line over 14 rows in a 40-row pane | Start `(37,36)`, Home `(2,23)`. The rows stay in place. |
| Three logical lines with the first line wrapped over two rows | From the start, End `(14,34)`, Right `(2,35)`, End `(13,35)`, Right `(2,36)`, End `(7,36)`. This is the original end. The rows stay in place. |

Home moves to the start of the logical line. Left from there moves to
the end of the previous logical line. End moves to the end of the
logical line. Right from there moves to the start of the next one.

A blank logical line appears as a blank screen row.
`_codex_composer_end` stops at that row. Tether keeps the text in
Codex when it cannot verify the complete composer.

A wrapped row can fill the composer width exactly (117 of 120) and end
in a short word, such as `to` before `wrap`. That is a wrap at a space.
Only a word longer than the row can split without a space, so Tether
keeps the text in Codex only when the words at the break add up to more
than the row width.

Live `pull_back` runs on 2026-12-05 (Codex 0.172.0, 120 columns unless
named) returned the exact text for: one row; a wrapped row; a typed
break and a wrapped first paragraph at 60 columns; a typed break at an
ambiguous spot and its soft-wrap twin from the same screen rows; three
paragraphs with full 117-column rows. A stale `expect` and a composer
draft refused before the edit key.
