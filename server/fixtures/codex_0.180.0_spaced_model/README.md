# Codex model names with a space (B1668)

Real Codex TUI tabs in a private tmux, with their own CODEX_HOME, a dead local model endpoint and throwaway folders in
`/tmp`. No path was changed.

Codex 0.180.0 draws every catalog name `GPT-<version>-X` with spaces: `GPT-6.2 Sol` (`tui/src/model_catalog.rs`,
`format_model_display_name`). Codex 0.177.3 draws the catalog name as it is, and one name has a space: `GPT-6.1 Terra`.
Receipts keep the slug: `gpt-6.2-sol`.

- `idle-120`, `idle-60`: a fresh 0.180.0 tab. At 60 columns the folder wraps to a second footer row.
- `idle-0177-120`, `idle-0177-60`: a fresh 0.177.3 tab with `GPT-6.1 Terra`.
- `lookalike-120`, `lookalike-60`: a 0.180.0 draft of 4 lines (`keep this`, a blank line, a copy of the status row, a
  copy of the hint row). All of it is unsent text.
- `switched-120`, `switched-60`: after Tether switched the model and effort with `/model`, with Codex's receipt.
