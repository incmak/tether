"""Forward a phone recording to the optional local voice-to-text worker (transcribe_worker.py)."""
import json
import os
import re
import urllib.error
import urllib.request

LIMIT = 10 * 1024 * 1024
# Spoken paths: "src slash App.tsx" -> "src/App.tsx". Whisper writes "dot" as "." itself, but keeps "slash" as a word.
SLASH = re.compile(r'(?<=\S) slash (?=\S)', re.IGNORECASE)


def tidy(text):
    return SLASH.sub('/', text)
URL = os.environ.get('MOBILE_TMUX_TRANSCRIBE_URL', 'http://127.0.0.1:7684/transcribe')


def transcribe(audio, content_type, live=False, recording='', phrase=False, hinglish=False):
    """live=True asks for rough text; phrase=True asks for accurate text without a second VAD;
    hinglish=True asks for the Romanized Hinglish Whisper pass (used by the phone server-voice path).
    Return the worker's reply ({'text': ...}). Raises RuntimeError with a message for the page."""
    if not content_type.startswith('audio/'):
        raise ValueError('Send an audio recording.')
    headers = {'Content-Type': content_type}
    if phrase:
        headers['X-Live-Phrase'] = '1'
    if hinglish:
        headers['X-Hinglish'] = '1'
    if re.fullmatch(r'[A-Za-z0-9-]{8,64}', recording or ''):
        headers['X-Recording'] = recording  # lets the worker reuse text it already converted (transcribe_worker.py)
    request = urllib.request.Request(URL + ('?live=1' if live else ''), data=audio, method='POST', headers=headers)
    try:
        # A final answers within about 25 s (transcribe_worker.py FINAL_BUDGET).
        with urllib.request.urlopen(request, timeout=10 if live else 60) as response:
            reply = json.loads(response.read())
            if isinstance(reply.get('text'), str):
                reply['text'] = tidy(reply['text'])
            return reply
    except urllib.error.HTTPError as exc:
        try:
            message = json.loads(exc.read()).get('error')
        except ValueError:
            message = None
        raise RuntimeError(message or 'Voice-to-text failed.') from exc
    except (urllib.error.URLError, OSError) as exc:
        raise RuntimeError('Voice-to-text is not running on the server.') from exc
