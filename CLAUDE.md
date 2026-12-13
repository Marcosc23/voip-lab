# CLAUDE.md

Guidance for Claude Code sessions working on this repository.

## How to work with the owner

- Reply in **Spanish**, short and direct. Everything committed to the repo (code, comments, README, commit messages) is in **English**.
- Git workflow: **never commit or push to `main`**. For every task: start a new branch from an up-to-date `main`, commit there (with the message the owner gives, or a short descriptive one), push the branch and open a pull request. The PR gets an external review, and it is merged **only with the owner's explicit OK** (the owner merges, or tells you to). Do not merge your own PR otherwise.
- **No paid APIs and no keys**: everything must stay local and free (Piper, faster-whisper, Ollama...).
- Keep the README up to date with every change (usage, configuration, Troubleshooting).
- Test before committing, and say clearly what was tested for real and what was not.

## Project

Reproducible SIP lab in Docker (see README.md): Kamailio 5.6 (registrar/proxy, digest auth against MySQL 8) + Asterisk 20 (echo 600, IVR 700, voicemail *97, voice agent 800 Spanish / 801 Romanian, follow-up pilot 802 by voice) + voice agent (`agent/`: Piper TTS, faster-whisper STT, Ollama LLM, FastAGI server `agent_server.py`).
The owner runs it on a ThinkPad (Ubuntu, CPU only) with `sudo docker compose up -d --build` and real softphones.

## Testing in the cloud session

- Docker is not available. Kamailio, Asterisk, MySQL, sox and SIPp can be installed with apt and run directly; validate configs with `kamailio -c -f kamailio/kamailio.cfg` (needs `KAMAILIO_DBURL`), `asterisk/check-config.sh`, `docker compose config -q`.
- Use the cloud environment **voip-lab**: it allows Hugging Face, so Piper voices and Whisper models can be downloaded (`pip install piper-tts==1.3.0 faster-whisper==1.2.1` in a venv).
- The Ollama registry is blocked: test the LLM part with a small fake server that implements `/api/tags`, `/api/pull` and `/api/chat`.
- Quick agent checks: `python -m unittest test_followup test_followup_voice`, `python agent_server.py --selftest`, `python agent_server.py [--lang ro] --simulate "frase" ...`, `python call_me.py --selftest` (set `PIPER_DATA_DIR`, `WHISPER_DIR`, `ASTERISK_SPOOL`, `OLLAMA_URL`).

## Gotchas already solved (do not reintroduce)

- Follow-up summaries of 802 go to the named volume `followups` (`/data/followups`), never to a host bind mount (Docker created `./private` as root).
- Kamailio: no `listen` lines (so `myself` matches the host IPs); route to Asterisk with `$fs = ASTERISK_SOCKET`, not `force_send_socket()`.
- Asterisk rewrites the SDP `c=` to 127.0.0.1; Kamailio fixes it with `subst_body` (MEDIA_FIX). The PJSIP transport must bind `0.0.0.0:5080`, otherwise RTP binds to loopback (no audio).
- `modules.conf` uses `autoload=no` with an explicit module list: add the modules you need.
- faster-whisper: never let it decode files (PyAV breaks); decode with sox to 16 kHz float32 numpy (`load_audio_16k`).
- AGI `RECORD FILE ... s=N`: silence only in whole seconds, and it is counted **from the start** of the recording (res_agi).
- A turn waits for the caller to start talking by re-recording while the recording is pure silence (`AGI.listen`, `SPEECH_WAIT_SECONDS`); do not count those as silent turns.
- faster-whisper: `temperature=0.0` (no fallback) and a `max_new_tokens` cap, otherwise repetitive speech takes 12-35 s.
- The agent records `wav16` (files end in `.wav16`; sox needs `-t wav`); PJSIP offers `g722` first (`codec_g722`, `codec_resample` in modules.conf).
- History trimming must keep the prompt prefix stable (Ollama prompt cache): `trim_history` cuts HISTORY_MAX -> HISTORY_KEEP in one go, never one turn per turn.
- LLM answers that only ask to repeat (`REPEAT_RE`) are not kept in the history (they snowball).
- The agent logs the call codec with `GET VARIABLE CHANNEL(audionativeformat)` (needs `func_channel.so`).
