"""OpenAI Realtime session for one phone call ("My model hears the voice").

The model listens to the caller's audio directly (no separate ASR step) and
answers either with its own voice (MODE=realtime) or with text that MiniMax
then voices (MODE=hybrid). The session keeps the conversation itself.

Push-to-talk means we never need its voice detection: each turn we append
the whole utterance, commit, and ask for a response.
"""
from __future__ import annotations

import asyncio
import audioop  # stdlib up to Python 3.12; the venv is 3.9
import base64
import json
import os
import ssl
import time
from typing import AsyncIterator, Optional, Tuple

import certifi
from websockets.asyncio.client import connect

# python.org builds on macOS ship without a CA bundle; use certifi's.
SSL_CTX = ssl.create_default_context(cafile=certifi.where())

RT_MODEL = os.environ.get("REALTIME_MODEL", "gpt-realtime-2")
RT_VOICE = os.environ.get("REALTIME_VOICE", "marin")
RT_URL = os.environ.get("REALTIME_URL", "wss://api.openai.com/v1/realtime")
RT_RATE = 24000  # Realtime only takes and gives 24 kHz PCM
IN_RATE = 16000


class RealtimeError(RuntimeError):
    pass


def resample(pcm: bytes, src: int, dst: int, state=None) -> Tuple[bytes, object]:
    if not pcm:
        return b"", state
    return audioop.ratecv(pcm, 2, 1, src, dst, state)


