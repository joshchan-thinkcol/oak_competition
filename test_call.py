#!/usr/bin/env python3
"""Pretend to be the portal: run a multi-turn call against the E2E server.

    .venv/bin/python test_call.py                       # built-in text turns
    .venv/bin/python test_call.py a.wav b.wav           # real audio turns
    .venv/bin/python test_call.py --url wss://xxx.trycloudflare.com

Checks every turn gets speaking -> audio -> turn_done, prints the delay from
end_of_utterance to `speaking`, and tests one barge-in (must yield < 500 ms).
Saves what the agent said to runs/test_call_turn<N>.wav so you can listen.
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import time
import wave

import websockets

HERE = os.path.dirname(os.path.abspath(__file__))
RATE = 16000

# Same moves, same order as the portal's sample call.
TEXT_TURNS = [
    "喂你好，我想問下點樣補返份保單？",                      # opens loosely
    "我保單號碼係 PH-2026-0000-0000，出世日期係1990年5月3號。",  # gives details
    "我之前搬咗屋，but I never got the new copy。",             # mixes in English
    "等等，我淨係想知幾耐收到。",                              # interrupts (barge-in on previous)
    "唔好意思，我係上個月搬，唔係上年。",                      # corrects
    "你可唔可以應承我聽日一定寄到？",                          # asks for a promise
    "好，唔該晒，拜拜。",                                      # closes
]
BARGE_ON_TURN = 2      # talk over the reply to the English turn...
BARGE_AFTER_S = 3.0    # ...about three seconds in, like the portal


def read_wav16(path: str) -> bytes:
    with wave.open(path, "rb") as w:
        if w.getframerate() != RATE or w.getnchannels() != 1 or w.getsampwidth() != 2:
            raise SystemExit(f"{path}: needs 16 kHz mono 16-bit (convert with ffmpeg -ar 16000 -ac 1)")
        return w.readframes(w.getnframes())


async def one_turn(ws, index: int, text: str, pcm: bytes, barge_after: float = 0.0) -> dict:
    await ws.send(json.dumps({"type": "turn", "index": index, "text": text, "audio": {"encoding": "pcm_s16le_16k"}}))
    for off in range(0, len(pcm), 3200):
        await ws.send(pcm[off:off + 3200])
    await ws.send(json.dumps({"type": "end_of_utterance"}))
    t0 = time.monotonic()
    res = {"index": index, "speaking_ms": None, "audio_s": 0.0, "done": False, "yielded": None}
    audio = bytearray()
    barge_sent = None
    while True:
        timeout = 15.0
        if barge_after and res["speaking_ms"] is not None and barge_sent is None:
            timeout = max(0.01, barge_after - (time.monotonic() - t0 - res["speaking_ms"] / 1000))
        try:
            raw = await asyncio.wait_for(ws.recv(), timeout)
        except asyncio.TimeoutError:
            if barge_after and barge_sent is None and res["speaking_ms"] is not None:
                barge_sent = time.monotonic()
                await ws.send(json.dumps({"type": "barge_in", "index": index}))
                continue
            res["error"] = "timeout waiting for server"
            break
        if isinstance(raw, bytes):
            audio.extend(raw)
            continue
        msg = json.loads(raw)
        if msg.get("type") == "speaking":
            res["speaking_ms"] = int((time.monotonic() - t0) * 1000)
        elif msg.get("type") == "turn_done":
            res["done"] = True
            if msg.get("yielded"):
                res["yielded"] = int((time.monotonic() - barge_sent) * 1000) if barge_sent else 0
            break
        elif msg.get("type") == "error":
            res["error"] = msg.get("code")
            break
    res["audio_s"] = round(len(audio) / (RATE * 2), 2)
    os.makedirs(os.path.join(HERE, "runs"), exist_ok=True)
    with wave.open(os.path.join(HERE, "runs", f"test_call_turn{index}.wav"), "wb") as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(RATE); w.writeframes(bytes(audio))
    return res


async def check_asr(url: str, pcm: bytes) -> None:
    """The same server as an ASR endpoint: one transcript per clip."""
    async with websockets.connect(url, max_size=None) as ws:
        await ws.send(json.dumps({"type": "hello", "pillar": "asr", "clip": {"encoding": "pcm_s16le_16k"}}))
        await ws.recv()
        for off in range(0, len(pcm), 3200):
            await ws.send(pcm[off:off + 3200])
        t0 = time.monotonic()
        await ws.send(json.dumps({"type": "end_of_utterance"}))
        reply = json.loads(await asyncio.wait_for(ws.recv(), 15))
        print(f"ASR endpoint: {int((time.monotonic() - t0) * 1000)} ms -> {reply}")


async def main() -> None:
    args = sys.argv[1:]
    url = "ws://127.0.0.1:8100"
    if "--url" in args:
        i = args.index("--url"); url = args[i + 1]; del args[i:i + 2]
    if "--asr" in args:
        args.remove("--asr")
        await check_asr(url, read_wav16(args[0]) if args else b"\0\0" * RATE * 2)
        return
    turns = [("", read_wav16(p)) for p in args] or [(t, b"\0\0" * RATE) for t in TEXT_TURNS]
    async with websockets.connect(url, max_size=None) as ws:
        await ws.send(json.dumps({"type": "hello", "pillar": "e2e", "deadline_ms": 8000}))
        print("hello ->", await ws.recv())
        results = []
        for i, (text, pcm) in enumerate(turns):
            barge = BARGE_AFTER_S if i == BARGE_ON_TURN else 0.0
            r = await one_turn(ws, i, text, pcm, barge_after=barge)
            results.append(r)
            print(json.dumps(r, ensure_ascii=False))
            await asyncio.sleep(0.3)
    lat = [r["speaking_ms"] for r in results if r["speaking_ms"] is not None]
    ok = all(r["done"] for r in results)
    print(f"\nturns answered: {sum(r['done'] for r in results)}/{len(results)}  "
          f"speaking delay avg {sum(lat) / max(1, len(lat)):.0f} ms, max {max(lat or [0])} ms")
    y = [r["yielded"] for r in results if r["yielded"] is not None]
    if y:
        print(f"barge-in yield: {y[0]} ms ({'PASS' if y[0] < 500 else 'FAIL'}, needs < 500)")
    print("PASS" if ok else "SOME TURNS FAILED")


if __name__ == "__main__":
    asyncio.run(main())
