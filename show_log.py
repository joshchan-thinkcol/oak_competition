#!/usr/bin/env python3
"""Print recent calls as a readable transcript.

    .venv/bin/python show_log.py        # Way 1, last 20 turns
    .venv/bin/python show_log.py 2      # Way 2
    .venv/bin/python show_log.py 2 50   # Way 2, last 50 turns
"""
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
way = sys.argv[1] if len(sys.argv) > 1 else "1"
count = int(sys.argv[2]) if len(sys.argv) > 2 else 20
path = os.path.join(HERE, "runs", "e2e_turns.jsonl" if way == "1" else "e2e_realtime_turns.jsonl")
if not os.path.exists(path):
    raise SystemExit(f"No log yet: {path}")

with open(path, encoding="utf-8") as f:
    rows = [json.loads(line) for line in f if line.strip()][-count:]

for r in rows:
    if r.get("index") == 0:
        print("\n" + "=" * 60 + f"\nNew call  {r.get('time', '')}")
    fa = r.get("first_audio_ms")
    speed = f"{fa / 1000:.1f}s" if fa else "-"
    ra = r.get("reply_audio_ms")
    extra = f", real answer after {ra / 1000:.1f}s" if ra and r.get("late_filler") else ""
    print(f"\n[turn {r.get('index')}]  first sound after {speed}{extra}")
    print(f"  Caller: {r.get('user') or '(nothing heard)'}")
    print(f"  Agent:  {r.get('reply') or '(no reply)'}")
    if r.get("rt_error") or r.get("error"):
        print(f"  Problem: {r.get('rt_error') or r.get('error')}")
