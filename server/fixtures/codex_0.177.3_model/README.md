# Codex 0.177.3 model and effort picker

These screens came from a throwaway Codex 0.177.3 TUI tab in tmux on Linux, on 2026-12-12 (B1337, B1329).
The folder path in the footer is replaced with a made-up path of the same length.

- `effort-astra-120`, `effort-astra-60`: the effort step for GPT-6.3-Astra. It lists Persistent, a new effort,
  and "More reasoning…" (Max and Ultra). The hint row is `enter default · s session · esc back`.
- `models-top-*`: the `/model` list. Codex shows 8 of its 9 models with a `↓` mark below row 8.
- `models-at-8-*`, `models-at-9-*`, `models-back-at-2-*`: the cursor on row 8, then row 9 (the list scrolls:
  `↑` above row 2, no `↓`), then back on row 2 (the list stays on rows 2-9).
- `models-open-at-9-*`: `/model` opened while GPT-5.6-Luna (row 9) is current. It opens on rows 2-9 with `↑`.
- `settle-max-before-60`, `settle-max-animation-60`, `settle-max-after-60`: the footer after a change to max.
  The old footer shows first, then Codex replaces it with a 2.5 s "M A X" animation, then the new footer.
