// Prints one line per Unicode scalar value for gen_table.py:
// Code point, Codex width, joins, linker, prepend, breakable space, jamo, break class.
use std::io::{self, Write};
use unicode_linebreak::break_property;
use unicode_segmentation::UnicodeSegmentation;
use unicode_width::UnicodeWidthStr;

// codex-rs/tui/src/width.rs display_width in Codex CLI 0.172.0.
fn display_width(text: &str) -> usize {
    UnicodeWidthStr::width(text) + text.chars().filter(|ch| matches!(ch, '\u{FF9E}' | '\u{FF9F}')).count()
}
fn one(s: &str) -> bool { s.graphemes(true).count() == 1 }
fn breakable(ch: char) -> bool { ch.is_whitespace() && !matches!(ch, '\u{a0}' | '\u{2007}' | '\u{202f}') }

fn main() {
    let out = io::stdout();
    let mut out = out.lock();
        for cp in 0u32..=0x10FFFF {
            let line_break = break_property(cp) as u8;
            // Keep the break class for surrogates without adding them to the scalar tables.
            if (0xD800..=0xDFFF).contains(&cp) {
                writeln!(out, "{cp}\t1\t0\t0\t0\t0\t-\t{line_break}").unwrap();
                continue;
            }
            let Some(c) = char::from_u32(cp) else { continue };
            let s = c.to_string();
            let w = display_width(&s);
            let join = one(&format!("a{c}"));
            let linker = join && one(&format!("\u{915}{c}\u{915}"));
            let prepend = one(&format!("{c}a"));
            // Hangul-style classes (Unicode 16 also gives them to Kirat Rai): L, V, T, LV or LVT.
            let plain = !join && !prepend;
            let l = plain && one(&format!("{c}\u{1100}"));
            let t = plain && one(&format!("\u{AC01}{c}"));
            let v = plain && !t && one(&format!("\u{1161}{c}"));
            let syl = plain && !l && !v && !t && one(&format!("\u{1100}{c}"));
            let class = if l { 'L' } else if v { 'V' } else if t { 'T' } else if syl { 'S' } else { '-' };
            writeln!(out, "{cp}\t{w}\t{}\t{}\t{}\t{}\t{class}\t{line_break}",
                     join as u8, linker as u8, prepend as u8, breakable(c) as u8).unwrap();
        }
}
