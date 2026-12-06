# Regenerate the Codex composer width tables

For a new Codex release, check the `unicode-width` and `unicode-segmentation` versions in that release's
`codex-rs/Cargo.lock` and pin them in `Cargo.toml`. Check `display_width` in
`codex-rs/tui/src/width.rs` and update `src/main.rs` to match. Update the release and crate versions in
the generated header in `gen_table.py`.

Run these commands from this directory.

```sh
cargo run --release > table.tsv
python3 gen_table.py table.tsv ../../server/codex_width_tables.py
```
