# Regenerate the Codex composer width tables

For a new Codex release, check the `unicode-width`, `unicode-linebreak` and `unicode-segmentation` versions in that release's
`codex-rs/Cargo.lock` and pin them in `Cargo.toml`. Check `display_width` in
`codex-rs/tui/src/width.rs` and update `src/main.rs` to match. Update the release and crate versions in
the generated header in `gen_table.py`.

Run these commands from this directory. Use a Node build with Unicode 17.0 to
generate the hyphen splitter's alphanumeric ranges for Codex's pinned Rust 1.99.1.

```sh
cargo run --release --offline > table.tsv
python3 gen_table.py table.tsv ../../server/codex_width_tables.py \
  "${CARGO_HOME:-$HOME/.cargo}"/registry/src/*/unicode-linebreak-0.1.5/src/tables.rs
```
