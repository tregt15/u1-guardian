"""AI picture checks during prints, using a local vision model through Ollama.

- Bed check: when the printer starts its own bed check step (action code 136, PRINT_BED_DETECTING,
  seen on a real U1 about 30 s into a print). That is when the bed is in view. If that step does not
  come within BED_FALLBACK_S, the check runs then. Two pictures 5 s apart must both say "not clear".
  If the model says it cannot see the plate, there is no verdict.
- Print check: every `print_check_every_s` once the print has run PRINT_CHECK_AFTER_S. It needs
  PRINT_CONFIRMATIONS positive answers in a row (spaced CONFIRM_SPACING_S apart) before `ai_print_failure`
  is reported, and then stays quiet for REPORT_QUIET_S. Each question says what is being printed.
  (Seen 2026-11-11: with one picture and a 10 s second look, half printed sheep were called "knocked over
  bowls" again and again, which paused a good print twice.)

Both are `critical` and can pause the print through auto pause (owner's choice, 2026-11-09).
How well the models do on U1 pictures is UNVERIFIED. Every check result is kept for review.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections import deque
from pathlib import Path
from collections.abc import Awaitable, Callable
from typing import Any

from guardian.ai.ollama import Ollama, OllamaError
from guardian.ai.remote import RemoteAI, RemoteAiError, api_key
from guardian.clock import Clock, to_iso
from guardian.config import AiConfig

log = logging.getLogger(__name__)

BED_ACTION_CODE = 136  # PRINT_BED_DETECTING, verified name on the real U1
BED_FALLBACK_S = 120.0
BED_WINDOW_S = 240.0
PRINT_CHECK_AFTER_S = 300.0
CONFIRM_BED_S = 5.0
CONFIRM_PRINT_S = 10.0  # kept for older callers, no longer used by the print check
PRINT_CONFIRMATIONS = 3
CONFIRM_SPACING_S = 45.0
REPORT_QUIET_S = 1800.0
AVAILABILITY_EVERY_S = 60.0
REMOTE_CHECK_EVERY_S = 600.0  # a paid service: do not ask it every minute
# Token saver (ai.save_tokens), online services only. See docs/ai-token-use.md.
SAVER_PRINT_EVERY_S = 180.0  # print checks at most this often. A failure still gets its quick second and third look.
SAVER_COMPARE_EVERY = 5      # the watch only compare check (2 pictures) runs on every 5th print check
SAVER_IMAGE_PX = 768         # pictures are made this small (longest side) before they are sent
CHECK_MAX_TOKENS = 800       # answer limit for one picture check (with thinking on newer Claude models)
DIAGNOSIS_MAX_TOKENS = 2048

# Prompts tested on real U1 pictures (2026-11-09). The first version called two normal prints "spaghetti, 0.9".
# This version answered correctly on those and on an idle picture. Asking for a description first helped.
SYSTEM = ("You look at pictures from the camera inside a Snapmaker U1 3D printer. The camera looks across the build plate "
          "toward the back wall. On the right are four toolhead docks and a white purge bin. Most pictures show nothing wrong. "
          "Only report a problem you can clearly see. Answer only with JSON.")
PRINT_PROMPT = ("First describe in one plain sentence what is on the build plate. Then decide if the print is failing.\n"
         "A print is FAILING only if you clearly see on the build plate: a big messy nest of loose plastic strands where a solid part "
         "should be, a printed part that is knocked over or lying loose, or a big lump of plastic stuck around the nozzle.\n"
         "These are NORMAL and NOT failures: a solid printed part of any shape, a purge tower or block, thin single wisps or hairs of "
         "plastic, strands hanging from the toolheads or docks, the purge bin, an empty plate. If you cannot see the build plate, "
         "or you are not sure, it is not a failure.\n"
         'JSON: {"description": "one sentence", "plate_visible": true or false, "failure": true or false, '
         '"kind": "nest, knocked_over, nozzle_blob or none", "confidence": a number from 0 to 1}')
BED_PROMPT = ("This picture was taken at the start of a print. First describe in one plain sentence what is on the build plate. "
       "Then decide if the plate is clear for printing.\n"
       "It is NOT clear only if an object you can clearly see lies on the plate: an old print, a part, a tool, a scraper, or a "
       "clump of plastic bigger than a coin.\n"
       "It IS clear if the plate is empty or only has tiny specks, thin wisps, scratches, marks, reflections or texture. "
       "The printer's own parts, the docks and the purge bin do not count. If you cannot see the build plate, say so.\n"
       'JSON: {"description": "one sentence", "plate_visible": true or false, "clear": true or false, '
       '"objects": ["things on the plate"], "confidence": a number from 0 to 1}')


def context_text(c: dict) -> str:
    """What is being printed, so the model does not mistake half printed parts for a failure."""
    if not c:
        return ""
    lines = ["WHAT IS BEING PRINTED (from the print file):"]
    if c.get("objects"):
        names = sorted({str(n).split("_ID_")[0].split(".STL")[0].split(".stl")[0] for n in c["objects"]})
        lines.append(f"- {len(c['objects'])} object(s): {', '.join(names[:5])}.")
    if c.get("layer") and c.get("total_layers"):
        lines.append(f"- Layer {c['layer']} of {c['total_layers']} ({round(100 * c['layer'] / c['total_layers'])}% of the height).")
    if c.get("height_now") and c.get("height_total"):
        lines.append(f"- The parts are about {c['height_now']:.0f} mm tall now and will be {c['height_total']:.0f} mm tall when done.")
    if c.get("colors"):
        lines.append(f"- Filament colors: {', '.join(c['colors'])}.")
    lines.append("- A partly printed object is often an open, hollow shell (it can look like a bowl or a cup) standing on a "
                 "thin brim. That is normal, not a failure. Only call it a failure if a part is clearly loose, tipped "
                 "over off its brim, or replaced by a tangle of strands.")
    return "\n".join(lines) + "\n\n"


def _conf(v: Any) -> float:
    try:
        return max(0.0, min(1.0, float(v)))
    except (TypeError, ValueError):
        return 0.0


def _bool(v: Any) -> bool | None:
    if isinstance(v, bool):
        return v
    if isinstance(v, str) and v.strip().lower() in ("true", "yes"):
        return True
    if isinstance(v, str) and v.strip().lower() in ("false", "no"):
        return False
    return None


class AiService:
    """Shared by the picture checks and the diagnosis: one AI, one request at a time.
    Local (Ollama) or a service with an API key, as chosen in settings."""

    def __init__(self, cfg: AiConfig, clock: Clock, ollama: Ollama | None = None,
                 remote_transport=None, key_fn=None, shrink: Callable[[bytes, int], bytes | None] | None = None,
                 usage_file: Path | None = None) -> None:
        self.cfg = cfg
        self._shrink = shrink  # (picture, max_px) -> smaller JPEG or None. FFmpeg in the app.
        self._usage_file = usage_file
        self.usage = self._load_usage()
        # () -> (key, source). Default: only the environment variable. The app also reads the Settings page key.
        self._key_fn = key_fn or (lambda: (api_key(self.cfg.api_key_env), "env" if api_key(self.cfg.api_key_env) else None))
        self.clock = clock
        self.ollama = ollama or Ollama(cfg.ollama_url)
        self._remote_transport = remote_transport
        self.lock = asyncio.Lock()
        self.ollama_version: str | None = None
        self.model_ready = False
        self.remote_ok = False
        self.remote_message: str | None = None
        self._checked_mono: float | None = None
        self._checked_for: tuple | None = None

    @property
    def local(self) -> bool:
        return self.cfg.provider == "local"

    def remote(self) -> RemoteAI:
        return RemoteAI(self.cfg.provider, self.cfg.remote_url, self._key_fn()[0], self._remote_transport)

    async def refresh(self, force: bool = False) -> None:
        if self.ollama.url != self.cfg.ollama_url:  # the address was changed in settings
            self.ollama = Ollama(self.cfg.ollama_url, self.ollama.transport)
        key = (self.cfg.provider, self.cfg.ollama_url, self.cfg.remote_url, self.cfg.active_model,
               self._key_fn()[0][-6:])
        now = self.clock.monotonic()
        every = AVAILABILITY_EVERY_S if self.local else REMOTE_CHECK_EVERY_S
        if not force and self._checked_for == key and self._checked_mono is not None \
                and now - self._checked_mono < every:
            return
        self._checked_mono, self._checked_for = now, key
        if self.local:
            self.ollama_version = await self.ollama.version()
            self.model_ready = bool(self.ollama_version) and await self.ollama.has_model(self.cfg.model)
        else:
            self.remote_ok, self.remote_message = await self.remote().check(self.cfg.active_model)

    @property
    def usable(self) -> bool:
        if not self.cfg.enabled:
            return False
        if self.local:
            return bool(self.ollama_version) and self.model_ready
        return self.remote_ok

    @property
    def saving(self) -> bool:
        """Token saver on, and the AI is an online service that charges per token."""
        return self.cfg.save_tokens and not self.local

    async def ask(self, prompt: str, images: list[bytes] | None = None, *, num_ctx: int = 8192,
                  max_tokens: int = CHECK_MAX_TOKENS) -> dict:
        async with self.lock:
            if self.local:
                return await self.ollama.chat_json(self.cfg.active_model, prompt, images, system=SYSTEM,
                                                   timeout=self.cfg.timeout_s, num_ctx=num_ctx)
            self._roll_day()
            limit = self.cfg.daily_token_limit
            if limit and self.usage["today_in"] + self.usage["today_out"] >= limit:
                raise RemoteAiError(f"the daily token limit ({limit:,}) is used up. AI checks start again at midnight UTC, "
                                    "or raise the limit in Settings")
            if self.saving and images and self._shrink:
                images = [await self._smaller(b) for b in images]
            client = self.remote()
            try:
                return await client.chat_json(self.cfg.active_model, prompt, images, system=SYSTEM,
                                              timeout=self.cfg.timeout_s, max_tokens=max_tokens,
                                              low_effort=self.saving)
            finally:
                self._count(client.last_usage)

    async def _smaller(self, data: bytes) -> bytes:
        try:
            small = await asyncio.to_thread(self._shrink, data, SAVER_IMAGE_PX)
        except Exception:  # noqa: BLE001 - only a saving. Send the full picture.
            log.info("could not make the picture smaller", exc_info=True)
            small = None
        return small if small and len(small) < len(data) else data

    # ---- token count, online services only ----

    def _today(self) -> str:
        return self.clock.now_utc().date().isoformat()

    def _load_usage(self) -> dict[str, Any]:
        blank = {"day": None, "today_in": 0, "today_out": 0, "today_calls": 0, "total_in": 0, "total_out": 0,
                 "total_calls": 0}
        if self._usage_file and self._usage_file.is_file():
            try:
                saved = json.loads(self._usage_file.read_text(encoding="utf-8"))
                blank.update({k: saved[k] for k in blank if k in saved})
            except (OSError, ValueError, TypeError):
                log.info("could not read the AI token count, starting at 0")
        return blank

    def _roll_day(self) -> None:
        if self.usage["day"] != self._today():
            self.usage.update(day=self._today(), today_in=0, today_out=0, today_calls=0)

    def _count(self, used: tuple[int, int] | None) -> None:
        self._roll_day()
        tin, tout = used or (0, 0)
        u = self.usage
        u["today_in"] += tin
        u["today_out"] += tout
        u["today_calls"] += 1
        u["total_in"] += tin
        u["total_out"] += tout
        u["total_calls"] += 1
        if self._usage_file:
            try:
                self._usage_file.parent.mkdir(parents=True, exist_ok=True)
                self._usage_file.write_text(json.dumps(u), encoding="utf-8")
            except OSError:
                log.info("could not save the AI token count", exc_info=True)

    def status(self) -> dict[str, Any]:
        return {"enabled": self.cfg.enabled, "provider": self.cfg.provider, "model": self.cfg.active_model,
                "ollama_url": self.cfg.ollama_url, "ollama_version": self.ollama_version,
                "ollama_found": bool(self.ollama_version), "model_ready": self.model_ready if self.local else self.remote_ok,
                "remote_url": self.cfg.remote_url if self.cfg.provider == "openai" else None,
                "api_key_env": self.cfg.api_key_env, "api_key_found": bool(self._key_fn()[0]),
                "api_key_source": self._key_fn()[1], "api_key_hint": _hint(self._key_fn()[0]),
                "remote_message": None if self.local else self.remote_message,
                "save_tokens": self.saving, "daily_token_limit": self.cfg.daily_token_limit,
                "usage": None if self.local else self._usage_view(),
                "usable": self.usable, "download": self.ollama.pull_state.as_dict()}

    def _usage_view(self) -> dict[str, Any]:
        self._roll_day()
        return dict(self.usage)


def _hint(key: str) -> str | None:
    return ("..." + key[-4:]) if len(key) >= 8 else ("set" if key else None)


ReportFn = Callable[..., Awaitable[Any]]


# Compare check (added 2026-11-13). The AI gets the camera picture and a simulated picture made from the print file through
# the camera setup (camera/simulate.py), and says what is different. WATCH ONLY: the answer is kept for review and shown on
# the dashboard. It does not raise an incident or pause a print. (A 7B model said "fine" on the top down drawing even with
# 7 of 8 parts missing, so how well this works on the real U1 is UNVERIFIED.)
COMPARE_PROMPT = ("Picture 1 is a real photo from the camera inside a 3D printer. Picture 2 is a computer drawing of what the same "
                  "camera should see right now, made from the print file. It is from the same viewpoint. It is a 3D model "
                  "of the printer with the print so far drawn in plain colors. The cables, the bin contents and small details "
                  "are not live and can differ. Its edges can be a little off.\n"
                  "Compare them on the build plate only. List what is different: a part that is in the drawing but missing or "
                  "fallen in the photo, plastic in the photo where the drawing is empty (loose strands, a lump, a part that moved), "
                  "or a part that is a very different size or shape. Ignore the toolheads, docks, purge bin, small color or edge "
                  "differences and lighting.\n"
                  'JSON: {"description": "one sentence on what you see in each", "matches": true or false, '
                  '"differences": ["each real difference"], "kind": "missing_part, extra_plastic, moved or none", '
                  '"confidence": a number from 0 to 1}')


class VisionWatcher:
    def __init__(self, ai: AiService, clock: Clock, *, print_state: Callable[[], str | None],
                 get_frame: Callable[[], Awaitable[bytes | None]], report: ReportFn,
                 save_evidence: Callable[[Any, list[bytes]], Any] | None = None,
                 action_code: Callable[[], Any] = lambda: None,
                 context: Callable[[], dict] = lambda: {},
                 failure_severity: Callable[[], str] = lambda: "critical",
                 get_simulated: Callable[[], Awaitable[bytes | None]] | None = None) -> None:
        self._get_simulated = get_simulated
        self.ai = ai
        self.cfg = ai.cfg
        self.clock = clock
        self._print_state = print_state
        self._get_frame = get_frame
        self._report = report
        self._save_evidence = save_evidence
        self._action_code = action_code
        self._context = context
        self._failure_severity = failure_severity
        self._streak: list[tuple[bytes, dict]] = []
        self._last_report: float | None = None
        self._warm_task: asyncio.Task | None = None
        self._prev_state: str | None = None
        self._seen_state = False
        self._print_start: float | None = None
        self._bed_done = False
        self._last_print_check: float | None = None
        self._task: asyncio.Task | None = None
        self.results: deque[dict] = deque(maxlen=30)
        self.checks_run = 0
        self._print_checks = 0  # print checks this print, for the compare check under the token saver

    # ---- decisions, once a second ----

    async def tick(self) -> None:
        state = self._print_state()
        if self._seen_state and state == "printing" and self._prev_state not in ("printing", "paused"):
            self._print_start, self._bed_done, self._last_print_check = self.clock.monotonic(), False, None
            self._streak, self._last_report, self._print_checks = [], None, 0
            if self.cfg.enabled:  # load the model now, so the bed check does not wait a minute for it
                self._warm_task = asyncio.create_task(self._warm())
        if state not in ("printing", "paused"):
            self._print_start = None
        if state is not None:
            self._seen_state = True
        self._prev_state = state

        if not self.cfg.enabled or state != "printing" or (self._task and not self._task.done()):
            return
        await self.ai.refresh()
        if not self.ai.usable:
            return
        now = self.clock.monotonic()
        since_start = now - self._print_start if self._print_start is not None else None
        if self.cfg.bed_check and not self._bed_done and since_start is not None:
            if since_start > BED_WINDOW_S:
                self._bed_done = True
                self._remember("bed", None, "skipped: no camera picture during the printer's bed check")
            elif self._action_code() == BED_ACTION_CODE or since_start >= BED_FALLBACK_S:
                self._task = asyncio.create_task(self._bed_check())
                return
        if self.cfg.print_check and (since_start is None or since_start >= PRINT_CHECK_AFTER_S):
            every = self.cfg.print_check_every_s
            if self.ai.saving:
                every = max(every, SAVER_PRINT_EVERY_S)
            if self._streak:  # a failure was seen: look again soon, saver or not
                every = min(every, CONFIRM_SPACING_S)
            if self._last_print_check is None or now - self._last_print_check >= every:
                self._last_print_check = now
                self._task = asyncio.create_task(self._print_check())

    # ---- checks ----

    async def _frame(self) -> bytes | None:
        try:
            return await self._get_frame()
        except Exception:  # noqa: BLE001
            log.exception("could not get a camera picture for the AI check")
            return None

    async def _ask(self, kind: str, frame: bytes) -> dict | None:
        try:
            self.checks_run += 1
            prompt = BED_PROMPT if kind == "bed" else context_text(self._context()) + PRINT_PROMPT
            return await self.ai.ask(prompt, [frame])
        except OllamaError as exc:
            self._remember(kind, None, f"AI error: {exc}")
            return None

    async def look_at_plate(self, frame: bytes) -> dict | None:
        """One look at a camera picture with the plate question (used before a print is started). None if the AI failed."""
        return await self._ask("bed", frame)

    async def _bed_check(self) -> None:
        first = await self._frame()
        if first is None:
            return  # no fresh picture yet. Try again next tick (still inside the window).
        self._bed_done = True
        a = await self._ask("bed", first)
        if a is None:
            return
        if _bool(a.get("plate_visible")) is False:
            self._remember("bed", a, "build plate not visible, no verdict")
            return
        bad = _bool(a.get("clear")) is False and _conf(a.get("confidence")) >= self.cfg.min_confidence
        self._remember("bed", a, "not clear, checking again" if bad else "clear")
        if not bad:
            return
        await asyncio.sleep(CONFIRM_BED_S)
        second = await self._frame()
        b = await self._ask("bed", second) if second else None
        if b is None:
            return
        confirmed = (_bool(b.get("plate_visible")) is not False and _bool(b.get("clear")) is False
                     and _conf(b.get("confidence")) >= self.cfg.min_confidence)
        self._remember("bed", b, "not clear (confirmed)" if confirmed else "clear on the second look, no alert")
        if confirmed:
            objects = b.get("objects") or a.get("objects") or []
            what = ", ".join(str(o) for o in objects[:5]) if isinstance(objects, list) else str(objects)
            await self._fire("ai_bed_not_clear", f"The AI sees something on the build plate"
                             + (f" ({what})" if what else "") + f": {b.get('description') or a.get('description')}",
                             [first, second], a, b)

    async def _print_check(self) -> None:
        frame = await self._frame()
        if frame is None:
            self._remember("print", None, "skipped: no fresh camera picture")
            return
        a = await self._ask("print", frame)
        self._print_checks += 1
        # The token saver runs the compare check (two pictures, watch only) on every 5th check, and not while a failure
        # is being confirmed.
        if not self.ai.saving or (not self._streak and self._print_checks % SAVER_COMPARE_EVERY == 1):
            await self._compare(frame)
        if a is None:
            return
        bad = (_bool(a.get("plate_visible")) is not False and _bool(a.get("failure")) is True
               and _conf(a.get("confidence")) >= self.cfg.min_confidence)
        if not bad:
            self._remember("print", a, "looks fine" if not self._streak else "fine this time, no alert")
            self._streak = []
            return
        self._streak.append((frame, a))
        n = len(self._streak)
        if n < PRINT_CONFIRMATIONS:
            self._remember("print", a, f"failure seen ({n} of {PRINT_CONFIRMATIONS} needed), checking again")
            return
        now = self.clock.monotonic()
        streak, self._streak = self._streak, []
        if self._last_report is not None and now - self._last_report < REPORT_QUIET_S:
            self._remember("print", a, "failure seen again, already reported in the last 30 minutes")
            return
        self._last_report = now
        self._remember("print", a, f"failure (confirmed {PRINT_CONFIRMATIONS} times)")
        kinds = ", ".join(sorted({str(x.get("kind")) for _, x in streak if x.get("kind")})) or "unknown"
        await self._fire("ai_print_failure", f"The AI saw a print failure ({kinds}) {PRINT_CONFIRMATIONS} times in a row: "
                         f"{a.get('description')}", [f for f, _ in streak], streak[0][1], a,
                         severity=self._failure_severity())

    async def _compare(self, frame: bytes) -> None:
        """Ask the AI to compare the camera picture with the simulated one. Only recorded, never an alert."""
        if self._get_simulated is None:
            return
        try:
            sim = await self._get_simulated()
        except Exception:  # noqa: BLE001
            log.exception("could not make the simulated picture")
            return
        if not sim:
            return
        try:
            self.checks_run += 1
            a = await self.ai.ask(COMPARE_PROMPT, [frame, sim])
        except OllamaError as exc:
            self._remember("compare", None, f"AI error: {exc}")
            return
        if _bool(a.get("matches")) is False and _conf(a.get("confidence")) >= self.cfg.min_confidence:
            diff = a.get("differences")
            what = ", ".join(str(d) for d in diff[:3]) if isinstance(diff, list) and diff else str(a.get("kind") or "unknown")
            self._remember("compare", a, f"differs from the print file: {what} (watch only, no alert)")
        else:
            self._remember("compare", a, "matches the print file" if _bool(a.get("matches")) else "no clear difference")

    async def _warm(self) -> None:
        try:
            await self.ai.refresh()
            if self.ai.usable and self.ai.local:
                await self.ai.ollama.warm(self.cfg.model)
        except Exception:  # noqa: BLE001 - only a speed-up
            log.info("could not load the AI model ahead of time", exc_info=True)

    async def _fire(self, event_type: str, summary: str, frames: list[bytes], a: dict, b: dict,
                    severity: str = "critical") -> None:
        meta = {"summary": summary, "model": self.cfg.active_model, "first_answer": a, "second_answer": b,
                "note": "AI result. It can be wrong."}
        try:
            result = await self._report(event_type, "guardian_ai", severity, event_type, meta)
        except Exception:  # noqa: BLE001
            log.exception("could not report %s", event_type)
            return
        if self._save_evidence and result is not None:
            try:
                self._save_evidence(result, frames)
            except Exception:  # noqa: BLE001
                log.exception("could not save the AI pictures")

    def _remember(self, kind: str, answer: dict | None, verdict: str) -> None:
        self.results.appendleft({"ts_utc": to_iso(self.clock.now_utc()), "check": kind, "verdict": verdict,
                                 "answer": answer})
        if "confirmed" in verdict or "error" in verdict.lower():
            log.warning("AI %s check: %s %s", kind, verdict, answer or "")

    def status(self) -> dict[str, Any]:
        return {"checks_run": self.checks_run, "recent": list(self.results)[:10],
                "busy": bool(self._task and not self._task.done())}

