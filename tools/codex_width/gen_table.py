import sys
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
    import textwrap
    return f'{name} = (\n' + textwrap.fill(body, 116, initial_indent='    ', subsequent_indent='    ') + ',\n)\n'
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
