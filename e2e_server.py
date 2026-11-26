#!/usr/bin/env python3
"""E2E Cantonese voice agent: caller audio in, spoken reply out.

    Default (MODE=hybrid):  gpt-realtime-2 hears the caller and writes the reply (text)
                         ->  MiniMax speech-2.8-turbo (our own MiniMax account) speaks it.
    Backup  (MODE=cascade, and automatic if Realtime fails):
                         gpt-4o-mini-transcribe -> gpt-4.1-mini -> MiniMax.

One WebSocket connection is one phone call (CantoBench E2E pillar):

    hello{pillar:e2e}        -> ready
    turn{index,text?}, PCM frames, end_of_utterance
                             -> speaking{index}, PCM frames, turn_done{index}
    barge_in{index}          -> stop now, turn_done{index, yielded:true}

Open http://127.0.0.1:8100 in Chrome for the test page (button, then speak).

    .venv/bin/python e2e_server.py            # real models
    .venv/bin/python e2e_server.py --mock     # no OpenAI: canned replies, real voice
    MODE=cascade  .venv/bin/python e2e_server.py   # separate ASR + GPT + MiniMax

The same server also answers as an ASR endpoint (hello pillar "asr"), for the
portal captions and for "My model reads text".
    cloudflared tunnel --protocol http2 --url http://127.0.0.1:8100   # wss:// URL for the portal

Keys come from .env (OPENAI_API_KEY, MINI_API_KEY) and are never printed.
"""
from __future__ import annotations

import asyncio
import hashlib
import io
import json
import os
import random
import sys
import time
import wave
from typing import AsyncIterator, Dict, List, Optional

import httpx
import websockets
from websockets.asyncio.server import serve
from websockets.datastructures import Headers
from websockets.http11 import Response

from tts_text import Chunker, detect_language, is_closing, is_goodbye, normalize, sounds_upset

try:
    from realtime_brain import RealtimeError, RealtimeSession, SpareSession
except Exception:  # noqa: BLE001  (only needed for MODE=realtime/hybrid)
    RealtimeSession = None
    SpareSession = None

    class RealtimeError(RuntimeError):
        pass

HERE = os.path.dirname(os.path.abspath(__file__))


