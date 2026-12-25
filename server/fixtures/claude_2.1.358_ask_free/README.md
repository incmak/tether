# Claude Code 2.1.358 own-answer row (B1733)

Real captures from 25 Dec 2026 (`capture-pane -e`), cut to the card: from the top rule down. The calls are in
`asks.json`. The URL answer is
`Please use medium, see https://example.com/a/very/long/path/that/does/not/fit/in/one/row/of/a/narrow/pane ok`.

- `empty_120`: cursor on the empty row, placeholder "Type something else".
- `typed_120`, `typed_47`: the answer in the row. At 47 columns it wraps and breaks the URL mid-word.
- `typed_cursor3_47`: the same answer with the cursor moved up to option 3.
- `multi_empty_120`, `multi_typed_120`: multi-select question 1 of 2, before and after typing.
- `two_q2_typed_120`: single-select question 2 of 2 with a typed answer.
- `multi_wrapped_120`, `multi_typed_47`, `multi_one_typed_47` (26 Dec, B1742): a typed answer on a multi-select
  question. It ticks its row. `multi_one_typed_47` is a call with one question, so the control reads "Submit".
- `multi_last_empty_120`, `multi_last_typed_120`, `multi_last_empty_47`: multi-select question 2 of 2. The control
  reads "Next": a review follows.
- `multi_review_120`, `multi_review_47`: that review screen. Tether shows the answers and submits or cancels (B1773).
- `multi_review_unanswered_120`, `multi_review_long_47`, `multi_review_note_120` (B1773): a skipped question, a long
  own answer, and a "Note:" row under an answer.
- `multi_review_short_47`: a 47x13 pane scrolled the screen. Tether cannot read it and presses no key.

Past the pane height the card scrolls ("↑ N more lines") and Tether cannot read it, so a long answer is refused first.
