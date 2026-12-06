# Codex 0.172.0 composer width vectors

Each JSONL record contains the input `text`, the exact `cells` used by graphemes that contain non-whitespace,
and the actual composer `rows` at widths `43` and `120`. Hand-picked records have `curated: true`.
The `run` field names the joining class repeated in a long-run record.
The harness in the B350 work notes measures these values with the Codex 0.172.0 composer code.

The `wrap_vectors.jsonl` file holds synthetic inputs and their complete Rust oracle row lists at composer widths 10, 40 and 117.
The `scrolled-w120-*.ansi` and `scrolled-w43-*.ansi` files capture live drafts at terminal widths of 120 and 43 cells.
