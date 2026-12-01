"""Token saver for online AI services, against fake servers. No real service is used here."""

import asyncio
import base64
import json
import shutil
from datetime import timedelta

import httpx
import pytest

from guardian.ai.remote import RemoteAI, RemoteAiError, claude_is_new, media_type, shrink_picture
from guardian.ai.vision import SAVER_IMAGE_PX, AiService, VisionWatcher
from guardian.clock import ManualClock, from_iso
from guardian.config import AiConfig

T0 = from_iso("2026-12-01T10:00:00Z")
JPEG = b"\xff\xd8fake-jpeg-picture-that-is-long" * 10
SMALL = b"\xff\xd8small"
PNG = b"\x89PNG\r\n\x1a\nfake-png"
FINE = '{"plate_visible": true, "failure": false, "clear": true, "matches": true, "confidence": 0.9}'


class FakeService:
    """Answers like the Anthropic or OpenAI API and reports token use."""

    def __init__(self, kind, text=FINE, usage=(500, 40)):
        self.kind, self.text, self.usage = kind, text, usage
        self.bodies = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/models"):
            return httpx.Response(200, json={"data": [{"id": "claude-haiku-5-5"}, {"id": "gpt-test"}]})
        self.bodies.append(json.loads(request.content))
        tin, tout = self.usage
        if self.kind == "anthropic":
            return httpx.Response(200, json={"content": [{"type": "text", "text": self.text}], "stop_reason": "end_turn",
                                             "usage": {"input_tokens": tin, "output_tokens": tout}})
        return httpx.Response(200, json={"choices": [{"message": {"content": self.text}}],
                                         "usage": {"prompt_tokens": tin, "completion_tokens": tout}})


def remote_service(fake, clock, *, provider="anthropic", model="claude-haiku-5-5", shrink=None, usage_file=None, **cfg):
    c = AiConfig(enabled=True, provider=provider, remote_model=model, **cfg)
    return AiService(c, clock, remote_transport=httpx.MockTransport(fake), key_fn=lambda: ("sk-test-key", "env"),
                     shrink=shrink, usage_file=usage_file)


def test_picture_type_and_claude_model_rules():
    assert media_type(PNG) == "image/png" and media_type(JPEG) == "image/jpeg"
    assert claude_is_new("claude-haiku-5-5") and claude_is_new("claude-sonnet-4-6") and claude_is_new("claude-fable-5-2")
    assert not claude_is_new("claude-haiku-4-5") and not claude_is_new("claude-sonnet-4-5-20250929")
    assert not claude_is_new("claude-3-5-sonnet-latest") and not claude_is_new("gpt-4o-mini")


async def test_new_claude_gets_low_effort_and_no_temperature():
    fake = FakeService("anthropic")
    ai = RemoteAI("anthropic", "", "k", httpx.MockTransport(fake))
    await ai.chat_json("claude-haiku-5-5", "ok?", [JPEG, PNG], max_tokens=800, low_effort=True)
    body = fake.bodies[-1]
    assert "temperature" not in body and body["output_config"] == {"effort": "low"} and body["max_tokens"] == 800
    pics = [c["source"]["media_type"] for c in body["messages"][0]["content"] if c["type"] == "image"]
    assert pics == ["image/jpeg", "image/png"]  # the simulated picture is a PNG
    assert ai.last_usage == (500, 40)
    await ai.chat_json("claude-haiku-4-5", "ok?", [JPEG], low_effort=True)
    assert fake.bodies[-1]["temperature"] == 0 and "output_config" not in fake.bodies[-1]  # older models: as before


async def test_openai_png_data_url_and_usage():
    fake = FakeService("openai", usage=(300, 20))
    ai = RemoteAI("openai", "https://x/v1", "k", httpx.MockTransport(fake))
    await ai.chat_json("gpt-test", "ok?", [PNG])
    assert fake.bodies[-1]["messages"][0]["content"][1]["image_url"]["url"].startswith("data:image/png;base64,")
    assert ai.last_usage == (300, 20)


async def test_cut_off_answer_says_so():
    fake = FakeService("anthropic", text='{"failure": fal')

    def cut(request):
        r = fake(request)
        data = json.loads(r.content)
        data["stop_reason"] = "max_tokens"
        return httpx.Response(200, json=data)

    ai = RemoteAI("anthropic", "", "k", httpx.MockTransport(cut))
    with pytest.raises(RemoteAiError, match="token limit"):
        await ai.chat_json("claude-haiku-5-5", "ok?")


async def test_saver_sends_smaller_pictures_only_to_online_services():
    seen = []

    def shrink(data, px):
        seen.append(px)
        return SMALL

    fake = FakeService("anthropic")
    clock = ManualClock(T0)
    ai = remote_service(fake, clock, shrink=shrink)
    await ai.ask("ok?", [JPEG])
    sent = fake.bodies[-1]["messages"][0]["content"][0]["source"]["data"]
    assert base64.b64decode(sent) == SMALL and seen == [SAVER_IMAGE_PX]
    assert fake.bodies[-1]["output_config"] == {"effort": "low"}

    off = remote_service(fake, clock, shrink=shrink, save_tokens=False)
    await off.ask("ok?", [JPEG])
    assert base64.b64decode(fake.bodies[-1]["messages"][0]["content"][0]["source"]["data"]) == JPEG
    assert "output_config" not in fake.bodies[-1] and seen == [SAVER_IMAGE_PX]


