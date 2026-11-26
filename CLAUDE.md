# CLAUDE.md — E2E Cantonese Voice Agent (Cyberport Final Round)

You are helping build and harden a **voice-in, voice-out insurance customer-service agent** for a live
competition final on **Fri 27 Nov 2026**. Judges score **what the room hears**: natural Cantonese,
correct answers, fast replies and no failures. Reliability beats cleverness.

## Current stack

```
customer speech ──► ChatGPT (speech → text reply) ──► MiniMax TTS ──► audio reply
                        (LLM file)                      (TTS file)
```

- `e2e_server.py` (port 8100, "Way 1"): gpt-realtime-2 hears the caller and writes the reply as text →
  MiniMax speech-2.8-turbo via fal speaks it (MODE=hybrid, default). Falls back to cascade
  (gpt-4o-mini-transcribe → gpt-4.1-mini → MiniMax) if Realtime fails. No holding line (`LATE_FILLER` is "" in prompts.py;
  set it to e.g. 「好，等我睇睇。」 to play it when no audio after 2.5 s). Also serves the browser test page at `/`.
- `tts_text.py`: text clean-up for TTS, sentence chunker, language and upset detection.
- `static/index.html`: browser test page (Start call, then speak; hands-free or tap to talk).
- `test_call.py`: fake portal: multi-turn call + barge-in check, prints delays.
- `tests/test_tts_text.py`: unit tests (`.venv/bin/python -m tests.test_tts_text`).
- `codex_llm_server_v3.py`, `minimax_tts_server.py`: old single-pillar servers, kept for reference.
- `e2e_realtime_server.py` (port 8101): second E2E server using the ChatGPT voice model
  (gpt-realtime-2, voice marin) end to end. Same protocol, same test page, also an ASR endpoint.
- `prompts.py`: the agent's instructions, shared by both servers. Also (Way 1 only) the fixed lines: `LATE_FILLER` (off; a holding line if no
  sound 2.5 s after the caller stops), `GOODBYE`, `FALLBACK`, backup-path `FILLERS`. e2e_server.py pings fal every 30 s
  to keep it warm (`KEEP_WARM_S`, 0 = off).
- `realtime_brain.py`: OpenAI Realtime session per call (used by e2e_realtime_server.py and MODE=hybrid).
- `tests/make_test_audio.py`: makes the portal's sample-call lines as WAVs in tests/audio/.
- macOS python.org Python has no CA bundle: websockets connections to OpenAI must use certifi (done in
  realtime_brain.py). fal stalls 7-20 s sometimes: e2e_server.py hedges with a second request after 2.5 s.
- `.env`: `OPENAI_API_KEY`, `FAL_API_KEY`.
- Modes (env `MODE`): `hybrid` (default), `cascade` (our ASR -> GPT -> MiniMax), `realtime` (OpenAI voice model
  hears and speaks), `hybrid` (OpenAI Realtime hears and writes, MiniMax speaks). If Realtime fails, the
  call falls back to cascade; if everything fails, a pre-made "please repeat" clip plays.
