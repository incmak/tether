"""Composer row text for Codex CLI 0.170.0, 0.172.0, 0.177.3 and 0.180.0 and their pinned Rust crates (same wrap code:
B1358, B1181)."""

from bisect import bisect_right
from itertools import chain
from typing import NamedTuple

import codex_width_tables as tables


def _starts(ranges):
    return tuple(row[0] for row in ranges)


_WIDTH_STARTS = _starts(tables.WIDTHS)
_JOIN_STARTS = _starts(tables.JOINS)
_JAMO_STARTS = _starts(tables.JAMO)
_BREAK_STARTS = _starts(tables.BREAK_CLASSES)
_GRAPHEME_STARTS = _starts(tables.GRAPHEME_CLASSES)
_INCB_STARTS = _starts(tables.INCB_EXTEND)
_ALNUM_STARTS = _starts(tables.ALPHANUMERIC)
_WIDTH_CLASS_STARTS = _starts(tables.WIDTH_CLASSES)
_JAMO_FOLLOW = {'L': 'LVS', 'V': 'VT', 'S': 'VT', 'T': 'T', '': ''}
_GRAPHEME_HANGUL_FOLLOW = {'L': ('L', 'V', 'LV', 'LVT'), 'LV': ('V', 'T'),
                           'V': ('V', 'T'), 'LVT': ('T',), 'T': ('T',)}
_GRAPHEME_CONTROLS = ('Control', 'CR', 'LF')
_BREAKABLE_SPACE = ' \t\n\r\v\f\x85\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2008\u2009\u200a\u2028\u2029\u205f\u3000'
_HANGABLE_SPACE = ''.join(ch for ch in _BREAKABLE_SPACE if ch not in '\n\r\v\f\x85\u2028\u2029')
_WHITESPACE = _BREAKABLE_SPACE + '\xa0\u2007\u202f'
_SOUND_MARKS = '\uff9e\uff9f'


def _property(code, starts, ranges, default, field=2):
    index = bisect_right(starts, code) - 1
    if index >= 0 and code <= ranges[index][1]:
        return ranges[index][field] if field == 2 else True
    return default


def _codex_width(code):
    if code <= 0xa0:
        return 1
    return _property(code, _WIDTH_STARTS, tables.WIDTHS, 1)


def _codex_joins(code):
    return _property(code, _JOIN_STARTS, tables.JOINS, False, field=1)


def _codex_jamo(code):
    return _property(code, _JAMO_STARTS, tables.JAMO, '')


def _codex_minimum_cells(line, limit):
    """Lower bound on cells Codex gives non-whitespace clusters, capped at limit per cluster."""
    total = cluster = 0
    previous = 0
    linked = False
    odd_indicator = False
    prepended = False
    for index, char in enumerate(line):
        code = ord(char)
        indicator = 0x1F1E6 <= code <= 0x1F1FF
        joins = _codex_joins(code)
        jamo = _codex_jamo(code)
        if char.isspace():
            total += min(cluster, limit)
            cluster = 0
            width = 0
        elif previous == 0x200D or (jamo and jamo in _JAMO_FOLLOW[_codex_jamo(previous)]):
            width = 0
        elif joins or (indicator and odd_indicator) or linked:
            # A skin tone is two cells alone. It adds zero here.
            width = int(_codex_width(code) == 1)
        else:
            if not prepended:
                total += min(cluster, limit)
                cluster = 0
            width = _codex_width(code)
        if width and line[index + 1:index + 2] == '\ufe0e':
            width = min(width, 1)
        cluster += width
        linked = code in tables.LINKERS or (linked and joins)
        odd_indicator = indicator and not odd_indicator
        previous = code
        prepended = code in tables.PREPENDS
    return total + min(cluster, limit)


def _display_width(text):
    """Port Codex display_width and unicode-width's right-to-left str_width fold."""
    if len(text) < 2:
        return _codex_width(ord(text)) if text else 0
    if text.isascii():
        return len(text) - text.count('\r\n')
    width = state = 0
    for ch in reversed(text):
        category = _property(ord(ch), _WIDTH_CLASS_STARTS, tables.WIDTH_CLASSES, None)
        if category is None:
            raise ValueError('Invalid Unicode scalar')
        steps = tables.WIDTH_TRANSITIONS[category]
        cells, state = steps[state * 2] - 1, steps[state * 2 + 1]
        width += cells + (ch in _SOUND_MARKS)
    return width