class RealtimeSession:
    def __init__(self, instructions: str, voice_out: bool, log=print,
                 model: str = "", voice: str = "", transcribe_model: str = "gpt-4o-mini-transcribe",
                 speed: float = 1.0):
        self.instructions = instructions
        self.model = model or RT_MODEL
        self.voice = voice or RT_VOICE
        self.speed = speed  # 0.25-1.5, voice model only
        self.transcribe_model = transcribe_model
        self.voice_out = voice_out  # True: model speaks; False: text for MiniMax
        self.log = log
        self.ws = None
        self.reader: Optional[asyncio.Task] = None
        self.events: Optional[asyncio.Queue] = None  # current response's events
        self.ok = False
        self.item_id: Optional[str] = None
        self.response_active = False
        self.user_transcripts: dict = {}  # item_id -> text, arrives a bit later
        self.last_user_item: Optional[str] = None
        # Only events of the response we're waiting for are passed on; leftovers
        # of a cancelled one (same socket) are dropped.
        self.current_rid: Optional[str] = None
        self.waiting_for_new = False
        # A reply we asked for whose response.created hasn't arrived yet. If it
        # is cancelled in that gap (caller cut in while we were still "loading"),
        # its late response.created must not be taken for the next turn's reply.
        self.create_pending = False
        self.skip_created = 0
        self.warm_done: Optional[asyncio.Event] = None

    async def open(self) -> None:
        key = os.environ.get("OPENAI_API_KEY", "")
        self.ws = await asyncio.wait_for(
            connect(f"{RT_URL}?model={self.model}", max_size=None,
                    ssl=SSL_CTX if RT_URL.startswith("wss") else None,
                    additional_headers={"Authorization": f"Bearer {key}"}),
            timeout=6,
        )
        audio_out = {"format": {"type": "audio/pcm", "rate": RT_RATE}, "voice": self.voice}
        if self.voice_out and self.speed != 1.0:
            audio_out["speed"] = self.speed
        session = {
            "type": "realtime",
            "model": self.model,
            "instructions": self.instructions,
            "output_modalities": ["audio"] if self.voice_out else ["text"],
            "audio": {
                "input": {
                    "format": {"type": "audio/pcm", "rate": RT_RATE},
                    "turn_detection": None,  # push to talk: we say when a turn ends
                    "transcription": {"model": self.transcribe_model},  # caller's words, for logs
                },
                "output": audio_out,
            },
        }
        await self.ws.send(json.dumps({"type": "session.update", "session": session}))
        ready = asyncio.get_running_loop().create_future()
        self.reader = asyncio.create_task(self._read(ready))
        await asyncio.wait_for(ready, timeout=6)
        await self._warm_up()
        self.ok = True
        self.log(f"[rt] session ready ({self.model}, {'voice ' + self.voice if self.voice_out else 'text->MiniMax'})")

    async def _warm_up(self) -> None:
        """The first answer of a session is ~1 s slower. Spend that at connect
        time on a throwaway answer that stays out of the conversation."""
        if os.environ.get("REALTIME_WARMUP", "1") != "1":
            return
        self.warm_done = asyncio.Event()
        t0 = time.monotonic()
        await self.ws.send(json.dumps({"type": "response.create", "response": {
            "conversation": "none", "output_modalities": ["text"],
            "instructions": "只回覆一個字：好", "metadata": {"purpose": "warmup"}}}))
        try:
            await asyncio.wait_for(self.warm_done.wait(), timeout=3)
            self.log(f"[rt] warmed up in {time.monotonic() - t0:.2f}s")
        except asyncio.TimeoutError:
            self.log("[rt] warm-up slow; carrying on")
        self.warm_done = None

    async def close(self) -> None:
        self.ok = False
        if self.reader:
            self.reader.cancel()
        if self.ws:
            try:
                await self.ws.close()
            except Exception:  # noqa: BLE001
                pass

    async def _read(self, ready: asyncio.Future) -> None:
        rs_state = None
        try:
            async for raw in self.ws:
                ev = json.loads(raw)
                kind = ev.get("type", "")
                if kind == "session.updated" and not ready.done():
                    ready.set_result(True)
                elif kind == "error":
                    msg = (ev.get("error") or {}).get("message", "")
                    code = (ev.get("error") or {}).get("code", "")
                    if "cancel" in code or "cancel" in msg.lower():
                        continue  # cancelling a response that already ended: harmless
                    self.log(f"[rt] error: {code} {msg[:160]}")
                    if not ready.done():
                        ready.set_exception(RealtimeError(msg))
                    self._put(("error", msg))
                elif kind == "response.created":
                    self.response_active = True
                    rs_state = None
                    meta = (ev.get("response") or {}).get("metadata") or {}
                    if meta.get("purpose") == "warmup":
                        continue
                    if self.skip_created > 0:  # the reply that was cancelled before it started
                        self.skip_created -= 1
                        continue
                    self.create_pending = False
                    if self.waiting_for_new:
                        self.current_rid = (ev.get("response") or {}).get("id")
                        self.waiting_for_new = False
                elif not self._mine(ev):
                    if kind == "response.done":
                        self.response_active = False
                        if self.warm_done is not None:
                            self.warm_done.set()
                    continue
                elif kind == "response.output_item.added":
                    self.item_id = (ev.get("item") or {}).get("id")
                elif kind in ("response.output_audio.delta", "response.audio.delta"):
                    pcm24 = base64.b64decode(ev.get("delta", ""))
                    pcm16, rs_state = resample(pcm24, RT_RATE, IN_RATE, rs_state)
                    self._put(("audio", pcm16))
                elif kind in ("response.output_text.delta", "response.text.delta"):
                    self._put(("text", ev.get("delta", "")))
                elif kind in ("response.output_audio_transcript.delta", "response.audio_transcript.delta"):
                    self._put(("said", ev.get("delta", "")))
                elif kind == "conversation.item.input_audio_transcription.completed":
                    self.user_transcripts[ev.get("item_id")] = (ev.get("transcript") or "").strip()
                elif kind == "conversation.item.created" or kind == "conversation.item.added":
                    item = ev.get("item") or {}
                    if item.get("role") == "user":
                        self.last_user_item = item.get("id")
                elif kind == "response.done":
                    self.response_active = False
                    resp = ev.get("response") or {}
                    status = resp.get("status")
                    if status == "failed":
                        detail = json.dumps(resp.get("status_details") or {})[:200]
                        self._put(("error", f"response failed {detail}"))
                    else:
                        self._put(("done", status))
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            self.log(f"[rt] connection lost: {exc}")
        finally:
            self.ok = False
            if not ready.done():
                ready.set_exception(RealtimeError("connection closed"))
            self._put(("error", "connection closed"))

    def _mine(self, ev: dict) -> bool:
        rid = ev.get("response_id") or (ev.get("response") or {}).get("id")
        if rid is None:
            return True  # not tied to a response
        return rid == self.current_rid

    def _put(self, ev) -> None:
        if self.events is not None:
            self.events.put_nowait(ev)

    async def respond(self, pcm16: bytes, text: str = "", note: str = "") -> AsyncIterator[tuple]:
        """Send one caller turn; yield ('audio', pcm16k) / ('text', s) / ('said', s)."""
        if not self.ok:
            raise RealtimeError("session not open")
        self.events = asyncio.Queue()
        self.item_id = None
        self.current_rid = None
        self.waiting_for_new = True
        # Drop any half-sent audio from a turn that was cut off mid-upload.
        await self.ws.send(json.dumps({"type": "input_audio_buffer.clear"}))
        if note:  # e.g. what was heard before a barge-in
            await self.ws.send(json.dumps({"type": "conversation.item.create", "item": {
                "type": "message", "role": "system",
                "content": [{"type": "input_text", "text": note}]}}))
        if text:  # "My model reads text": the portal already has a transcript
            await self.ws.send(json.dumps({"type": "conversation.item.create", "item": {
                "type": "message", "role": "user",
                "content": [{"type": "input_text", "text": text}]}}))
        else:
            pcm24, _ = resample(pcm16, IN_RATE, RT_RATE)
            step = RT_RATE * 2  # 1 s per message
            for off in range(0, len(pcm24), step):
                await self.ws.send(json.dumps({
                    "type": "input_audio_buffer.append",
                    "audio": base64.b64encode(pcm24[off:off + step]).decode()}))
            await self.ws.send(json.dumps({"type": "input_audio_buffer.commit"}))
        self.create_pending = True
        await self.ws.send(json.dumps({"type": "response.create"}))
        while True:
            ev = await self.events.get()
            if ev[0] == "done":
                return
            if ev[0] == "error":
                raise RealtimeError(ev[1])
            yield ev

    async def cancel(self, played_ms: Optional[int]) -> None:
        """Barge-in: stop generating and cut the model's memory of its reply
        to what the caller actually heard."""
        if not self.ws:
            return
        if self.create_pending:  # asked for, not started yet: ignore it when it starts
            self.create_pending = False
            self.skip_created += 1
        self.waiting_for_new = False
        try:
            await self.ws.send(json.dumps({"type": "response.cancel"}))
            if self.voice_out and self.item_id and played_ms is not None:
                await self.ws.send(json.dumps({
                    "type": "conversation.item.truncate", "item_id": self.item_id,
                    "content_index": 0, "audio_end_ms": max(0, int(played_ms))}))
        except Exception:  # noqa: BLE001
            pass

    def user_said(self) -> str:
        return self.user_transcripts.get(self.last_user_item or "", "")


