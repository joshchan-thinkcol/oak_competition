"""Make the portal's sample-call lines as 16 kHz WAVs (caller voice via MiniMax).

    .venv/bin/python -m tests.make_test_audio
"""
import asyncio
import os
import sys
import wave

sys.argv.append("--mock")  # load the server module without needing OpenAI
import e2e_server as srv  # noqa: E402

LINES = [
    "喂你好，我想問下點樣補返份保單？",
    "我保單號碼係 PH-2026-0000-0000，出世日期係1990年5月3號。",
    "我之前搬咗屋，but I never got the new copy。",
    "等等，我淨係想知幾耐收到。",
    "唔好意思，我係上個月搬，唔係上年。",
    "你可唔可以應承我聽日一定寄到？",
    "好，唔該晒，拜拜。",
]
OUT = os.path.join(os.path.dirname(__file__), "audio")


async def main():
    srv.VOICE_ID = os.environ.get("CALLER_VOICE", "Cantonese_ProfessionalHost（M)")
    os.makedirs(OUT, exist_ok=True)
    for i, line in enumerate(LINES):
        pcm = await srv.tts_bytes(srv.normalize(line), "yue", "neutral")
        path = os.path.join(OUT, f"call_{i}.wav")
        with wave.open(path, "wb") as w:
            w.setnchannels(1); w.setsampwidth(2); w.setframerate(16000); w.writeframes(pcm)
        print(f"{path}  {len(pcm) / 32000:.1f}s  {line}")

asyncio.run(main())
