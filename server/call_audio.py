"""PCM WAV output shared by the urgent call worker and the phone gate."""
import io
import struct
import wave

RATE = 16000


def resample(samples, source_rate):
    if source_rate == RATE or not len(samples):
        return samples
    last = len(samples) - 1
    count = (len(samples) * RATE + source_rate - 1) // source_rate
    result = []
    for frame in range(count):
        left, fraction = divmod(frame * source_rate, RATE)
        a, b = samples[left], samples[min(left + 1, last)]
        result.append(a + (b - a) * fraction / RATE)
    return result


def make_wav(samples, source_rate):
    pcm = [max(-32768, min(32767, round(sample * 32768)))
           for sample in resample(samples, source_rate)]
    output = io.BytesIO()
    with wave.open(output, 'wb') as wav:
        wav.setparams((1, 2, RATE, 0, 'NONE', 'not compressed'))
        wav.writeframes(struct.pack(f'<{len(pcm)}h', *pcm))
    return output.getvalue()

MAX_WAV = 1_900_000
MAX_RECORDING = 4_000_000
MAX_SPEECH_TEXT = 600
FIXED = {
    'gate': 'Tether, urgent call. Press 1 to hear it, or 0 to end.',
    'moment': 'One moment.',
    'failure': 'Friday has a problem. Your asks are in Tether. Goodbye.',
    'approve': 'Press 5 to approve or 9 to deny.',
    'pin': 'Enter your 4 digit PIN.',
    'misheard': 'I did not get that. Say it again, then press hash. Or press 3 to repeat.',
    'bye': 'Goodbye.',
}


def read_pcm(audio, limit):
    if not 0 < len(audio) <= limit:
        raise ValueError('Invalid WAV size.')
    try:
        with wave.open(io.BytesIO(audio), 'rb') as wav:
            if (wav.getnchannels(), wav.getsampwidth(), wav.getframerate()) != (1, 2, RATE):
                raise ValueError('Expected 16 kHz mono 16-bit PCM.')
            frames = wav.getnframes()
            pcm = wav.readframes(frames)
        if len(pcm) != 2 * frames:
            raise ValueError('Incomplete WAV.')
    except (wave.Error, EOFError) as exc:
        raise ValueError('Invalid WAV.') from exc
    return pcm
