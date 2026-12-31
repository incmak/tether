# Antigravity 1.6.7: lower-case key hints

Captured on 31 Dec 2026 on a private tmux server (`capture-pane -p -e` without `-J`), in trusted scratch folders (B2000).
The folder, the account email, the home folder and the conversation id are replaced at the same width. The terminal file
links (OSC 8) are removed. The number in a file name is the pane width. The choosers were opened at 120 columns and the
pane was then resized, so the text above the chooser can show older breaks.

Against 1.6.6:

- Every key-hint row is in lower case ("↑/↓ navigate · tab amend"). "Keyboard:" keeps its capital.
- A chooser footer that is wider than the pane wraps between two hints, before the first hint that does not fit, and each
  row starts with 2 blanks. 1.6.6 and older cut it at the pane's edge.
- The queue footer reads "press ↑ to edit queued messages" (before: "Press up to edit queued messages").
- The slash menu still cuts its legend at the pane's edge.

Files:

- `four`, `two`, `denied`, `create`, `edit`, `access`, `mcp`, `url`: the choosers with the first row selected, and `_no`
  with the last row selected. `denied` is the six-row chooser after a denial.
- `create_review_*`: with "ctrl+r review", which shows while agy has an artifact to review.
- `four_30`: agy breaks the row "Requesting permission for:", so Tether refuses it.
- `queue_*`: a queued message while agy works. `menu_*`: the slash menu for `/model`.
- `panel_*`: `/model` and other panels. `trust_*`: the folder trust prompt (`_joined`: `capture-pane -J`).

Not captured on 1.6.7: the locked model and Orchestrator role hints of the model picker, `/diff` and `/plugin`.
