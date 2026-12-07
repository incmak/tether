//! Extract the non-CJK, right-to-left UnicodeWidthStr state machine from the pinned crate.
use std::collections::HashMap;

#[allow(dead_code)]
mod source {
    include!(env!("CODEX_WIDTH_TABLE_SOURCE"));

    pub fn step(ch: char, state: u16) -> (i8, u16) {
        let (width, next) = width_in_str(ch, WidthInfo(state));
        (width, next.0)
    }
}

fn main() {
    let scalars = || (0..=0x10FFFF).filter_map(char::from_u32);
    let mut states = vec![0];
    let mut state_ids = HashMap::from([(0, 0)]);
    let mut index = 0;
    while index < states.len() {
        let state = states[index];
        for ch in scalars() {
            let (_, next) = source::step(ch, state);
            state_ids.entry(next).or_insert_with(|| {
                states.push(next);
                states.len() - 1
            });
        }
        index += 1;
    }

    // Scalars with the same transitions share one class. A class is one row of the table.
    let mut classes = HashMap::new();
    let mut ranges: Vec<(u32, u32, usize)> = Vec::new();
    let mut transitions = Vec::new();
    let mut row = Vec::with_capacity(states.len());
    for ch in scalars() {
        row.clear();
        row.extend(states.iter().map(|&state| {
            let (width, next) = source::step(ch, state);
            (width, state_ids[&next])
        }));
        let class = if let Some(&class) = classes.get(&row) {
            class
        } else {
            let class = transitions.len();
            transitions.push(row.clone());
            classes.insert(row.clone(), class);
            class
        };
        let code = ch as u32;
        if let Some((_, end, previous)) = ranges.last_mut() {
            if *end + 1 == code && *previous == class {
                *end = code;
                continue;
            }
        }
        ranges.push((code, code, class));
    }
    for (start, end, class) in ranges {
        println!("{start} {end} {class}");
    }
    println!();
    for row in transitions {
        for (width, next) in row {
            let delta = u8::try_from(width + 1).unwrap();
            let next = u8::try_from(next).unwrap();
            print!("{delta:02x}{next:02x}");
        }
        println!();
    }
}
