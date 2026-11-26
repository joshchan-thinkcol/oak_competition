#!/usr/bin/env python3
"""Cantonese TTS over the benchmark WebSocket, using MiniMax Speech 2.8 HD.

Before MiniMax speaks, ChatGPT rewrites the passage into a "reading script"
(amounts, dates, policy numbers, polyphones, place names and surnames written
the way MiniMax pronounces them correctly; instructions: TTS_CLEAN_PROMPT in
prompts.py). Each original and rewritten passage is logged to
runs/tts_clean.jsonl. If ChatGPT fails, the rule-based clean-up is used instead.

The audio comes straight from our MiniMax account (speech-2.8-hd). Keys are
read from MINI_API_KEY and OPENAI_API_KEY, or from a .env file in this
directory. They are never printed.

    .venv/bin/python minimax_tts_server.py
    cloudflared tunnel --url http://127.0.0.1:8091

The exchange matches cantobench-starter: hello (pillar tts, text), ready,
speaking, raw PCM frames, turn_done. speaking goes out immediately. MiniMax
streams 16 kHz PCM, forwarded as it arrives, so the first sample is not held
for the rest of the clip.
"""
from __future__ import annotations

import asyncio
import json
import os
import time

import venv_guard

venv_guard.ensure("websockets", "httpx", "openai", venv=".venv")
import httpx
import websockets

HERE = os.path.dirname(os.path.abspath(__file__))
PORT = int(os.environ.get("PORT", "8091"))
SAMPLE_RATE = 16000
FRAME_BYTES = 3200  # 100ms of 16 kHz mono s16le
MODEL = os.environ.get("TTS_MODEL_HD", "speech-2.8-hd")
MINIMAX_URL = os.environ.get("MINIMAX_URL", "https://api.minimax.io/v1/t2a_v2")
CLEAN_ON = os.environ.get("TTS_CLEAN", "1") == "1"  # 0 = skip the ChatGPT rewrite
CLEAN_MODEL = os.environ.get("TTS_CLEAN_MODEL", "gpt-4.1")
CLEAN_TIMEOUT = float(os.environ.get("TTS_CLEAN_TIMEOUT", "30"))
CLEAN_LOG = os.path.join(HERE, "runs", "tts_clean.jsonl")
VOICE_ID = os.environ.get("MINIMAX_VOICE", "Cantonese_KindWoman")
LANGUAGE_BOOST = os.environ.get("MINIMAX_LANGUAGE", "Chinese,Yue")
SPEED = float(os.environ.get("MINIMAX_SPEED", "1"))
EMOTION = os.environ.get("MINIMAX_EMOTION", "neutral")
PITCH = int(os.environ.get("MINIMAX_PITCH", "1"))  # whole numbers only, -12..12


def load_dotenv(path: str) -> None:
    """Set missing environment variables from a KEY=VALUE file."""
    if not os.path.isfile(path):
        return
    with open(path, encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            os.environ.setdefault(key.strip(), value.strip().strip("\"'"))


def _request(text: str) -> dict:
    return {
        "model": MODEL,
        "text": text,
        "stream": True,
        "stream_options": {"exclude_aggregated_audio": True},  # don't resend the whole clip at the end
        "voice_setting": {
            "voice_id": VOICE_ID,
            "speed": SPEED,
            "emotion": EMOTION,
            "pitch": PITCH,
        },
        "language_boost": LANGUAGE_BOOST,
        "audio_setting": {"sample_rate": SAMPLE_RATE, "format": "pcm", "channel": 1},
    }


async def stream_pcm(text: str):
    """Yield 16 kHz mono s16le as MiniMax streams it."""
    text = text.strip()
    if not text:
        return
    key = os.environ.get("MINI_API_KEY", "").strip()
    if not key:
        raise RuntimeError("MINI_API_KEY is not set")
    got_audio = False
    async with httpx.AsyncClient(timeout=30) as client:
        async with client.stream(
            "POST", MINIMAX_URL, json=_request(text),
            headers={"Authorization": f"Bearer {key}"},
        ) as response:
            response.raise_for_status()
            async for line in response.aiter_lines():
                # Each event is "data: {json}"; audio is hex-encoded PCM. An
                # error comes back as JSON with base_resp.status_code != 0.
                line = line.strip()
                if not line:
                    continue
                try:
                    event = json.loads(line[5:] if line.startswith("data:") else line)
                except ValueError:
                    continue
                err = event.get("base_resp") or {}
                if err.get("status_code"):
                    raise RuntimeError(f"MiniMax error {err.get('status_code')}: {err.get('status_msg')}")
                data = event.get("data") or {}
                if data.get("status") == 1 and data.get("audio"):
                    pcm = bytes.fromhex(data["audio"])
                    pcm = pcm[: len(pcm) // 2 * 2]
                    if pcm:
                        got_audio = True
                        yield pcm
    if not got_audio:
        raise RuntimeError("MiniMax returned no audio")


_openai = None


async def clean_text(text: str) -> str:
    """ChatGPT rewrites the passage so MiniMax reads it correctly. Falls back to
    the rule-based clean-up (tts_text.normalize) if anything goes wrong."""
    from tts_text import normalize
    from prompts import TTS_CLEAN_PROMPT

    global _openai
    t0 = time.monotonic()
    cleaned, used, error = "", CLEAN_MODEL, ""
    if CLEAN_ON and text.strip():
        try:
            if _openai is None:
                from openai import AsyncOpenAI
                _openai = AsyncOpenAI(max_retries=1)
            resp = await asyncio.wait_for(_openai.chat.completions.create(
                model=CLEAN_MODEL, temperature=0,
                messages=[{"role": "system", "content": TTS_CLEAN_PROMPT},
                          {"role": "user", "content": text}],
            ), CLEAN_TIMEOUT)
            cleaned = (resp.choices[0].message.content or "").strip()
        except Exception as exc:  # noqa: BLE001
            error = f"{type(exc).__name__}: {str(exc)[:160]}"
    if not cleaned:
        cleaned, used = normalize(text), "rules (fallback)"
    ms = int((time.monotonic() - t0) * 1000)
    print(f"[clean] {used} in {ms} ms{(' - ' + error) if error else ''}", flush=True)
    try:
        os.makedirs(os.path.dirname(CLEAN_LOG), exist_ok=True)
        with open(CLEAN_LOG, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"time": time.strftime("%Y-%m-%d %H:%M:%S"), "model": used, "ms": ms,
                                 "error": error, "original": text, "cleaned": cleaned},
                                ensure_ascii=False) + "\n")
    except OSError:
        pass
    return cleaned


