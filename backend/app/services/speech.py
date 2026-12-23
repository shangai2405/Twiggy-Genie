"""Is there a voice in this recording? Asked in code before any model hears it, because speech models make words up out of nothing:
given a silent recording, Gemini wrote down an order for two plates of chole bhature that nobody had said."""
import io
import wave
from array import array

BAND = 4_000                 # Hz. Enough for the pitch of any voice, and quick in plain Python
FRAME, HOP = 160, 80         # 40 ms, every 20 ms
PITCH = range(10, 58)        # 70 to 400 Hz, as a delay in samples
SILENT = 0.001


def _samples(wav: bytes) -> list[float]:
    """The recording at 4 kHz, between -1 and 1. Raises ValueError if it isn't plain 16 bit WAV."""
    try:
        with wave.open(io.BytesIO(wav)) as w:
            channels, width, rate, raw = w.getnchannels(), w.getsampwidth(), w.getframerate(), w.readframes(w.getnframes())
    except (wave.Error, EOFError) as e:
        raise ValueError(str(e)) from e
    if width != 2 or rate < BAND:
        raise ValueError("16 bit WAV at 4 kHz or more, please")
    pcm = array("h", raw[: len(raw) // 2 * 2])[::channels]
    step = rate // BAND
    return [sum(pcm[i:i + step]) / step / 32768 for i in range(0, len(pcm) - step + 1, step)]


def _has_pitch(x: list[float]) -> bool:
    """A voice repeats itself 70 to 400 times a second. Noise, clicks and breath don't."""
    for lag in PITCH:
        a, b = x[:-lag], x[lag:]
        ab = sum(p * q for p, q in zip(a, b, strict=True))
        if ab > 0 and ab * ab > 0.25 * sum(p * p for p in a) * sum(q * q for q in b):    # a correlation above 0.5
            return True
    return False


def has_voice(wav: bytes) -> bool:
    """Three frames in a row with a pitch (the vowel of one short word), or half a second well above the background, for people who whisper."""
    x = _samples(wav)
    x = [a + b + c - d - e - f for a, b, c, d, e, f in zip(x, x[1:], x[2:], x[3:], x[4:], x[5:], strict=False)]      # keeps about 150 to 900 Hz: no rumble, less hiss
    frames = [x[i:i + FRAME] for i in range(0, len(x) - FRAME + 1, HOP)]
    if not frames:
        return False
    loud = [(sum(v * v for v in f) / FRAME) ** 0.5 for f in frames]
    background = sorted(loud)[len(loud) // 10]         # however loud it is: a fan, a road, a silent room
    pitched = stretch = whispered = 0
    for frame, level in zip(frames, loud, strict=True):
        pitched = pitched + 1 if level > max(SILENT, 1.6 * background) and _has_pitch(frame) else 0
        stretch = stretch + 1 if level > max(SILENT, 3 * background) else 0
        whispered += stretch >= 5                      # longer than a click or a tap on the desk
        if pitched >= 3 or whispered >= 25:
            return True
    return False