def load_dotenv(path: str) -> None:
    if not os.path.isfile(path):
        return
    with open(path, encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            os.environ.setdefault(key.strip(), value.strip().strip("\"'"))


load_dotenv(os.path.join(HERE, ".env"))

# ---------------------------------------------------------------- settings
PORT = int(os.environ.get("PORT", "8100"))
MOCK = "--mock" in sys.argv or os.environ.get("MOCK") == "1"
# hybrid (default): OpenAI Realtime hears + writes text, MiniMax speaks it.
# cascade: our ASR -> GPT text -> MiniMax.  realtime: OpenAI voice end to end
# (prefer e2e_realtime_server.py for that).
MODE = os.environ.get("MODE", "hybrid").lower()
RATE = 16000
FRAME = 3200  # 100 ms of 16 kHz mono s16le

ASR_MODEL = os.environ.get("ASR_MODEL", "gpt-4o-mini-transcribe")
ASR_BACKUP_MODEL = os.environ.get("ASR_BACKUP_MODEL", "gpt-transcribe")
ASR_LANGUAGES = [x for x in os.environ.get("ASR_LANGUAGES", "yue").split(",") if x]
ASR_TIMEOUT = float(os.environ.get("ASR_TIMEOUT", "5"))

CHAT_MODEL = os.environ.get("CHAT_MODEL", "gpt-4.1-mini")
CHAT_BACKUP_MODEL = os.environ.get("CHAT_BACKUP_MODEL", "gpt-4.1")
CHAT_REASONING = os.environ.get("CHAT_REASONING", "minimal")
CHAT_TIMEOUT = float(os.environ.get("CHAT_TIMEOUT", "8"))
HISTORY_TURNS = int(os.environ.get("HISTORY_TURNS", "12"))

TTS_MODEL = os.environ.get("TTS_MODEL", "speech-2.8-turbo")  # ~0.1 s faster and steadier than -hd
# Our own MiniMax account (MINI_API_KEY), international server.
MINIMAX_URL = os.environ.get("MINIMAX_URL", "https://api.minimax.io/v1/t2a_v2")
VOICE_ID = os.environ.get("MINIMAX_VOICE", "Cantonese_KindWoman")
PITCH = int(os.environ.get("MINIMAX_PITCH", "1"))  # whole numbers only, -12..12
EMOTION = os.environ.get("MINIMAX_EMOTION", "neutral")
# Mandarin replies use a native Mandarin voice (the Cantonese voice has an accent);
# English replies keep the Cantonese voice. Picked by ear (tuning/lang_voices.mp3).
MANDARIN_VOICE = os.environ.get("MINIMAX_VOICE_ZH", "Chinese (Mandarin)_Warm_Girl")
MANDARIN_PITCH = int(os.environ.get("MINIMAX_PITCH_ZH", "-1"))


def voice_for(lang: str) -> tuple:
    """(voice_id, pitch) for a reply in this language."""
    if lang == "zh":
        return MANDARIN_VOICE, MANDARIN_PITCH
    return VOICE_ID, PITCH  # picked by ear (tuning/colleague_*.mp3)
SPEED = float(os.environ.get("MINIMAX_SPEED", "1.05"))
TTS_TIMEOUT = float(os.environ.get("TTS_TIMEOUT", "10"))  # max wait for the next audio bytes (hedge covers slow starts)
TTS_PARALLEL = int(os.environ.get("TTS_PARALLEL", "2"))
# fal hangs on some requests: fire another every HEDGE_AFTER_S, up to this many in total.
TTS_MAX_TRIES = int(os.environ.get("TTS_MAX_TRIES", "4"))

# Short acknowledgement played the moment we know what was said, so the caller
# hears us within ~1 s while the real answer is still being made.
FILLERS_ON = os.environ.get("FILLERS", "0") == "1"  # off by choice; FILLERS=1 turns the backup-path openers on
# Send audio at most this far ahead of real time, so a barge-in stops quickly
# and we know roughly how much of the reply was heard.
LEAD_S = float(os.environ.get("LEAD_S", "0.5"))
# If no audio is out this long before the deadline, play the fallback clip.
DEADLINE_MARGIN_S = float(os.environ.get("DEADLINE_MARGIN_S", "1.2"))
# If nothing is heard this long after the caller stops (fal is slow), say
# LATE_FILLER (edit it in prompts.py) once. 0 = off.
LATE_FILLER_S = float(os.environ.get("LATE_FILLER_S", "2.5"))
# First reply of a call only: say GREETING (prompts.py) first, while ChatGPT and
# MiniMax make the answer. It starts as soon as the answer's first sentence is
# ready, or after GREETING_WAIT_S at the latest, so the answer follows it with
# little gap. Set GREETING = "" in prompts.py to turn it off.
GREETING_WAIT_S = float(os.environ.get("GREETING_WAIT_S", "2.0"))
GREETING_SPEED = float(os.environ.get("GREETING_SPEED", "0.9"))
# The portal shows the "text" of our speaking frame as the agent's caption. If
# the reply's full text isn't written yet when the first audio goes out, wait at
# most this long for it, then send what we have.
CAPTION_WAIT_S = float(os.environ.get("CAPTION_WAIT_S", "0.3"))  # a bit slower than replies
# Keep fal's MiniMax endpoint warm with a tiny request every N s (0 = off).
KEEP_WARM_S = float(os.environ.get("KEEP_WARM_S", "30"))
TURN_LOG = os.path.join(HERE, "runs", "e2e_turns.jsonl")
CACHE_DIR = os.path.join(HERE, "cache")

LANG_BOOST = {"yue": "Chinese,Yue", "en": "English", "zh": "Chinese"}
LANG_RULE = {
    "yue": "今次用香港廣東話口語回覆。",
    "en": "The customer is speaking English now. Reply in natural, friendly English.",
    "zh": "客户现在讲普通话，今次用简体中文普通话回覆。",
}

from prompts import COMPANY, FALLBACK, FILLERS, GOODBYE, GREETING, LATE_FILLER, SYSTEM_PROMPT  # noqa: E402  (shared with the realtime server)

# ---------------------------------------------------------------- clients
_http: Optional[httpx.AsyncClient] = None
_openai = None


def http() -> httpx.AsyncClient:
    global _http
    if _http is None:
        _http = httpx.AsyncClient(
            timeout=httpx.Timeout(TTS_TIMEOUT, connect=4.0),
            limits=httpx.Limits(max_keepalive_connections=10, keepalive_expiry=120),
        )
    return _http


def openai_client():
    global _openai
    if _openai is None:
        from openai import AsyncOpenAI

        _openai = AsyncOpenAI(max_retries=0)
    return _openai


def log(msg: str) -> None:
    print(f"{time.strftime('%H:%M:%S')} {msg}", flush=True)


# ---------------------------------------------------------------- TTS
async def tts_stream(text: str, lang: str = "yue", emotion: str = EMOTION,
                     speed: Optional[float] = None) -> AsyncIterator[bytes]:
    """Yield raw 16 kHz mono s16le PCM as MiniMax streams it (no ffmpeg needed)."""
    voice, pitch = voice_for(lang)
    body = {
        "model": TTS_MODEL,
        "text": text,
        "stream": True,
        "stream_options": {"exclude_aggregated_audio": True},  # don't resend the whole clip at the end
        "voice_setting": {"voice_id": voice, "speed": speed or SPEED, "emotion": emotion, "pitch": pitch},
        "language_boost": LANG_BOOST.get(lang, "Chinese,Yue"),
        "audio_setting": {"sample_rate": RATE, "format": "pcm", "channel": 1},
    }
    key = os.environ.get("MINI_API_KEY", "")
    async with http().stream(
        "POST", MINIMAX_URL, json=body, headers={"Authorization": f"Bearer {key}"},
    ) as resp:
        if resp.status_code != 200:
            detail = (await resp.aread())[:200]
            raise RuntimeError(f"TTS HTTP {resp.status_code}: {detail!r}")
        got_audio = False
        async for line in resp.aiter_lines():
            # Each event is "data: {json}"; audio is hex-encoded PCM. An error
            # comes back as plain JSON with base_resp.status_code != 0.
            line = line.strip()
            if not line:
                continue
            try:
                event = json.loads(line[5:] if line.startswith("data:") else line)
            except ValueError:
                continue
            err = event.get("base_resp") or {}
            if err.get("status_code"):
                raise RuntimeError(f"TTS error {err.get('status_code')}: {err.get('status_msg')}")
            data = event.get("data") or {}
            if data.get("status") == 1 and data.get("audio"):
                pcm = bytes.fromhex(data["audio"])
                if len(pcm) % 2:
                    pcm = pcm[:-1]
                if pcm:
                    got_audio = True
                    yield pcm
        if not got_audio:
            raise RuntimeError("TTS returned no audio")


HEDGE_AFTER_S = float(os.environ.get("HEDGE_AFTER_S", "2.0"))


async def tts_stream_retry(text: str, lang: str, emotion: str,
                           speed: Optional[float] = None) -> AsyncIterator[bytes]:
    """tts_stream with a hedge: fal sometimes takes 7-20 s to start. If there is
    no audio after HEDGE_AFTER_S (or the first try fails before any audio), a
    second request starts (default Cantonese boost) and whichever produces
    audio first is used; the other is cancelled."""
    attempts: List[tuple] = []  # (task, queue)

    def start(use_lang: str) -> None:
        q: asyncio.Queue = asyncio.Queue()

        async def run() -> None:
            try:
                async for block in tts_stream(text, use_lang, emotion, speed):
                    await q.put(("data", block))
                await q.put(("end", None))
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                await q.put(("fail", exc))

        attempts.append((asyncio.create_task(run()), q))

    async def first_event(i: int):
        return i, await attempts[i][1].get()

    start(lang)
    winner = None
    first = None
    failures: List[Exception] = []
    try:
        t_start = time.monotonic()
        pending = {asyncio.ensure_future(first_event(0))}
        t_last = time.monotonic()

        def another(why: str) -> None:
            nonlocal t_last
            t_last = time.monotonic()
            log(f"[tts] {why}, request {len(attempts) + 1} for {text[:15]!r}")
            start("yue")
            pending.add(asyncio.ensure_future(first_event(len(attempts) - 1)))

        while winner is None:
            more = len(attempts) < TTS_MAX_TRIES
            timeout = max(0.05, HEDGE_AFTER_S - (time.monotonic() - t_last)) if more else None
            done, pending = await asyncio.wait(pending, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
            if not done:  # all tries so far are slow: fire one more
                another(f"no audio after {time.monotonic() - t_start:.1f}s")
                continue
            for d in done:
                i, (kind, val) = d.result()
                if kind == "fail":
                    failures.append(val)
                    if len(attempts) < TTS_MAX_TRIES:
                        another(f"{type(val).__name__}")
                elif winner is None:
                    winner, first = i, (kind, val)
            if winner is None and not pending:
                raise RuntimeError(f"TTS failed: {failures[-1] if failures else 'no audio'}")
        for p in pending:
            p.cancel()
        for i, (task, _) in enumerate(attempts):
            if i != winner:
                task.cancel()
        kind, val = first
        q = attempts[winner][1]
        while kind == "data":
            yield val
            kind, val = await q.get()
        if kind == "fail":
            raise val
    finally:
        for task, _ in attempts:
            task.cancel()


async def tts_bytes(text: str, lang: str = "yue", emotion: str = EMOTION,
                    speed: Optional[float] = None) -> bytes:
    return b"".join([b async for b in tts_stream_retry(text, lang, emotion, speed)])


def clip_speed(text: str) -> float:
    return GREETING_SPEED if text == GREETING else SPEED


CLIPS: Dict[str, bytes] = {}


async def load_clips() -> list:
    """Pre-make filler and fallback audio once; cached on disk across restarts.
    Returns the (text, lang) pairs that could not be made (fal stalled)."""
    os.makedirs(CACHE_DIR, exist_ok=True)
    wanted = [(t, lang) for lang, d in FILLERS.items() for t in d.values()]
    wanted += [(t, "yue") for t in FALLBACK.values()]
    wanted += [(t, lang) for lang, t in GOODBYE.items()]
    if LATE_FILLER:
        wanted.append((LATE_FILLER, "yue"))
    if GREETING:
        wanted.append((GREETING, "yue"))
    missing = []
    for text, lang in wanted:
        tag = hashlib.sha1(f"{text}|{voice_for(lang)}|{clip_speed(text)}|{EMOTION}|{lang}".encode()).hexdigest()[:12]
        path = os.path.join(CACHE_DIR, f"{tag}.pcm")
        if os.path.isfile(path):
            with open(path, "rb") as fh:
                CLIPS[text] = fh.read()
            continue
        try:
            pcm = await asyncio.wait_for(tts_bytes(text, lang, speed=clip_speed(text)), timeout=15)
            if pcm:
                with open(path, "wb") as fh:
                    fh.write(pcm)
                CLIPS[text] = pcm
        except Exception as exc:  # noqa: BLE001
            log(f"[clips] could not make {text!r}: {type(exc).__name__} {exc}")
        if text not in CLIPS:
            missing.append((text, lang))
    log(f"[clips] {len(CLIPS)}/{len(set(t for t, _ in wanted))} ready")
    return missing


async def retry_missing_clips(missing: list) -> None:
    """fal sometimes stalls at start-up: keep trying the missing clips in the
    background so the fixed lines appear within a minute or two."""
    while missing:
        log(f"[clips] {len(missing)} not recorded yet (fal slow); retrying in 15 s")
        await asyncio.sleep(15)
        missing = await load_clips()
    log("[clips] all recorded")


# ---------------------------------------------------------------- ASR
def pcm_to_wav(pcm: bytes) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(RATE)
        w.writeframes(pcm)
    return buf.getvalue()


ASR_PROMPT = (
    f"香港{COMPANY}保險客服電話，客人講廣東話為主，夾雜英文，有時講普通話。"
    "保單號碼例如 PH-2026-0000-0000。出世日期、身份證最後四個字、補發保單、搬屋、地址、"
    "claim、保費、copy、OTP、SMS、email。"
)


async def transcribe(pcm: bytes) -> str:
    if MOCK:
        return "我想問下我份醫療保險可唔可以claim物理治療？"
    wav = pcm_to_wav(pcm)
    last_exc: Optional[Exception] = None
    for model in (ASR_MODEL, ASR_BACKUP_MODEL):
        f = io.BytesIO(wav)
        f.name = "turn.wav"
        kwargs = {"model": model, "file": f, "prompt": ASR_PROMPT, "timeout": ASR_TIMEOUT}
        if model == "gpt-transcribe" and ASR_LANGUAGES:
            kwargs["extra_body"] = {"languages": ASR_LANGUAGES}
        try:
            result = await openai_client().audio.transcriptions.create(**kwargs)
            return str(result.text or "").strip()
        except Exception as exc:  # noqa: BLE001
            last_exc = exc
            log(f"[asr] {model} failed: {str(exc)[:160]}")
    raise RuntimeError(f"ASR failed: {last_exc}")


# ---------------------------------------------------------------- LLM
MOCK_REPLY = "物理治療一般都可以claim㗎，不過要睇你份計劃有冇包門診。你可唔可以話我知你嘅保單號碼，我幫你check下？"


MOCK_REPLY_EN = "A claim usually takes about ten working days once we have all the documents. Would you like me to email you the claim form?"


async def chat_stream(messages: List[dict]) -> AsyncIterator[str]:
    if MOCK:
        reply = MOCK_REPLY_EN if "Reply in natural" in messages[0]["content"] else MOCK_REPLY
        for i in range(0, len(reply), 3):
            await asyncio.sleep(0.03)
            yield reply[i:i + 3]
        return
    last_exc: Optional[Exception] = None
    for model in (CHAT_MODEL, CHAT_BACKUP_MODEL):
        extra = {}
        if CHAT_REASONING and model.startswith(("gpt-5", "o")):
            extra["reasoning_effort"] = CHAT_REASONING
        got_any = False
        try:
            stream = await openai_client().chat.completions.create(
                model=model, messages=messages, stream=True, timeout=CHAT_TIMEOUT, **extra
            )
            async for chunk in stream:
                delta = chunk.choices[0].delta.content if chunk.choices else None
                if delta:
                    got_any = True
                    yield delta
            return
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            if got_any:  # half a reply already spoken: don't start over
                raise
            last_exc = exc
            log(f"[llm] {model} failed: {str(exc)[:160]}")
    raise RuntimeError(f"LLM failed: {last_exc}")


# ---------------------------------------------------------------- one call
class Call:
    """State for one WebSocket connection = one phone call (or ASR clips)."""

    def __init__(self, ws):
        self.ws = ws
        self.pillar = "e2e"
        self.history: List[dict] = []
        self.greeting_turn_used = False  # set once a reply has made sound; only the first gets GREETING
        self.deadline_ms = 8000
        self.index = 0
        self.turn_text = ""
        self.pcm = bytearray()
        self.task: Optional[asyncio.Task] = None
        self.task_index: Optional[int] = None
        self.debug = False  # only our test page asks for text; the portal never does
        # Caller pressed again before hearing anything: keep what they said.
        self.carry_pcm = b""
        self.carry_text = ""
        # OpenAI Realtime session (MODE=realtime/hybrid), opened at hello.
        self.rt = None
        self.rt_open: Optional[asyncio.Task] = None
        self.rt_note = ""

    async def send_json(self, payload: dict) -> None:
        try:
            await self.ws.send(json.dumps(payload, ensure_ascii=False))
        except websockets.exceptions.ConnectionClosed:
            pass

    async def run(self) -> None:
        try:
            await self._loop()
        finally:
            await self.yield_turn(send=False)
            if self.rt is not None:
                await self.rt.close()

    async def _loop(self) -> None:
        async for raw in self.ws:
            if isinstance(raw, (bytes, bytearray)):
                self.pcm.extend(raw)
                continue
            try:
                msg = json.loads(raw)
            except ValueError:
                continue
            kind = msg.get("type")
            if kind == "hello":
                self.pillar = msg.get("pillar") or "e2e"
                self.deadline_ms = int(msg.get("deadline_ms") or 8000)
                self.debug = bool(msg.get("debug"))
                self.pcm = bytearray()
                accept = (msg.get("clip") or {}).get("encoding", "pcm_s16le_16k")
                await self.send_json({"type": "ready", "accept": accept})
                log(f"[call] hello {json.dumps(msg, ensure_ascii=False)[:200]}")
                if self.pillar not in ("e2e", "asr"):
                    await self.send_json({"type": "error", "code": "UNSUPPORTED_FORMAT"})
                    return
                if self.pillar == "e2e" and MODE in ("realtime", "hybrid") and not MOCK:
                    self.rt_open = asyncio.create_task(self.open_realtime())
            elif kind == "turn":
                await self.yield_turn()  # a new turn always wins over an old one
                self.index = int(msg.get("index", self.index))
                self.turn_text = str(msg.get("text") or "").strip()
                self.pcm = bytearray()
            elif kind in ("end_of_utterance", "end_of_turn"):
                if self.pillar == "asr":
                    pcm = bytes(self.pcm)
                    self.pcm = bytearray()
                    self.task = asyncio.create_task(self.asr_reply(pcm))
                    continue
                pcm = self.carry_pcm + bytes(self.pcm)
                text = (self.carry_text + " " + self.turn_text).strip()
                self.carry_pcm, self.carry_text = b"", ""
                self.pcm = bytearray()
                index = self.index
                self.task_index = index
                self.task = asyncio.create_task(self.answer(index, text, pcm))
            elif kind == "barge_in":
                await self.yield_turn(int(msg.get("index", self.index)))

    async def asr_reply(self, pcm: bytes) -> None:
        """ASR pillar: one transcript per clip (captions / "reads text")."""
        t0 = time.monotonic()
        try:
            text = ""
            if len(pcm) >= RATE * 2 * 0.3:
                text = await asyncio.wait_for(transcribe(pcm), ASR_TIMEOUT * 2 + 1)
            await self.send_json({"type": "transcript", "text": text})
            log(f"[asr] {int((time.monotonic() - t0) * 1000)}ms {len(pcm) / (RATE * 2):.1f}s audio -> {text[:50]}")
        except Exception as exc:  # noqa: BLE001
            log(f"[asr] ERROR {exc}")
            await self.send_json({"type": "error", "code": "MODEL_UNAVAILABLE"})

    async def open_realtime(self) -> None:
        if RealtimeSession is None:
            log("[rt] realtime_brain could not be imported; using cascade")
            return
        if SPARE is not None:  # use the pre-warmed spare if there is one
            rt = SPARE.take()
            if rt is not None:
                self.rt = rt
                return
        rt = new_realtime_session()
        try:
            await rt.open()
            self.rt = rt
        except Exception as exc:  # noqa: BLE001
            log(f"[rt] could not open ({exc}); this call uses the cascade instead")
            await rt.close()

    async def get_realtime(self):
        if self.rt_open is not None and not self.rt_open.done():
            try:
                await asyncio.wait_for(asyncio.shield(self.rt_open), timeout=3)
            except Exception:  # noqa: BLE001
                pass
        if self.rt is not None and self.rt.ok:
            return self.rt
        return None

    async def yield_turn(self, index: Optional[int] = None, send: bool = True) -> None:
        """Stop the reply in flight. Used for barge-in and overlapping turns."""
        task = self.task
        if task is None or task.done():
            return
        task.cancel()
        try:
            await asyncio.wait_for(asyncio.shield(task), timeout=0.3)
        except (asyncio.CancelledError, asyncio.TimeoutError, Exception):  # noqa: BLE001
            pass
        if send and self.pillar == "e2e":
            idx = self.task_index if index is None else index
            await self.send_json({"type": "turn_done", "index": idx, "yielded": True})
            log(f"[turn {idx}] yielded (barge-in)")

    # ------------------------------------------------------------ a turn
    async def answer(self, index: int, given_text: str, pcm: bytes) -> None:
        t0 = time.monotonic()
        rec: dict = {"index": index, "audio_s": round(len(pcm) / (RATE * 2), 2), "mode": MODE}
        ms = lambda: int((time.monotonic() - t0) * 1000)  # noqa: E731
        out = Speaker(self, index, t0)
        spoken: List[str] = []
        user_text = ""
        cancelled = False
        rt_used = None
        try:
            rt = await self.get_realtime() if MODE in ("realtime", "hybrid") else None
            done = False
            if rt is not None:
                rt_used = rt
                try:
                    user_text = await self.answer_realtime(rt, given_text, pcm, out, spoken, rec)
                    done = True
                except RealtimeError as exc:
                    if out.spoken_real:
                        raise
                    rec["rt_error"] = str(exc)[:200]
                    log(f"[turn {index}] realtime failed ({exc}); answering with the cascade")
                    rt_used = None
                    await rt.cancel(None)
            if not done:
                user_text = await self.answer_cascade(given_text, pcm, out, spoken, rec, t0)
                if rt is not None and rt.ok and user_text:
                    # keep the realtime model's memory in step with what was said
                    self.rt_note += f"（上一轉系統代你答咗：客人講「{user_text}」，你答「{''.join(spoken)}」）"
        except asyncio.CancelledError:
            rec["barged_in_at_ms"] = ms()
            cancelled = True
            if rt_used is not None:
                await rt_used.cancel(out.rt_played_ms())
            raise
        except Exception as exc:  # noqa: BLE001
            rec["error"] = str(exc)[:300]
            log(f"[turn {index}] ERROR {exc}")
            if rt_used is not None:
                await rt_used.cancel(None)
            if not out.spoken_real:
                try:
                    await out.clip(FALLBACK["error"])
                    spoken.append(FALLBACK["error"])
                except Exception:  # noqa: BLE001
                    pass
        finally:
            if not user_text:
                user_text = rec.get("user_in") or ""
                if not user_text and rt_used is not None:
                    user_text = rt_used.user_said()
            heard = "".join(spoken)
            if out.cancelled_heard is not None:
                heard = out.cancelled_heard
                if rt_used is not None and MODE == "hybrid" and heard:
                    self.rt_note += f"（你上一句俾客人打斷咗，佢只聽到：「{heard}」）"
                heard = (heard + "……（客人打斷咗）") if heard else ""
            if cancelled and not out.started and rt_used is None:
                # They pressed again before hearing anything: join it to the next turn.
                self.carry_pcm, self.carry_text = pcm[-RATE * 2 * 30:], given_text
                user_text = ""
            if user_text:
                self.history.append({"role": "user", "content": user_text})
                if heard:
                    self.history.append({"role": "assistant", "content": heard})
                self.history = self.history[-HISTORY_TURNS * 2:]
            rec.update(out.timings)
            rec["user"] = user_text
            rec["reply"] = heard
            rec["turn_total_ms"] = ms()
            write_log(rec)
            if self.debug:
                t = out.timings
                asyncio.ensure_future(self.send_json({
                    "type": "debug", "index": index, "user": user_text, "reply": heard,
                    "lang": rec.get("lang"),
                    "timings": f"{rec.get('mode')} · first audio {t.get('first_audio_ms')} ms · "
                               f"ASR {rec.get('asr_ms', '-')} ms · first word {t.get('llm_first_token_ms', '-')} ms",
                }))
            log(
                f"[turn {index}] {MODE} {rec.get('lang', '?')} asr={rec.get('asr_ms', '-')}ms "
                f"first_audio={out.timings.get('first_audio_ms')}ms "
                f"first_word={out.timings.get('llm_first_token_ms', '-')}ms "
                f"total={rec['turn_total_ms']}ms | {user_text[:30]} -> {heard[:40]}"
            )
            if not cancelled:  # a barge-in already sent turn_done(yielded)
                await out.finish()

    async def answer_cascade(self, given_text, pcm, out, spoken, rec, t0) -> str:
        """Our ASR (unless the portal sent text) -> GPT stream -> MiniMax."""
        user_text = ""
        if given_text:
            user_text = given_text
            rec["asr"] = "from_turn"
        elif len(pcm) >= RATE * 2 * 0.3:
            user_text = await asyncio.wait_for(transcribe(pcm), ASR_TIMEOUT * 2 + 1)
        rec["asr_ms"] = int((time.monotonic() - t0) * 1000)
        rec["user_in"] = user_text  # kept even if the answer is interrupted
        if not user_text:
            await out.clip(FALLBACK["repeat"])
            spoken.append(FALLBACK["repeat"])
            out.spoken_real = True
            rec["fallback"] = "empty_asr"
            return ""

        lang = detect_language(user_text)
        upset = sounds_upset(user_text)
        emotion = EMOTION
        rec.update(lang=lang, upset=upset)

        # A plain "thanks, bye": say goodbye at once, no need to think.
        bye = GOODBYE.get(lang, GOODBYE["yue"])
        if is_goodbye(user_text) and bye in CLIPS:
            await out.clip(bye)
            spoken.append(bye)
            out.spoken_real = True
            rec["goodbye"] = True
            return user_text

        # Instant acknowledgement while the answer is made.
        filler = ""
        if FILLERS_ON and not is_closing(user_text):
            kind = "upset" if upset else ("ask" if _is_question(user_text) else "ack")
            filler = FILLERS.get(lang, FILLERS["yue"])[kind]
            if filler in CLIPS:
                await out.clip(filler)
                spoken.append(filler)
            else:
                filler = ""

        messages = self.build_messages(user_text, lang, filler)
        await out.speak_stream(chat_stream(messages), lang, emotion, spoken, rec)
        if not out.spoken_real:
            raise RuntimeError("no audio produced")
        return user_text

    async def answer_realtime(self, rt, given_text, pcm, out, spoken, rec) -> str:
        """OpenAI Realtime hears the audio (or reads the portal's text)."""
        if not given_text and len(pcm) < RATE * 2 * 0.3:
            await out.clip(FALLBACK["repeat"])
            spoken.append(FALLBACK["repeat"])
            out.spoken_real = True
            return ""
        note, self.rt_note = self.rt_note, ""
        rec["user_in"] = given_text
        events = rt.respond(pcm, given_text, note)
        if rt.voice_out:
            said: List[str] = []

            async def audio_only():
                async for kind, val in events:
                    if kind == "audio":
                        yield val
                    elif kind == "said":
                        said.append(val)

            await out.speak_pcm_stream(audio_only(), said, rec)
            spoken.append("".join(said))
        else:
            async def text_only():
                async for kind, val in events:
                    if kind == "text":
                        yield val

            await out.speak_stream(text_only(), "auto", EMOTION, spoken, rec)
        if not out.spoken_real:
            raise RealtimeError("no audio produced")
        # The caller's words arrive from a side transcription; give it a moment.
        for _ in range(10):
            if given_text or rt.user_said():
                break
            await asyncio.sleep(0.05)
        text = given_text or rt.user_said() or "（客人講咗嘢）"
        rec["lang"] = detect_language(text)
        return text

    def build_messages(self, user_text: str, lang: str, filler: str) -> List[dict]:
        rule = LANG_RULE.get(lang, LANG_RULE["yue"])
        if filler:
            rule += f"（你啱啱已經講咗「{filler}」做開場，唔好再用「好」「明白」「收到」開頭，直接接落去講重點。）"
        return (
            [{"role": "system", "content": SYSTEM_PROMPT + "\n\n" + rule}]
            + self.history
            + [{"role": "user", "content": user_text}]
        )


def _is_question(text: str) -> bool:
    return any(w in text for w in ("?", "？", "嗎", "吗", "唔", "點", "幾", "邊", "咩", "乜", "how", "what", "can", "could", "is "))


class Speaker:
    """Sends one turn's audio: speaking -> paced PCM -> turn_done."""

    def __init__(self, call: Call, index: int, t0: float):
        self.call = call
        self.index = index
        self.t0 = t0
        self.started = False
        self.spoken_real = False
        self.audio_s = 0.0
        self.play_t0 = 0.0
        self.timings: dict = {}
        self.cancelled_heard: Optional[str] = None
        self.marks: List[tuple] = []  # (audio_start_s, text)
        self.rt_audio_start: Optional[float] = None  # where the voice model's audio began
        self.rt_received_s = 0.0
        self.send_lock = asyncio.Lock()
        # Caption for the speaking frame: a fixed line played first (if any),
        # then the reply's text as ChatGPT writes it.
        self.caption_lead = ""
        self.reply_text = ""
        self.reply_streaming = False
        self.reply_done = asyncio.Event()
        # Line to say if nothing is heard in time: GREETING on the call's first
        # reply, otherwise LATE_FILLER (off when "").
        if not call.greeting_turn_used:  # (a reply cut off before any sound doesn't count)
            self.hold_line, self.hold_after = GREETING, GREETING_WAIT_S
            self.hold_always = True  # said even if the answer is ready first
        else:
            self.hold_always = False
            self.hold_line = LATE_FILLER if LATE_FILLER_S > 0 else ""
            self.hold_after = LATE_FILLER_S

    async def _send_pcm(self, pcm: bytes) -> None:
        # One sender at a time, so two pieces of audio can never interleave.
        async with self.send_lock:
            await self._send_pcm_now(pcm)

    async def _send_pcm_now(self, pcm: bytes) -> None:
        if not pcm:
            return
        if not self.started:
            self.started = True
            self.play_t0 = time.monotonic()
            self.timings["first_audio_ms"] = int((self.play_t0 - self.t0) * 1000)
            self.call.greeting_turn_used = True
            await self.call.send_json({"type": "speaking", "index": self.index,
                                       "text": await self._caption()})
        for off in range(0, len(pcm), FRAME):
            ahead = self.audio_s - (time.monotonic() - self.play_t0)
            if ahead > LEAD_S:
                await asyncio.sleep(ahead - LEAD_S)
            piece = pcm[off:off + FRAME]
            await self.call.ws.send(piece)
            self.audio_s += len(piece) / (RATE * 2)

    async def _caption(self) -> str:
        """Words for the portal's caption: the fixed line (if one plays first)
        plus the whole reply, waiting up to CAPTION_WAIT_S for it to finish."""
        if self.reply_streaming and not self.reply_done.is_set():
            try:
                await asyncio.wait_for(self.reply_done.wait(), CAPTION_WAIT_S)
            except asyncio.TimeoutError:
                pass
        reply = self.reply_text.strip() if self.reply_streaming else ""
        lines = (self.caption_lead + reply).splitlines()
        return "".join(line.strip() for line in lines)  # one line on screen

    async def clip(self, text: str) -> None:
        if not self.started and not self.caption_lead:
            self.caption_lead = text
        pcm = CLIPS.get(text)
        if pcm is None:
            pcm = await asyncio.wait_for(tts_bytes(text), TTS_TIMEOUT)
        self.marks.append((self.audio_s, text))
        await self._send_pcm(pcm)

    async def speak_stream(self, deltas, lang: str, emotion: str, spoken: List[str], rec: dict) -> None:
        """LLM text -> chunks -> TTS (a few in parallel) -> ordered audio out."""
        pieces: asyncio.Queue = asyncio.Queue()
        sem = asyncio.Semaphore(TTS_PARALLEL)
        tasks: List[asyncio.Task] = []

        async def voice(text: str, q: asyncio.Queue) -> None:
            try:
                async with sem:
                    # Judge the language from the whole reply written so far: one
                    # short sentence (e.g. 「可以的。」) on its own can look Cantonese.
                    use = detect_language(self.reply_text or text) if lang == "auto" else lang
                    async for block in tts_stream_retry(text, use, emotion):
                        await q.put(block)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                log(f"[tts] failed on {text[:20]!r}: {type(exc).__name__} {str(exc)[:100]}")
            finally:
                await q.put(None)

        self.reply_streaming = True

        async def produce() -> None:
            chunker = Chunker()
            first = True
            try:
                async for delta in deltas:
                    self.reply_text += delta
                    if first:
                        self.timings["llm_first_token_ms"] = int((time.monotonic() - self.t0) * 1000)
                        first = False
                    for piece in chunker.feed(delta):
                        await enqueue(piece)
                for piece in chunker.flush():
                    await enqueue(piece)
            finally:
                self.timings["llm_total_ms"] = int((time.monotonic() - self.t0) * 1000)
                self.reply_done.set()
                await pieces.put(None)

        async def enqueue(raw: str) -> None:
            text = normalize(raw)
            if not text:
                return
            q: asyncio.Queue = asyncio.Queue()
            tasks.append(asyncio.create_task(voice(text, q)))
            await pieces.put((text, q))

        producer = asyncio.create_task(produce())
        late = {"done": False}

        async def next_item(queue: asyncio.Queue):
            """queue.get(), but if nothing has been heard for hold_after s, play
            hold_line first (GREETING on the first reply, else LATE_FILLER; once).
            GREETING is said even if something arrives sooner: it then starts
            at that moment and the answer follows it."""
            line = self.hold_line
            while line and not self.started and not late["done"]:
                wait = self.hold_after - (time.monotonic() - self.t0)
                if wait > 0:
                    try:
                        item = await asyncio.wait_for(queue.get(), wait)
                    except asyncio.TimeoutError:
                        pass
                    else:
                        if not self.hold_always:
                            return item
                        late["done"] = True
                        if line in CLIPS:
                            rec["late_filler"] = line
                            await self.clip(line)
                            spoken.append(line)
                        return item
                late["done"] = True
                if line in CLIPS:
                    rec["late_filler"] = line
                    await self.clip(line)
                    spoken.append(line)
            return await queue.get()

        try:
            while True:
                item = await next_item(pieces)
                if item is None:
                    break
                text, q = item
                if any(w in text.lower() for w in ("拜拜", "再見", "唔使客氣", "bye", "再见")):
                    late["done"] = True  # never "let me check" before a goodbye
                got = False
                while True:
                    block = await next_item(q)
                    if block is None:
                        break
                    if not got:  # mark where it really starts (after any holding line)
                        self.marks.append((self.audio_s, text))
                        self.timings.setdefault("reply_audio_ms", int((time.monotonic() - self.t0) * 1000))
                    got = True
                    await self._send_pcm(block)
                if got:
                    self.spoken_real = True
                    spoken.append(text)
            await producer  # re-raises an LLM failure
        except asyncio.CancelledError:
            self.cancelled_heard = self._heard_text()
            raise
        finally:
            producer.cancel()
            for t in tasks:
                t.cancel()

    async def speak_pcm_stream(self, blocks, said: List[str], rec: dict) -> None:
        """Audio straight from the voice model (MODE=realtime)."""
        it = blocks.__aiter__()
        deadline = self.call.deadline_ms / 1000.0 - DEADLINE_MARGIN_S
        try:
            while True:
                try:
                    if not self.started:
                        wait = max(0.1, deadline - (time.monotonic() - self.t0))
                        block = await asyncio.wait_for(it.__anext__(), wait)
                    else:
                        block = await it.__anext__()
                except StopAsyncIteration:
                    break
                except asyncio.TimeoutError:
                    rec["fallback"] = "deadline"
                    raise RealtimeError("voice model too slow")
                if not block:
                    continue
                if self.rt_audio_start is None:
                    self.rt_audio_start = self.audio_s
                    self.timings["llm_first_token_ms"] = int((time.monotonic() - self.t0) * 1000)
                self.rt_received_s += len(block) / (RATE * 2)
                await self._send_pcm(block)
                self.spoken_real = True
        except asyncio.CancelledError:
            text = "".join(said)
            played = (self.rt_played_ms() or 0) / 1000.0
            share = min(1.0, played / self.rt_received_s) if self.rt_received_s else 0.0
            self.cancelled_heard = text[: int(len(text) * share)]
            raise

    def rt_played_ms(self) -> Optional[int]:
        """How much of the voice model's audio the caller has heard."""
        if self.rt_audio_start is None or not self.started:
            return None
        played_total = min(self.audio_s, time.monotonic() - self.play_t0)
        return int(max(0.0, played_total - self.rt_audio_start) * 1000)

    def _heard_text(self) -> str:
        """Text of the pieces whose audio had started playing before the stop."""
        if not self.started:
            return ""
        played = time.monotonic() - self.play_t0
        return "".join(text for start, text in self.marks if start <= played)

    async def finish(self) -> None:
        if not self.started:  # make sure the protocol still sees a full turn
            await self.call.send_json({"type": "speaking", "index": self.index})
        await self.call.send_json({"type": "turn_done", "index": self.index})


def write_log(rec: dict) -> None:
    try:
        os.makedirs(os.path.dirname(TURN_LOG), exist_ok=True)
        rec["time"] = time.strftime("%Y-%m-%d %H:%M:%S")
        with open(TURN_LOG, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception as exc:  # noqa: BLE001
        log(f"[log] {exc}")


# ---------------------------------------------------------------- server
async def handler(ws) -> None:
    call = Call(ws)
    try:
        await call.run()
    except websockets.exceptions.ConnectionClosed:
        pass
    except Exception as exc:  # noqa: BLE001
        log(f"[call] crashed: {exc}")
        await call.send_json({"type": "error", "code": "MODEL_UNAVAILABLE"})


def serve_page(connection, request):
    """Plain browser visits get the test page; WebSocket upgrades pass through."""
    if request.headers.get("Upgrade", "").lower() == "websocket":
        return None
    path = os.path.join(HERE, "static", "index.html")
    with open(path, "rb") as fh:
        body = fh.read()
    headers = Headers([("Content-Type", "text/html; charset=utf-8"), ("Content-Length", str(len(body)))])
    return Response(200, "OK", headers, body)


async def keep_warm() -> None:
    """fal can stall on a request after a quiet spell; a tiny request every
    KEEP_WARM_S keeps the endpoint busy. Errors are ignored."""
    while True:
        await asyncio.sleep(KEEP_WARM_S)
        try:
            async for _ in tts_stream("好。", "yue", "neutral"):
                pass
        except Exception:  # noqa: BLE001
            pass


def new_realtime_session():
    rules = (
        "\n\n你嘅聲音會直接播畀客人聽：用地道香港廣東話口音，語速自然，唔好講普通話，"
        "除非客人轉咗講普通話或者英文。"
        if MODE == "realtime" else
        "\n\n你只係輸出文字，之後會由另一個系統讀出嚟。"
    )
    return RealtimeSession(SYSTEM_PROMPT + rules, voice_out=(MODE == "realtime"), log=log,
                           model=os.environ.get("REALTIME_MODEL", "gpt-realtime-2"),
                           transcribe_model=ASR_MODEL)


# One ChatGPT session kept open and warmed up before a call arrives (first turn is faster).
SPARE = None


async def main() -> None:
    global SPARE
    if not os.environ.get("MINI_API_KEY"):
        raise SystemExit("MINI_API_KEY is missing from .env")
    if not MOCK and not os.environ.get("OPENAI_API_KEY"):
        raise SystemExit("OPENAI_API_KEY is missing from .env (or run with --mock)")
    missing = await load_clips()
    if missing and not MOCK:
        asyncio.create_task(retry_missing_clips(missing))
    if KEEP_WARM_S > 0 and not MOCK:
        asyncio.create_task(keep_warm())
    if MODE in ("realtime", "hybrid") and not MOCK and SpareSession is not None:
        SPARE = SpareSession(new_realtime_session, log=log)
        SPARE.start()
    async with serve(
        handler, "0.0.0.0", PORT, process_request=serve_page,
        max_size=None, ping_interval=20, ping_timeout=60,
    ):
        rt_model = os.environ.get("REALTIME_MODEL", "gpt-realtime-2")
        if MOCK:
            models = f"MOCK replies -> voice {TTS_MODEL}"
        elif MODE == "hybrid":
            models = (f"MAIN: {rt_model} hears the caller and writes the reply -> voice {TTS_MODEL} | "
                      f"BACKUP if that fails: {ASR_MODEL} -> {CHAT_MODEL} -> voice")
        elif MODE == "realtime":
            models = f"MAIN: {rt_model} hears and speaks | BACKUP: {ASR_MODEL} -> {CHAT_MODEL} -> {TTS_MODEL}"
        else:
            models = f"{ASR_MODEL} -> {CHAT_MODEL} -> voice {TTS_MODEL}"
        log(f"ready: open http://127.0.0.1:{PORT}  mode={MODE}")
        log(f"models: {models}")
        await asyncio.get_running_loop().create_future()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
