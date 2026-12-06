import ast
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from tempfile import TemporaryDirectory
import textwrap

rows = [line.split('\t') for line in open(sys.argv[1]).read().splitlines()]
def ranges(pred, value=lambda r: None):
    out = []
    for r in rows:
        cp = int(r[0])
        if not pred(r):
            continue
        v = value(r)
        if out and out[-1][1] == cp - 1 and out[-1][2] == v:
            out[-1][1] = cp
        else:
            out.append([cp, cp, v])
    return out
# surrogates are absent from the dump; ranges break across them, which is harmless
width = ranges(lambda r: r[1] != '1', lambda r: int(r[1]))
join = ranges(lambda r: r[2] == '1')
linkers = [int(r[0]) for r in rows if r[3] == '1']
prepends = [int(r[0]) for r in rows if r[4] == '1']
white = [int(r[0]) for r in rows if r[5] == '1']
jamo = ranges(lambda r: r[6] != '-', lambda r: repr(r[6]))
print(len(jamo), len(width), len(join), linkers, [hex(c) for c in white], file=sys.stderr)
def fmt(name, items, third):
    body = ', '.join((f'(0x{a:X}, 0x{b:X}, {v})' if third else f'(0x{a:X}, 0x{b:X})') for a, b, v in items)
    return f'{name} = (\n' + textwrap.fill(body, 116, initial_indent='    ', subsequent_indent='    ') + ',\n)\n'


def line_break_tables(source):
    tables = source.read_text()
    shared = source.with_name('shared.rs').read_text()
    pair_table = ast.literal_eval(re.search(r'(?m)^static PAIR_TABLE:[^=]+=\s*(\[.*\]);$', tables)[1])
    constants = {}
    for rust, python in (('ALLOWED_BREAK_BIT', 'ALLOWED_BREAK_BIT'),
                         ('MANDATORY_BREAK_BIT', 'MANDATORY_BREAK_BIT'),
                         ('sot', 'START_OF_TEXT'), ('eot', 'END_OF_TEXT')):
        constants[python] = int(re.search(rf'(?m)^const {rust}: u8 = (\w+);$', shared)[1], 0)
    variants = re.search(r'pub enum BreakClass \{(.*?)\}', shared, re.S)[1]
    variants = re.findall(r'(?m)^    (\w+),$', variants)
    constants['ZERO_WIDTH_JOINER'] = variants.index('ZeroWidthJoiner')
    assert len({len(row) for row in pair_table}) == 1 and len(pair_table[0]) == len(variants) + 1
    return constants, pair_table


def grapheme_tables(source):
    tables = source.read_text()
    graphemes = re.search(r'const grapheme_cat_table:[^=]+=\s*&\[(.*?)\];', tables, re.S)[1]
    incb = re.search(r'const InCB_Extend_table:[^=]+=\s*&\[(.*?)\];', tables, re.S)[1]
    scalar = r"'\\u\{([0-9a-fA-F]+)\}'"
    pair = rf"\(\s*{scalar},\s*{scalar}"
    categories = [(int(lo, 16), int(hi, 16), repr(cat))
                  for lo, hi, cat in re.findall(rf'{pair},\s*GC_(\w+)\s*\)', graphemes)]
    extend = [(int(lo, 16), int(hi, 16), None) for lo, hi in re.findall(rf'{pair}\s*\)', incb)]
    assert len(categories) == graphemes.count('GC_') and 2 * len(extend) == incb.count(r'\u{')
    return categories, extend


def alphanumeric_ranges():
    # Codex 0.172.0 pins Rust 1.99.1. char::is_alphanumeric uses Unicode
    # 17's Alphabetic or Number, even when we build with a newer rustc.
    script = r"""
        if (process.versions.unicode !== '17.0') throw Error('Node must use Unicode 17.0');
        const ranges = [];
        for (let cp = 0; cp <= 0x10ffff; cp++) {
            if (!/[\p{Alphabetic}\p{Number}]/u.test(String.fromCodePoint(cp))) continue;
            const last = ranges.at(-1);
            if (last && last[1] === cp - 1) last[1] = cp;
            else ranges.push([cp, cp]);
        }
        console.log(JSON.stringify(ranges));
    """
    return [(lo, hi, None) for lo, hi in json.loads(subprocess.check_output(['node', '-e', script]))]


