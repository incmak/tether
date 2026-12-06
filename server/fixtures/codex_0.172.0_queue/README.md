# Codex 0.172.0 pending inputs and queued follow-ups

These frames came from throwaway Codex 0.172.0 TUI tabs on Linux.
Each frame uses `tmux capture-pane -e -p`. The panes are 40 rows high
except where noted. The steer captures use 100 columns and the
queue and pull-back captures from 2026-12-05 use 120 columns, except
for the files marked `60col`.

- `steer_pending.ansi` shows a pending steer during a streaming reply.
  There is no queue edit hint.
- `steer_long_and_queued.ansi` shows a steer that wraps onto three rows
  and fits without an ellipsis. A queued follow-up and the edit hint follow it.
- `steer_and_queued.ansi` shows a pending steer and a queued follow-up.
  The text of the pending steer starts with `rejected`.
- `steer_and_queued_60col.ansi` shows the same inputs at 60 columns.
  The pending steer header wraps onto a second row.
- `rejected_and_queued.ansi` shows a rejected steer and a queued follow-up.
  A detail row follows the `Compacting context` status.
- `rejected_and_queued_60col.ansi` shows the same inputs at 60 columns.
- `rejected_cut_url.ansi` shows two rejected steers and no edit hint.
  The first steer has an ellipsis after three rows. The second steer has
  an OSC 8 link whose visible URL ends at the pane edge.
- `rejected_cut_url_60col.ansi` shows the same steers at 60 columns.
  The pane edge cuts the URL earlier.
- `rejected_clipped_14rows.ansi` shows a pane with 14 rows. The preview
  loses the last line of the second steer and all of the third steer.
- `queued_after_steers_60col.ansi` shows only a queued follow-up and the
  edit hint at 60 columns.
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

A steer sent while Codex streams a long reply stays pending for about one
second. Steers sent during `/compact` or `/review` wait as rejected steers
until the turn ends. Codex runs a `sleep` tool call in a background
terminal and accepts the steer at once.

In a live sweep from 40 to 8 rows, the bottom pane filled the screen before
Codex started to cut rows from the bottom of the preview. In every clipped
frame, the status occupied screen row 0. In every frame with a row above
the status, the preview was complete.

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

## What the screen shows and what Tether does with it

Live checks on Codex 0.172.0, 2026-12-05. Repeat them after a Codex
update (AGENTS.md, terminal screens).

- Indentation shows in the composer: `def f():`, a typed break and
  `    return 1` draw `› def f():` and `      return 1` (the 2-column
  prefix and 4 spaces). Tether keeps any text with an indented row in
  Codex, because a tab at the start of a row cannot be told from a space.
- A tab draws as one space in the composer and as nothing in the queue
  preview: the paste `tab<TAB>here  two` shows `› tab here  two` and
  `↳ tabhere  two`. Both use the same SGR as typed text. Tether compares
  the composer rows with the preview rows of the entry (whitespace at row
  ends aside), so a tab that the preview shows makes it keep the text.
- An entry that the preview cuts (a `    …` row or a clipped token) goes
  back to Codex's input box. Tether does not copy it, because a tab past
  the cut cannot be checked.
- Codex breaks a line after a hyphen with no space: `'word ' * 22 +
  'well-known tail'` at 120 columns draws rows ending `well-` and
  `known tail`. Its textarea uses textwrap defaults (Unicode line
  breaking and the hyphen splitter, `textarea/wrapping.rs` in the Codex
  source), so it can also break after `/` and between CJK characters.
  Tether turns a confirmed wrap into a space only between characters
  that have no line-break opportunity without a space
  (`_wrap_requires_space`: ASCII letters and digits, `,.:;` before a
  letter, `)]` before a letter or digit, a letter or digit before `([`,
  a straight quote next to ASCII). Other breaks keep the text in Codex.
- A wrapped row can fill the composer width (117 of 120) and end in a
  short word, such as `to` before `wrap`. That is a wrap at a space.
  `_split_word` keeps the text only when a word longer than the row could
  have been split there.
- Whitespace at a soft-wrap point hangs past the row edge, and tmux trims
  it. A double space or a tab exactly at a wrap comes back as one space.
  Every draft of two or more rows gets the cursor probe, so a space run
  that looks like a short row and a typed break is caught as a wrap and
  kept.
- At 40 rows the composer shows at most 24 rows. With 23 or more rows the
  footer leaves the screen, so the composer does not verify. From 25 rows
  it scrolls and its first row ends with `↑`. Tether keeps such text.
- `clear_draft` takes about 95 ms per line (20 lines: 1.89 s). Tether
  stops before the edit key, a probe key or the clear when 4 s have passed
  since the request arrived (the page waits 10 s). Once the clear starts,
  the page always gets the text.

## Live `pull_back` runs (Codex 0.172.0, 2026-12-05)

The 120-column runs used commit 78d9eb0a. The 60-column runs used commit
475755d3, which adds the probe of every multi-row draft (35e6e6ae). The
120-column multi-row cases have ambiguous breaks, so they were probed on
both commits.

| Pane | Case | Result |
| --- | --- | --- |
| 120 columns | Typed break where the row ends near the edge | Returned with `\n` |
| 120 columns | The same rows with a space instead of the break | Returned with a space |
| 120 columns | Indented second line | Kept in Codex |
| 120 columns | Tab in the text | Kept in Codex |
| 120 columns | Wrap after `well-` | Kept in Codex |
| 120 columns | One row, `say hi` | Returned |
| 60 columns | Typed break before `tail line` where the row ends near the edge | Returned with `\n` |
| 60 columns | The same with a space (soft-wrap twin) | Returned with a space |
| 60 columns | Indented second line | Kept in Codex |

Before the edit key, a stale `expect` and a composer draft are refused
with no key press.