- The same server is also the ASR endpoint (hello pillar `asr`), for portal captions / "reads text".
- Portal: choose "My model hears the voice"; the server handles an empty or filled `text` either way.
- One command (server + tunnel + prints the wss:// URL): `./start.sh 2` (Way 2, main) or `./start.sh 1` (Way 1).
- Run: `.venv/bin/python e2e_server.py` (add `--mock` to skip OpenAI), open http://127.0.0.1:8100.
  Portal: `cloudflared tunnel --protocol http2 --url http://127.0.0.1:8100`, register the `wss://` URL.
- Per-turn logs: `runs/e2e_turns.jsonl`.

## The endpoint contract (do not break)

- The portal calls our **registered E2E endpoint** using **protocol v1.2**.
  The only spec on disk is the starter-kit README (~/Downloads/cantobench-starter/README.md); put the v1.2
  spec at docs/protocol_v1.2.md if there is a newer one, and read it before touching the server.
- Read the spec before changing anything in the request/response path. Match message formats, audio
  format (sample rate, encoding, chunking) and session handling **exactly**.
- If the spec is unclear, ask. Don't guess.
- The portal's **live conversation page** runs exactly like the final. It's the source of truth for testing.

## What the live test looks like

- A person plays the **customer**, speaking live. About **2–3 min, 10+ turns**, on **insurance scenarios**
  (enquiries, claims, policy servicing, complaints, coverage questions).
- **Basic part**: hold a coherent, helpful multi-turn conversation.
- **Bonus parts** (optional, chosen by us):
  - **Barge-in**: the customer interrupts mid-reply
  - **Language switching**: the customer switches between Cantonese and English (maybe Mandarin)
- Top 3 teams get a **harder** follow-up conversation, so the system must also cope with harder cases.
- A failure on **our** side gets only **one retry, at the end of the round**. Crashes are very costly.

## Priorities (in order)

1. **Never crash or hang.** Every external call has a timeout and a fallback.
2. **Low latency.** Minimise time from end of user speech to first audio out.
3. **Natural spoken Cantonese** that sounds good through TTS.
4. **Correct, context-aware answers** across 10+ turns.
5. **Bonus parts**, only if they work reliably.

## Engineering requirements

### Latency
- **Stream everything possible**: stream LLM tokens → split at sentence boundaries (`。！？，` and `.!?`)
  → send each chunk to TTS → stream audio out while later chunks generate.
- Reuse HTTP clients and connections. No per-request client creation or cold imports.
- Log per-turn timings: `asr_ms`, `llm_first_token_ms`, `llm_total_ms`, `tts_first_audio_ms`,
  `turn_total_ms`. Target first audio in about 1.5 s or less.

### Robustness
- Timeouts on every OpenAI and MiniMax call. Retry once on transient errors only.
- **Fallback audio**: pre-generate short clips (e.g. 「唔好意思，請你再講多一次？」, 「請稍等一陣。」)
  and play one if ASR, LLM or TTS fails, so the conversation keeps going instead of going silent.
- Handle empty or unclear transcriptions by asking the customer to repeat.
- Isolate errors per session. One bad turn must not kill the session.
- Structured logs for every turn (transcript, reply, timings, errors). **Never log secrets.**

### Conversation state
- Keep the full turn history per session and pass it to the LLM each turn.
- Remember details the customer has already given (name, policy type, the issue) and don't ask again.
- Cap history length or tokens so latency doesn't grow over 10+ turns.

### Barge-in (bonus)
- Detect user speech while we're playing audio (VAD, or protocol events if v1.2 provides them).
- On interrupt: **stop playback immediately**, cancel in-flight LLM and TTS tasks, record only the part of the
  reply that was actually played, then handle the new input.
- Use cancellable async tasks. No orphaned generations.

### Language switching (bonus)
- Detect the language of each user turn and **reply in the customer's current language**.
- Set the MiniMax language/voice parameters per reply (check the MiniMax docs for the current language-boost
  options). Code-mixed Cantonese–English is normal in Hong Kong. Don't treat it as a switch.

## LLM system prompt rules

- Reply in **spoken colloquial Cantonese (口語)**, e.g. 「係」「冇」「嘅」「咗」, not written Chinese (書面語).
- Write in Traditional Chinese characters.
- **Short turns**: 1–3 sentences, because long monologues hurt latency and naturalness. Ask clarifying questions.
- Polite, warm customer-service persona for an insurance company.
- **Never invent** specific premiums, policy clauses, claim approvals or guarantees. Say what would need to be
  checked, or offer next steps.
- Write numbers and amounts in a way TTS reads correctly (see below).
- No markdown, lists, emoji or symbols in replies. Everything is spoken.

## TTS text normalisation

Before sending text to MiniMax, normalise anything TTS might misread:
- Money: `HK$1,200` → Cantonese reading; percentages, dates, times, ages
- Phone numbers and policy numbers: read digit by digit
- Insurance abbreviations: `MPF`, `VHIS`, `QDAP`, `CI` (critical illness), etc.
- Polyphonic characters (多音字): keep a pronunciation fixes list (e.g. in `pronunciation.py` or JSON)
  and apply it through MiniMax's pronunciation-dictionary option
- Keep normalisation in one module with unit tests, so fixes on Friday morning are quick and safe.

## Testing

- `tests/scenarios/`: scripted multi-turn insurance conversations (text and recorded audio), including:
  - a basic enquiry (coverage, premium questions)
  - a claim walkthrough
  - an angry or complaining customer
  - the customer correcting earlier info
  - code-mixed Cantonese–English
  - an interrupt mid-reply (barge-in)
  - full language switches
  - silence, noise and unclear audio
- An automated runner that plays each scenario against the local endpoint and reports latency and errors.
- Before calling a change done: **run the scenarios locally, then test on the portal's live conversation page.**

## Change rules

- **Until Thu 26 Nov**: improve freely, but every change needs scenario tests to pass and a portal test.
- **Fri 27 Nov morning**: small, reversible fixes only (prompt wording, pronunciation, TTS settings).
  No refactors, no new dependencies, no protocol changes.
- **Fri afternoon**: frozen. Keep a tagged last known-good version (`git tag final-known-good`) and be able to
  roll back in under a minute.
- Commit small and often, with clear messages, so any change can be reverted on its own.

## Secrets

- Keys are loaded from `.env` only (e.g. via `python-dotenv`).
- **Never** print, log, hard-code or commit keys. Make sure `.env` is in `.gitignore`.
- Don't display `.env` contents, even when debugging.
