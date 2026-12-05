# Claude 2.1.336: wrapped and multi-line input drafts (B572)

Captured live on 2026-12-04 from Claude Code 2.1.336 in a 50 x 30 tmux pane, with `tmux capture-pane -e -p`
(the flags of `terminal_input.capture(styled=True)`). The banner path is shortened to `/…/probe`.

- `soft_wrap.ansi`: the one-line draft `Probe four: write a 400 word essay about forests.` Claude wraps it after `about`.
- `hard_newline.ansi`: the restored draft after Stop on the prompt `Probe four: write a 400 word essay about\nforests.`
  (typed with backslash + Enter). Its input rows are byte-identical to `soft_wrap.ansi`: the screen cannot tell a
  soft wrap from a real newline.
- `long_token.ansi`: a one-line draft with a URL longer than the row. Claude breaks the URL inside the word, with no
  space at the break.
- `unqueue_two.ansi`: Up on two queued messages. Claude puts them in its input on separate rows (`Queued A: …` wraps,
  `Queued B: short.` starts a new row).
- `history.jsonl`: this probe session's rows of `~/.claude/history.jsonl` (project path replaced). `display` is the
  input text as Claude showed it, with real newlines and paste placeholders. Claude writes a queued message here
  only when it runs.
- `transcript_queue.jsonl`: this probe session's `queue-operation` records from its transcript. Queued text appears
  here at queue time (`enqueue`).
- `transcript_up_and_stop.jsonl`: a second probe session, reduced to user, queue, attachment and api-request records
  (hook text removed). Two messages were queued (`enqueue` G, H) and left 5 s with no key: Claude wrote no `popAll`.
  The two `popAll` records appeared only after Up, so they are bound to that pull. Then Stop on a new prompt before any
  reply: Claude wrote the prompt's `user` record only after Escape, and no assistant or interrupt record followed it.
