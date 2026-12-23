"""The mic did nothing in browsers without a speech service of their own, and hid the error. Now the recording is written down here."""
import base64
import io
import math
import random
import wave
from array import array
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from openai import APIStatusError

from app.genie import llm as llm_module
from app.genie.llm import LLM
from app.services.speech import has_voice

WAV = (Path(__file__).parent / "data" / "voice.wav").read_bytes()          # "I want two masala dosas please"


def recording(sound, seconds=3, rate=16_000) -> bytes:
    out = io.BytesIO()
    with wave.open(out, "wb") as w:
        w.setnchannels(1), w.setsampwidth(2), w.setframerate(rate)
        w.writeframes(array("h", (int(max(-1, min(1, sound(n / rate))) * 32767) for n in range(int(seconds * rate)))).tobytes())
    return out.getvalue()


@pytest.fixture
def models(monkeypatch):
    """Stand-in models: {name: text to answer, or a status code to fail with}."""
    llm_module.MODEL_STATE.clear()
    asked = []

    def install(**answers):
        class Completions:
            async def create(self, model, messages, **_):
                asked.append((model, messages[0]["content"]))
                if isinstance(answers[model], int):
                    raise APIStatusError("no", response=httpx.Response(answers[model], request=httpx.Request("POST", "http://x")), body=None)
                return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=answers[model]))])

        def init(self, settings=None):
            self.s = settings or llm_module.get_settings()
            self.models = list(answers)
            self.client = SimpleNamespace(chat=SimpleNamespace(completions=Completions()))
        monkeypatch.setattr(LLM, "__init__", init)
        return asked
    yield install
    llm_module.MODEL_STATE.clear()


def send(live_server, wav=WAV, token=None):
    token = token or httpx.post(f"{live_server}/api/eval/token", json={"diet": "veg", "city": "Pune"}).json()["token"]
    return httpx.post(f"{live_server}/api/genie/transcribe", content=wav, headers={"Authorization": f"Bearer {token}", "Content-Type": "audio/wav"}, timeout=30)


def test_a_recording_becomes_text(live_server, models):
    asked = models(a="“bhai ek masala dosa\n mangwa do”")
    assert send(live_server).json() == {"text": "bhai ek masala dosa mangwa do"}
    text, audio = asked[0][1]
    assert audio["input_audio"]["format"] == "wav" and base64.b64decode(audio["input_audio"]["data"]) == WAV
    assert "Masala Dosa" in text["text"] and "Hyderabadi Chicken Biryani" in text["text"]                  # it knows what may be said


def test_the_next_model_takes_over(live_server, models):
    asked = models(busy=429, deaf=400, good="idli")
    assert send(live_server).json() == {"text": "idli"} and [m for m, _ in asked] == ["busy", "deaf", "good"]
    assert "deaf" not in llm_module._BAD_MODELS                                                            # it may still chat


def test_silence_and_failure_are_told_apart(live_server, models):
    for answer in ("NO_SPEECH", "NO_SPEECH00:00", "no_speech."):               # Gemini did add the time
        models(a=answer)
        assert send(live_server).json() == {"text": ""}
    models(a="00:00 2 masala dosa by 8:30")
    assert send(live_server).json() == {"text": "2 masala dosa by 8:30"}
    models(a=503, b=503)
    r = send(live_server)
    assert r.status_code == 503 and "type your message" in r.json()["error"]["message"]


def _click(t):
    return 0.5 * random.uniform(-1, 1) * math.exp(-(t % 0.9) * 150)


@pytest.mark.parametrize("nobody", [lambda t: 0, lambda t: 0.004 * random.uniform(-1, 1), lambda t: 0.3 * random.uniform(-1, 1),
                                    lambda t: 0.2 * math.sin(2 * math.pi * 100 * t) + 0.01 * random.uniform(-1, 1), _click],
                         ids=["silence", "quiet room", "loud noise", "hum", "clicks"])
def test_a_model_is_never_asked_what_nobody_said(live_server, models, nobody):
    """23 Dec, live: from silence and from noise Gemini wrote "mere liye 2 plate Chole Bhature aur 1 plate Paneer Butter Masala mangwa do"."""
    asked = models(a="mere liye 2 plate Chole Bhature mangwa do")
    assert send(live_server, recording(nobody)).json() == {"text": ""} and not asked


def test_a_voice_is_heard_softly_and_over_noise():
    with wave.open(io.BytesIO(WAV)) as w:
        pcm, rate = array("h", w.readframes(w.getnframes())), w.getframerate()

    def said(t, loud, noise=0.0):
        n = int((t - 0.4) * rate)
        return (loud * pcm[n] / 32768 if 0 <= n < len(pcm) else 0) + noise * random.uniform(-1, 1)
    assert has_voice(WAV) and has_voice(recording(lambda t: said(t, 0.03))) and has_voice(recording(lambda t: said(t, 1, noise=0.08)))


def test_what_is_not_a_short_recording_is_refused(live_server, models):
    asked = models(a="x")
    assert send(live_server, b"hello").status_code == send(live_server, b"RIFF1234WAVEfmt ").status_code == 415
    assert send(live_server, WAV + bytes(2_000_000)).status_code == 413
    assert send(live_server, token="twg_nope").status_code == 401
    assert not asked
