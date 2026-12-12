# Codex 0.177.3 composer frame

These screens came from throwaway Codex 0.177.3 TUI tabs in tmux on Linux (B1323).

In tmux, Codex 0.177.3 draws a full-width rule (`────`) directly above and below
the `›` input box. Codex 0.172.0 left those two rows blank. Draft continuation
rows stay indented by 2 columns, so a draft row that starts with `────` is
content, not the frame (`draft3-120`).

- `idle-120`, `idle-60`: an idle tab after a reply.
- `draft-blanks-120`, `draft3-120`, `draft-60`: drafts with blank rows, a `────`
  row, and a row that wraps at 60 columns.
- `slash-model-120`, `slash-model-60`: `/model` typed, the slash menu above the frame.
- `model-menu-120`, `model-menu-60`: the open `/model` list. It shows a `↓` scroll
  mark, as in Codex 0.170.0. The chat menu card shows rows 1-8 under their real numbers (B1329).
- `working-120`, `working-draft-120`, `queued-120`: a working tab, a draft while
  it works, and a message queued with Tab (`shift+←` edits it).
- `canary-composer-120`, `canary-composer-60`: the canary tab that first refused.
- `draft-blank-only-120`: two Ctrl+J newlines in an empty composer. The frame holds three input rows and no
  text. Tether treats it as a draft: send and pull-back refuse it, and Clear empties it (B1323 review r2 #4).
- `draft-space-only-120`: one typed space in an empty composer. Codex drops the placeholder and shows a bare
  prompt row. Tether treats it as a draft too: send and pull-back refuse it, and Clear empties it (B1323 review r3 #5).

Private folders, worktree names and canary run IDs were replaced with synthetic paths of the same width
(`~/work/sample-wt/x9999-codex-0177-screen`, `~/.sample/codex-canary/work-20000101-000000-00000000`),
so the footer wraps the same way (B1323 review r1 #5).
