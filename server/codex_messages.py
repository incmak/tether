"""Classify Codex message content by provenance, without treating runtime context as a user prompt."""

import re

IMAGE_TAG = re.compile(r'\s*<image name=\[Image #(\d+)\] path="([^"]+)">\s*')
IMAGE_PLACEHOLDER = re.compile(r'\[Image #(\d+)\]')
CODEX_COPY = re.compile(r'(?:.*/)?codex-clipboard-[^/]+')
IMAGE_DATA = re.compile(r'data:(image/(?:png|jpeg|gif|webp));base64,')

TEXT = ('input_text', 'output_text', 'text')
GOALS = {'goal.internal_context': ('Goal continuation', 'Codex continues toward the active goal.'),
         'user.goal': ('Goal updated', 'The goal or its status changed.'),
         'user.goal.omitted': ('Goal updated', 'The goal or its status changed.')}
CONTEXT = {'agents_md.instructions', 'environments.environment_context'}


def _image_tags(content):
    return {index: match for index, part in enumerate(content)
            if isinstance(part, dict) and part.get('type') == 'input_text'
            and isinstance(part.get('text'), str) and (match := IMAGE_TAG.fullmatch(part['text']))}


def picture(part):
    """One Codex picture in Claude's image format, or None."""
    url = part.get('image_url') if isinstance(part, dict) and part.get('type') == 'input_image' else None
    data = IMAGE_DATA.match(url) if isinstance(url, str) else None
    return {'type': 'image', 'source': {'type': 'base64', 'media_type': data[1], 'data': url[data.end():]}} if data else None


def copied_pictures(payload):
    """The pictures of a user message, in Claude's image format, when Codex names its own temporary copy instead of the
    file that was sent (0.177.3 writes /tmp/codex-clipboard-ab12.png for an upload, B1631). That path means nothing to
    the person, so the chat reads these from the transcript. [] when a picture is missing or has no usable data."""
    content = payload.get('content')
    key = payload.get('id')
    if payload.get('role') != 'user' or not isinstance(key, str) or not key or not isinstance(content, list):
        return []
    tags = _image_tags(content)
    if not any(CODEX_COPY.fullmatch(match[2]) for match in tags.values()):
        return []
    if not any(isinstance(part, dict) and part.get('type') == 'input_text' and isinstance(part.get('text'), str)
               and IMAGE_PLACEHOLDER.search(part['text']) for index, part in enumerate(content) if index not in tags):
        return []  # Without a label the message has no text, so the chat would show nothing. Keep the paths.
    pictures = [picture(content[index + 1]) if index + 1 < len(content) else None for index in tags]
    return pictures if all(pictures) else []


def parts(payload):
    content = payload.get('content')
    if not isinstance(content, list):
        return []
    meta = payload.get('internal_chat_message_metadata_passthrough')
    meta = meta if isinstance(meta, dict) else {}
    kinds, origins = meta.get('content_item_kinds'), meta.get('content_item_metadata')
    aligned = isinstance(kinds, list) and isinstance(origins, list) and len(kinds) == len(origins) == len(content)
    image_tags = _image_tags(content)
    copied = bool(copied_pictures(payload))  # Keep the "[Image #N]" labels, as Claude does; the chat has the pictures.
    image_numbers = {match[1] for match in image_tags.values()}
    # A new task holds the path of each attached picture in its text as well (delegate.write_pictures). Show it once.
    typed = '\n'.join(part['text'] for index, part in enumerate(content) if index not in image_tags and isinstance(part, dict)
                      and part.get('type') == 'input_text' and isinstance(part.get('text'), str))
    image_end = None
    result = []
    for index, part in enumerate(content):
        if not isinstance(part, dict):
            continue
        origin = origins[index].get('provenance') if aligned and isinstance(origins[index], dict) else {}
        origin = origin if isinstance(origin, dict) else {}
        kind = kinds[index] if aligned and isinstance(kinds[index], str) else ''
        user = origin.get('type') == 'user'
        if not user and origin.get('type') in ('harness', 'agents_md'):
            if kind in CONTEXT:
                continue
            if kind in GOALS and part.get('type') in TEXT:
                title, text = GOALS[kind]
                result.append({'role': 'assistant', 'kind': 'notice', 'title': title, 'text': text})
                continue
        text = part.get('text')
        if index in image_tags:
            text = image_tags[index][2]
            if copied or re.search(rf'(?<!\S){re.escape(text)}(?!\S)', typed):
                text = ''
            image_end = index
        elif part.get('type') == 'input_image' and index - 1 in image_tags:
            image_end = index
            continue
        elif part.get('type') == 'input_text' and isinstance(text, str) and image_tags:
            if text.strip() == '</image>' and image_end is not None and index == image_end + 1:
                continue
            if not copied:
                if re.fullmatch(r'(?:\[Image #\d+\]\s*)+', text.strip()):
                    continue
                text = IMAGE_PLACEHOLDER.sub(lambda match: '' if match[1] in image_numbers else match[0], text)
        if part.get('type') in TEXT and isinstance(text, str) and text.strip():
            # Unknown metadata and literal user examples stay visible.
            result.append({'role': payload.get('role'), 'text': text, '_user': user})
        elif part.get('type') in ('input_image', 'image', 'image_url'):
            result.append({'role': payload.get('role'), 'text': '[Image attachment]', '_user': user})
    # Keep ordinary multi-part messages together, while leaving runtime notices separate.
    merged = []
    for part in result:
        if merged and not part.get('kind') and not merged[-1].get('kind') and part.get('role') == merged[-1].get('role') and part.get('_user') == merged[-1].get('_user'):
            merged[-1]['text'] += '\n' + part['text']
        else:
            merged.append(part)
    return merged


def background(payload):
    """True only when known runtime content supplied the input, never for explicit user content."""
    parsed = parts(payload)
    return bool(parsed) and all(part.get('title') == 'Goal continuation' for part in parsed)