def width_transitions(source):
    with TemporaryDirectory() as directory:
        binary = Path(directory) / 'width_states'
        subprocess.run(['rustc', '--edition=2021', '-O', str(Path(__file__).with_name('width_states.rs')),
                        '-o', str(binary)], check=True,
                       env={**os.environ, 'CODEX_WIDTH_TABLE_SOURCE': str(source.resolve())})
        ranges, transitions = subprocess.check_output([binary], text=True).split('\n\n')
    ranges = [tuple(map(int, line.split())) for line in ranges.splitlines()]
    return ranges, transitions.splitlines()


linebreak_source = Path(sys.argv[3])
registry = linebreak_source.parents[2]
constants, pair_table = line_break_tables(linebreak_source)
graphemes, incb_extend = grapheme_tables(registry / 'unicode-segmentation-1.12.0/src/tables.rs')
width_classes, width_steps = width_transitions(registry / 'unicode-width-0.2.1/src/tables.rs')
alphanumeric = alphanumeric_ranges()
with open(sys.argv[2], 'w') as f:
    f.write('"""Cell widths Codex CLI 0.172.0 gives its composer text. Generated data: do not edit by hand.\n\n'
            'Source: unicode-width 0.2.1 (UnicodeWidthStr::width of one character, plus 1 for U+FF9E and U+FF9F, as in\n'
            'codex-rs/tui/src/width.rs display_width) and unicode-segmentation 1.12.0 (extended grapheme clusters).\n'
            'Make it again with tools/codex_width/ (see its README).\n"""\n\n')
    f.write('# Code points whose width is not 1: (first, last, width).\n')
    f.write(fmt('WIDTHS', width, True))
    f.write('\n# Code points that join the grapheme cluster before them (Extend, SpacingMark, ZWJ).\n')
    f.write(fmt('JOINS', join, False))
    f.write('\n# Hangul-style cluster classes (Unicode 16 gives them to Kirat Rai too): (first, last, class), where the class\n'
            '# is L, V, T or S (an LV or LVT syllable). L joins L, V and S; V and S join V and T; T joins T.\n')
    f.write(fmt('JAMO', jamo, True))
    f.write('\n# InCB linkers: after one (and any joining marks), a consonant joins the same cluster.\n')
    f.write('LINKERS = frozenset((' + ', '.join(f'0x{c:X}' for c in linkers) + '))\n')
    f.write('\n# Prepend code points: the character after one joins its cluster.\n')
    f.write('PREPENDS = frozenset((' + ', '.join(f'0x{c:X}' for c in prepends) + '))\n')
    f.write('\n# unicode-linebreak 0.1.5: break_property ranges and linebreaks state machine.\n')
    f.write(fmt('BREAK_CLASSES', ranges(lambda r: True, lambda r: int(r[7])), True))
    for name, value in constants.items():
        f.write(f'{name} = {value}\n')
    f.write('PAIR_TABLE = (\n')
    for row in pair_table:
        f.write(f'    bytes.fromhex("{bytes(row).hex()}"),\n')
    f.write(')\n')
    f.write('\n# unicode-segmentation 1.12.0: extended grapheme cluster properties.\n')
    f.write(fmt('GRAPHEME_CLASSES', graphemes, True))
    f.write(fmt('INCB_EXTEND', incb_extend, False))
    f.write('\n# Rust 1.99.1 char::is_alphanumeric (Unicode 17.0), for textwrap HyphenSplitter.\n')
    f.write(fmt('ALPHANUMERIC', alphanumeric, False))
    f.write('\n# unicode-width 0.2.1: (cell delta + 1, next state) for each scalar class and state.\n')
    f.write(fmt('WIDTH_CLASSES', width_classes, True))
    f.write('WIDTH_TRANSITIONS = (\n')
    for row in width_steps:
        f.write('    bytes.fromhex(\n')
        for part in textwrap.wrap(row, 96):
            f.write(f'        "{part}"\n')
        f.write('    ),\n')
    f.write(')\n')
