"""The mic did nothing in browsers without a speech service of their own, and hid the error. Now the recording is written down here."""
import base64
from types import SimpleNamespace

import httpx
import pytest
from openai import APIStatusError

from app.genie import llm as llm_module
from app.genie.llm import LLM

WAV = b"RIFF" + (36).to_bytes(4, "little") + b"WAVEfmt " + bytes(24) + bytes(320)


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
    models(a="NOTHING.")
    assert send(live_server).json() == {"text": ""}
    models(a=503, b=503)
    r = send(live_server)
    assert r.status_code == 503 and "type your message" in r.json()["error"]["message"]


def test_what_is_not_a_short_recording_is_refused(live_server, models):
    asked = models(a="x")
    assert send(live_server, b"hello").status_code == 415
    assert send(live_server, WAV + bytes(2_000_000)).status_code == 413
    assert send(live_server, token="twg_nope").status_code == 401
    assert not asked