def _grapheme_ends(text):
    """Port unicode-segmentation's extended GraphemeCursor::is_boundary rules."""
    if not text:
        return
    if text.isascii() and '\r\n' not in text:
        yield from range(1, len(text) + 1)
        return
    previous = None
    odd_indicator = False
    linked = 0  # InCB consonant, followed by a linker (with optional InCB extends).
    emoji = 0  # Pictograph and optional extends, followed by a ZWJ.
    for index, ch in enumerate(text):
        code = ord(ch)
        category = _property(code, _GRAPHEME_STARTS, tables.GRAPHEME_CLASSES, '')
        if previous in _GRAPHEME_CONTROLS or category in _GRAPHEME_CONTROLS:
            joins = previous == 'CR' and category == 'LF'
        else:
            joins = (category in _GRAPHEME_HANGUL_FOLLOW.get(previous, ())
                     or category in ('Extend', 'ZWJ', 'SpacingMark')
                     or previous == 'Prepend'
                     or (category == 'InCB_Consonant' and linked == 2)
                     or (category == 'Extended_Pictographic' and emoji == 2)
                     or (category == 'Regional_Indicator' and odd_indicator))
        if index and not joins:
            yield index
        odd_indicator = category == 'Regional_Indicator' and not odd_indicator
        if category == 'InCB_Consonant':
            linked = 1
        elif linked and code in tables.LINKERS:
            linked = 2
        elif not linked or not _property(code, _INCB_STARTS, tables.INCB_EXTEND, False, field=1):
            linked = 0
        if category == 'Extended_Pictographic':
            emoji = 1
        elif emoji == 1 and category == 'ZWJ':
            emoji = 2
        elif emoji != 1 or category != 'Extend':
            emoji = 0
        previous = category
    yield len(text)


def _graphemes(text):
    start = 0
    for end in _grapheme_ends(text):
        yield start, text[start:end]
        start = end


def _linebreaks(text):
    """Port unicode-linebreak 0.1.5's linebreaks state machine."""
    state = tables.START_OF_TEXT
    after_joiner = False
    allowed, mandatory = tables.ALLOWED_BREAK_BIT, tables.MANDATORY_BREAK_BIT
    classes = (_property(ord(ch), _BREAK_STARTS, tables.BREAK_CLASSES, None) for ch in text)
    for index, category in enumerate(chain(classes, (tables.END_OF_TEXT,))):
        value = tables.PAIR_TABLE[state][category]
        if value & allowed and (not after_joiner or value & mandatory):
            yield index
        state = value & ~(allowed | mandatory)
        after_joiner = category == tables.ZERO_WIDTH_JOINER


def _non_escape_chars(text):
    """Port textwrap skip_ansi_escape_sequence, retaining original offsets."""
    chars = iter(enumerate(text))
    for index, ch in chars:
        if ch == '\x1b':
            yield index, None
            _, next_ch = next(chars, (None, None))
            if next_ch == '[':
                for _, ch in chars:
                    if '@' <= ch <= '~':
                        break
            elif next_ch == ']':
                previous = ']'
                for _, ch in chars:
                    if ch == '\a' or (ch == '\\' and previous == '\x1b'):
                        break
                    previous = ch
        else:
            yield index, ch


def _find_words(text):
    """Port textwrap find_words_unicode_break_properties as (start, end, space_end) offsets."""
    stripped = text
    offsets = None
    if '\x1b' in text:
        chars, offsets = [], {}
        for original, ch in _non_escape_chars(text):
            offsets.setdefault(len(chars), original)
            if ch is not None:
                chars.append(ch)
        stripped = ''.join(chars)
    breaks = [index for index in _linebreaks(stripped) if stripped[index - 1:index] not in ('-', '\xad')]
    start = 0
    for end in chain(breaks[:-1], (len(text),)):
        if offsets is not None and end != len(text):
            end = offsets.get(end)
        if end is not None and end > start:
            word = text[start:end].rstrip(' ')
            yield start, start + len(word), end
            start = end


def _alphanumeric(ch):
    return ch.isalnum() if ch.isascii() else _property(ord(ch), _ALNUM_STARTS, tables.ALPHANUMERIC, False, field=1)


def _hyphen_splits(word):
    """Port textwrap HyphenSplitter::split_points."""
    for index in range(1, len(word) - 1):
        if word[index] == '-' and _alphanumeric(word[index - 1]) and _alphanumeric(word[index + 1]):
            yield index + 1


def _textwrap_char_width(ch):
    code = ord(ch)
    if code < 32 or 127 <= code < 160:
        return 0
    return _codex_width(code) - (ch in _SOUND_MARKS)


def _textwrap_width(word):
    """Port textwrap core::display_width, which sums scalar widths."""
    if word.isascii() and word.isprintable():
        return len(word)
    return sum(_textwrap_char_width(ch) for _, ch in _non_escape_chars(word) if ch is not None)


class _Projection(NamedTuple):
    text: str
    sources: dict[int, int]
    boundaries: list[int]