class SpareSession:
    """Keeps one session opened and warmed up before a call arrives, so the
    first turn of a call doesn't pay the ~1 s connect + warm-up.

    take() hands it over (or returns None, and the caller opens one as usual);
    a new spare is then made in the background. A spare older than max_age_s is
    replaced, so it never goes stale.
    """

    def __init__(self, make, log=print, max_age_s: float = 300.0):
        self.make = make            # () -> unopened RealtimeSession
        self.log = log
        self.max_age_s = max_age_s
        self.spare: Optional[RealtimeSession] = None
        self.born = 0.0
        self.wake: Optional[asyncio.Event] = None  # made in start(), inside the running loop
        self.task: Optional[asyncio.Task] = None

    def start(self) -> None:
        if self.task is None:
            self.wake = asyncio.Event()
            self.task = asyncio.create_task(self._keep_one())

    def _fresh(self) -> bool:
        return (self.spare is not None and self.spare.ok
                and time.monotonic() - self.born < self.max_age_s)

    def take(self) -> Optional[RealtimeSession]:
        if not self._fresh():
            return None
        rt, self.spare = self.spare, None
        if self.wake is not None:
            self.wake.set()
        self.log("[rt] using the pre-warmed spare session")
        return rt

    async def _keep_one(self) -> None:
        while True:
            try:
                if not self._fresh():
                    old, self.spare = self.spare, None
                    if old is not None:
                        await old.close()
                    rt = self.make()
                    try:
                        await rt.open()
                        self.spare, self.born = rt, time.monotonic()
                    except Exception as exc:  # noqa: BLE001
                        self.log(f"[rt] spare session failed ({str(exc)[:80]}); retrying in 10 s")
                        await rt.close()
                        await asyncio.sleep(10)
                        continue
                self.wake.clear()
                try:
                    await asyncio.wait_for(self.wake.wait(), timeout=15)
                except asyncio.TimeoutError:
                    pass
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001  (never let the spare loop die)
                self.log(f"[rt] spare loop error: {exc}")
                await asyncio.sleep(10)