async def test_failed_shrink_sends_the_full_picture():
    fake = FakeService("anthropic")
    ai = remote_service(fake, ManualClock(T0), shrink=lambda d, px: None)
    await ai.ask("ok?", [JPEG])
    assert base64.b64decode(fake.bodies[-1]["messages"][0]["content"][0]["source"]["data"]) == JPEG


async def test_token_count_daily_limit_and_new_day(tmp_path):
    fake = FakeService("anthropic", usage=(600, 50))
    clock = ManualClock(T0)
    f = tmp_path / "ai_usage.json"
    ai = remote_service(fake, clock, usage_file=f, daily_token_limit=1000)
    await ai.ask("one")
    u = ai.status()["usage"]
    assert (u["today_in"], u["today_out"], u["today_calls"]) == (600, 50, 1)
    await ai.ask("two")  # 650 used, still under 1000 when asked
    with pytest.raises(RemoteAiError, match="daily token limit"):
        await ai.ask("three")
    assert len(fake.bodies) == 2
    again = remote_service(fake, clock, usage_file=f, daily_token_limit=1000)  # a restart keeps the count
    with pytest.raises(RemoteAiError):
        await again.ask("four")
    clock.advance(timedelta(days=1).total_seconds())
    await again.ask("next day")
    u = again.status()["usage"]
    assert u["today_calls"] == 1 and u["total_calls"] == 3 and u["total_in"] == 1800


async def test_local_ai_has_no_token_count():
    ai = AiService(AiConfig(enabled=True), ManualClock(T0))
    assert ai.status()["usage"] is None and not ai.saving


class Rig:
    def __init__(self, **cfg):
        self.clock = ManualClock(T0)
        self.fake = FakeService("anthropic")
        self.ai = remote_service(self.fake, self.clock, shrink=lambda d, px: SMALL, print_check_every_s=60, **cfg)
        self.state = "standby"
        self.w = VisionWatcher(self.ai, self.clock, print_state=lambda: self.state, get_frame=self._frame,
                               report=self._report, action_code=lambda: 136, get_simulated=self._sim)

    async def _frame(self):
        return JPEG

    async def _sim(self):
        return PNG

    async def _report(self, *a):
        return object()

    async def run(self, seconds):
        for _ in range(int(seconds)):
            self.clock.advance(1)
            await self.w.tick()
            for _ in range(5):
                await asyncio.sleep(0)
        if self.w._task:
            await self.w._task

    def kinds(self):
        out = []
        for b in self.fake.bodies:
            text = b["messages"][0]["content"][-1]["text"]
            out.append("compare" if "Picture 1" in text else "bed" if "start of a print" in text else "print")
        return out


async def test_saver_checks_every_3_minutes_and_compares_every_5th():
    rig = Rig()
    await rig.run(1)
    rig.state = "printing"
    await rig.run(300 + 180 * 10)
    kinds = rig.kinds()
    assert kinds[0] == "bed"
    prints = kinds.count("print")
    assert 10 <= prints <= 11  # every 3 minutes, not every minute
    assert kinds.count("compare") == (prints + 4) // 5  # the 1st, 6th, 11th ... check


async def test_without_saver_the_old_pace_is_kept():
    rig = Rig(save_tokens=False)
    await rig.run(1)
    rig.state = "printing"
    await rig.run(300 + 60 * 10)
    kinds = rig.kinds()
    assert kinds.count("print") >= 10 and kinds.count("compare") == kinds.count("print")


async def test_saver_still_looks_again_quickly_after_a_failure():
    rig = Rig()
    rig.fake.text = '{"plate_visible": true, "failure": true, "kind": "nest", "confidence": 0.95, "description": "x"}'
    rig.state = "printing"  # Guardian starts mid print: no bed check
    await rig.run(2)
    assert rig.kinds() == ["print", "compare"]
    await rig.run(50)
    assert rig.kinds() == ["print", "compare", "print"]  # second look after 45 s, no compare while confirming


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="FFmpeg is not installed here")
def test_shrink_picture_with_ffmpeg():
    import subprocess

    ffmpeg = shutil.which("ffmpeg")
    big = subprocess.run([ffmpeg, "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc=size=1920x1080",
                          "-frames:v", "1", "-f", "image2pipe", "-vcodec", "mjpeg", "pipe:1"],
                         capture_output=True, check=True).stdout
    small = shrink_picture(ffmpeg, big, 768)
    assert small and small[:2] == b"\xff\xd8" and len(small) < len(big)
    probe = subprocess.run([ffmpeg, "-hide_banner", "-i", "pipe:0"], input=small, capture_output=True).stderr.decode()
    assert "768x432" in probe
    assert shrink_picture(ffmpeg, b"not a picture", 768) is None