def _project(text):
    """Port Codex project_complex_graphemes with scalar offsets and a source index."""
    if text.isascii() and '\r\n' not in text:
        return None
    if not any(len(cluster) > 1 or cluster in _SOUND_MARKS for _, cluster in _graphemes(text)):
        return None
    projected, sources, boundaries = [], {0: 0}, [0]
    offset = 0
    for start, grapheme in _graphemes(text):
        end = start + len(grapheme)
        if len(grapheme) > 1 or grapheme in _SOUND_MARKS:
            content = grapheme.lstrip(_WHITESPACE)
            leading = len(grapheme) - len(content)
            for index, ch in enumerate(grapheme[:leading], start=1):
                projected.append(ch)
                offset += 1
                sources[offset] = start + index
                boundaries.append(offset)
            width = _display_width(content)
            atoms = ['界'] * (width // 2) + ['a'] * (width % 2)
            piece = '\u2060'.join(atoms) if width else content
            if piece:
                projected.append(piece)
                if width:
                    for index in range(1, len(piece) + 1, 2):
                        sources[offset + index] = end
                offset += len(piece)
                sources[offset] = end
        else:
            projected.append(grapheme)
            offset += 1
            sources[offset] = end
        boundaries.append(offset)
    return _Projection(''.join(projected), sources, boundaries)


def _source_offset(projected, projected_bytes, source_bytes, index):
    """Port source_offset, including the original byte-offset fallback."""
    original = projected.sources.get(index)
    return source_bytes[original] if original is not None else projected_bytes[index]


def _utf8_offsets(text):
    encoded = text.encode('utf-8')
    if text.isascii():
        return range(len(text) + 1)
    return [index for index, byte in enumerate(encoded) if byte & 0xc0 != 0x80] + [len(encoded)]


def _break_words(line, width, boundaries, offset):
    """Port textwrap split_words/break_words and Codex break_projected_words."""
    for start, end, space_end in _find_words(line):
        splits = [start + point for point in _hyphen_splits(line[start:end])]
        for piece_end in chain(splits, (end,)):
            word = line[start:piece_end]
            measured = _display_width(word) if boundaries is not None else _textwrap_width(word)
            piece_space_end = space_end if piece_end == end else piece_end
            if measured <= width:
                yield piece_end, piece_space_end, _textwrap_width(word)
                start = piece_end
                continue
            if boundaries is None:
                atoms = ((start + index, _textwrap_char_width(ch)) for index, ch in _non_escape_chars(word)
                         if ch is not None)
            else:
                def projected_atoms():
                    atom_start = start
                    index = bisect_right(boundaries, offset + start)
                    while index < len(boundaries):
                        atom_end = boundaries[index] - offset
                        if atom_end > piece_end:
                            break
                        yield atom_start, _display_width(line[atom_start:atom_end])
                        atom_start = atom_end
                        index += 1

                atoms = projected_atoms()
            cells, piece_start = 0, start
            for atom_start, atom_width in atoms:
                if cells > 0 and cells + atom_width > width:
                    piece = line[piece_start:atom_start]
                    if boundaries is not None:
                        piece = piece.rstrip(' ')  # Projected pieces use Word::from.
                    yield piece_start + len(piece), atom_start, _textwrap_width(piece)
                    cells, piece_start = 0, atom_start
                cells += atom_width
            yield piece_end, piece_space_end, _textwrap_width(line[piece_start:piece_end])
            start = piece_end


def _wrap_first_fit(words, width):
    """Port textwrap wrap_first_fit with empty indents and HyphenSplitter's empty penalties."""
    start = end = space_end = cells = 0
    for index, (word_end, word_space_end, word_width) in enumerate(words):
        if index and cells + word_width > width:
            yield start, end
            start, cells = space_end, 0
        end, space_end = word_end, word_space_end
        cells += word_width + space_end - end
    yield start, end


def _wrap_ranges(text, width, source_bytes):
    """Port Codex wrap_ranges and wrap_projected_ranges, with exclusive ends instead of sentinels."""
    projected = _project(text)
    wrapped = projected.text if projected else text
    projected_bytes = _utf8_offsets(wrapped) if projected else source_bytes
    offset = 0
    for line in wrapped.split('\n'):
        if projected is None and source_bytes[offset + len(line)] - source_bytes[offset] < width:
            yield source_bytes[offset], source_bytes[offset + len(line)]
        else:
            fragments = _break_words(line, width, projected.boundaries if projected else None, offset)
            for start, end in _wrap_first_fit(fragments, width):
                end = offset + end
                # In the projected empty-row branch the Rust code skips trailing spaces.
                if projected is None or line:
                    while end < len(wrapped) and wrapped[end] == ' ':
                        end += 1
                start += offset
                if projected:
                    yield (_source_offset(projected, projected_bytes, source_bytes, start),
                           _source_offset(projected, projected_bytes, source_bytes, end))
                else:
                    yield source_bytes[start], source_bytes[end]
        offset += len(line) + 1


def _wrapped_lines(text, width):
    """Port Codex textarea::wrapped_lines after text_for_display."""
    source_bytes = _utf8_offsets(text)
    source_indices = {byte: index for index, byte in enumerate(source_bytes)}
    ranges = list(_wrap_ranges(text, width, source_bytes))
    if width == 0 or (len(ranges) == 1 and source_bytes[-1] < width):
        for start, end in ranges:
            if start > end:
                raise ValueError('Inverted composer range')
            yield source_indices[start], source_indices[end]
        return

    words, breaks, logical_ends = [], set(), {}
    offset = 0
    for logical in text.split('\n'):
        logical_ends[offset + len(logical)] = offset + len(logical.rstrip(_HANGABLE_SPACE))
        for start, end, _ in _find_words(logical):
            word = logical[start:end]
            start, end = start + offset, end + offset
            breaks.update(start + point for point in _hyphen_splits(word))
            breaks.add(end)
            words.append((start, end, _display_width(word)))
        offset += len(logical) + 1
    words.append((len(text) + 1, len(text) + 1, 0))

    line_start = line_width = processed_end = content_end = 0
    line_active = line_has_text = previous_space = False
    word_index = consumed_width = 0
    for start_byte, end_byte in ranges:
        # The Rust projection can leave an unmapped offset. Check for an
        # inverted or repeated range before slicing at UTF-8 boundaries.
        start_byte = max(start_byte, processed_end)
        if start_byte > end_byte:
            continue
        start, end = source_indices[start_byte], source_indices[end_byte]
        while words[word_index][1] <= start:
            word_index += 1
            consumed_width = 0
        if not line_active:
            line_start, line_active = start, True
            logical_end = text.find('\n', start)
            if logical_end < 0:
                logical_end = len(text)
            content_end = max(start, logical_ends[logical_end])
        elif line_has_text and start in breaks:
            word_start, _, word_width = words[word_index]
            remaining = max(0, word_width - consumed_width) if word_start <= start else 0
            if line_width + remaining > width:
                yield line_start, start
                line_start, line_width, line_has_text = start, 0, False

        for offset, cluster in _graphemes(text[start:end]):
            cluster_start = start + offset
            cluster_end = cluster_start + len(cluster)
            while words[word_index][1] <= cluster_start:
                word_index += 1
                consumed_width = 0
            word_start, word_end, _ = words[word_index]
            whitespace = all(ch in _BREAKABLE_SPACE for ch in cluster)
            if not whitespace and line_has_text and previous_space:
                next_end = min(word_end, end) if word_start <= cluster_start else end
                if line_width + _display_width(text[cluster_start:next_end]) > width:
                    yield line_start, cluster_start
                    line_start, line_width, line_has_text = cluster_start, 0, False

            cluster_width = _display_width(cluster)
            hanging = line_has_text and cluster_end < content_end and all(ch in _HANGABLE_SPACE for ch in cluster)
            if not hanging and line_width > 0 and line_width + cluster_width > width:
                yield line_start, cluster_start
                line_start, line_width, line_has_text = cluster_start, 0, False
            line_width += cluster_width
            line_has_text |= not whitespace
            previous_space = whitespace
            if word_start <= cluster_start:
                consumed_width += cluster_width

        if end == len(text) or text[end] == '\n':
            yield line_start, end
            if line_width >= width:
                yield end, end
            line_width = 0
            line_has_text = line_active = previous_space = False
        processed_end = end_byte


def _draw_row(text, width):
    """Port visible_prefix and the width-limited text passed by TextArea::render_lines."""
    if width == 0:
        return ''
    if text.isascii() and text.isprintable():
        return text[:width]
    if len(text.encode('utf-8')) > width:
        spaces = 0
        for start, cluster in _graphemes(text):
            if any(ch in _HANGABLE_SPACE for ch in cluster):
                spaces += 1
                if spaces == width:
                    text = text[:start + len(cluster)]
                    break
    drawn = []
    for _, cluster in _graphemes(text.replace('\t', ' ')):
        if any(ord(ch) < 32 or 127 <= ord(ch) < 160 for ch in cluster):
            continue
        cells = _display_width(cluster)
        if cells > width:
            break
        if cells:
            drawn.append(cluster)
            width -= cells
    return ''.join(drawn)


def rows(text: str, width: int) -> list[str]:
    """Return the Codex 0.172.0 composer rows, including empty insertion rows."""
    if not 0 <= width <= 65535:
        raise ValueError('Composer width must fit in a u16')
    return [_draw_row(text[start:end], width) for start, end in _wrapped_lines(text.replace('\t', ' '), width)]