def synthesize(text: str) -> bytes:
    """Whole clip, for the local test. The server uses stream_pcm instead."""

    async def collect() -> bytes:
        cleaned = await clean_text(text)
        parts = [block async for block in stream_pcm(cleaned)]
        return b"".join(parts)

    pcm = asyncio.run(collect())
    if pcm:
        print(
            f"[tts] {len(text.strip())} chars -> {len(pcm) / (SAMPLE_RATE * 2):.2f}s "
            f"voice={VOICE_ID} emotion={EMOTION} pitch={PITCH} speed={SPEED}",
            flush=True,
        )
    return pcm


async def send_safe(ws, payload: dict) -> None:
    try:
        await ws.send(json.dumps(payload, ensure_ascii=False))
    except websockets.exceptions.ConnectionClosed:
        pass


async def handle(ws) -> None:
    """One utterance per connection. Text arrives on hello."""
    async for raw in ws:
        if isinstance(raw, (bytes, bytearray)):
            continue
        try:
            msg = json.loads(raw)
        except ValueError:
            continue
        if msg.get("type") != "hello":
            continue
        pillar = msg.get("pillar") or "tts"
        accept = (msg.get("clip") or {}).get("encoding", "pcm_s16le_16k")
        await send_safe(ws, {"type": "ready", "accept": accept})
        if pillar != "tts":
            await send_safe(ws, {"type": "error", "code": "UNSUPPORTED_FORMAT"})
            return
        text = msg.get("text") or ""
        deadline_ms = msg.get("deadline_ms")
        t0 = time.monotonic()
        # This frame is the timed byte. It has to leave before synthesis.
        await send_safe(ws, {"type": "speaking", "index": 0})
        print(
            f"[tts] speaking at {time.monotonic() - t0:.3f}s, "
            f"{len(text)} chars, deadline {deadline_ms}",
            flush=True,
        )
        sent = 0
        try:
            spoken = await clean_text(text)
            async for block in stream_pcm(spoken):
                if sent == 0:
                    print(f"[tts] first audio at {time.monotonic() - t0:.2f}s", flush=True)
                sent += len(block)
                await ws.send(block)
        except websockets.exceptions.ConnectionClosed:
            return
        except Exception as exc:  # noqa: BLE001
            print(f"[tts] ERROR: {exc}", flush=True)
            await send_safe(ws, {"type": "error", "code": "MODEL_UNAVAILABLE"})
            return
        await send_safe(ws, {"type": "turn_done", "index": 0})
        print(
            f"[tts] turn_done in {time.monotonic() - t0:.2f}s, "
            f"audio {sent / (SAMPLE_RATE * 2):.2f}s",
            flush=True,
        )
        return


async def main() -> None:
    async with websockets.serve(
        handle, "0.0.0.0", PORT, max_size=None, ping_interval=None, ping_timeout=None
    ):
        print(
            f"listening on ws://0.0.0.0:{PORT}  "
            f"(model={MODEL}, voice={VOICE_ID}, language={LANGUAGE_BOOST})",
            flush=True,
        )
        await asyncio.get_running_loop().create_future()


if __name__ == "__main__":
    load_dotenv(os.path.join(HERE, ".env"))
    if not os.environ.get("MINI_API_KEY"):
        raise SystemExit("MINI_API_KEY is not set. Put it in .env or the environment.")
    asyncio.run(main())
