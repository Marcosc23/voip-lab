# voip-lab

[![CI](https://github.com/Marcosc23/voip-lab/actions/workflows/ci.yml/badge.svg)](https://github.com/Marcosc23/voip-lab/actions/workflows/ci.yml)

Reproducible SIP lab in Docker: **Kamailio** as SIP registrar/proxy with digest authentication against **MySQL**, **Asterisk** behind it (echo test, IVR, voicemail), a **local AI voice agent** that talks on the phone in Spanish (`800`) and Romanian (`801`), and a **Romanian follow-up call pilot** (`802`) that runs a fixed script and writes a structured summary.

I work with VoIP platforms in production (Kamailio, Asterisk, IvozProvider, SBCs). This repo is where I rebuild that kind of platform from scratch, in public.

## Demo

| Extension | What it does |
|-----------|--------------|
| `600` | Echo test (you hear yourself) |
| `700` | IVR (menu with DTMF options) |
| `*97` | Voicemail (your own mailbox) |
| `800` | Local AI voice agent, Spanish |
| `801` | Local AI voice agent, Romanian |
| `802` | Follow-up call pilot, Romanian (fixed script + saved summary) |

```mermaid
flowchart LR
    phone["Softphone<br/>(1001 / 1002)"] -- "SIP REGISTER / INVITE" --> kam["Kamailio<br/>registrar / proxy<br/>digest auth"]
    kam <--> db[("MySQL 8<br/>subscriber, location")]
    kam -- "SIP" --> ast["Asterisk 20<br/>600 · 700 · *97"]
    phone <-. "RTP" .-> ast
    ast -- "FastAGI<br/>800 · 801 · 802" --> agent["agent-server<br/>faster-whisper (STT)<br/>Ollama (LLM)<br/>Piper (TTS)"]
    agent -- "802 only" --> sum[("Follow-up summaries<br/>Markdown + JSON<br/>volume followups")]
```

**A call to `802`** (tested on 2026-12-14 with a real softphone; anonymized: the distributor's name is replaced by "Owner", the client is the caller's extension). The assistant's lines are the fixed phrases of the script; the client's lines are the answers given in that call:

```
Assistant: Bună ziua! Sunt asistentul virtual al doamnei Owner. Vă sun pentru apelul săptămânal de urmărire. Aveți două minute?
Client:    Da, sigur.
Assistant: Cum v-a mers săptămâna aceasta cu planul?
Client:    Pot să iau shake-ul dacă am diabet?
Assistant: Pentru întrebări de sănătate nu vă pot da sfaturi. Este o întrebare pentru Owner, i-o transmit eu.
Assistant: Vă mai ajunge produsul sau aveți nevoie să comandați ceva?
Client:    Nu, mulțumesc.
Assistant: Doriți să vă sune Owner ca să discutați?
Client:    Da.
Assistant: Vă mulțumesc mult! Owner va primi un rezumat al discuției. O zi bună, la revedere!
```

The health question gets no advice: it is passed on to the distributor. After the call the summary is saved (Markdown + JSON in the `followups` volume) and the client is marked **DE SUNAT** (to call) because of the health question and because they asked for a call. Details: [Follow-up call pilot](#follow-up-call-pilot).

> **GIF / screenshot:** a short recording of a call (`docs/demo.gif`) will be added here. It is not in the repo yet.

## Architecture (current)

```
 softphone 1001 ─┐  SIP (UDP 5060)    ┌──────────────────────────┐       ┌──────────────────────────┐
                 ├───────────────────►│ Kamailio                 │◄─────►│ MySQL 8                  │
 softphone 1002 ─┘  REGISTER, INVITE  │ registrar / proxy        │       │ subscriber: users        │
        ▲                             │ digest auth (401 / 407)  │       │ location: registrations  │
        │                             └────────────┬─────────────┘       └──────────────────────────┘
        │                                          │ SIP to 127.0.0.1:5080 (SDP rewritten: MEDIA_FIX)
        │                             ┌────────────▼─────────────┐
        │   RTP (UDP 10000-10999),    │ Asterisk 20              │
        └────────────────────────────►│ 600 echo · 700 IVR       │
            straight to Asterisk      │ *97 voicemail            │
                                      │ voicemail on no answer   │
                                      └────────────┬─────────────┘
                                                   │ FastAGI (127.0.0.1:4573) for 800 / 801 / 802
                                      ┌────────────▼─────────────┐       ┌──────────────────────────┐
                                      │ agent-server (Python)    │◄─────►│ Ollama (local LLM)       │
                                      │ faster-whisper (STT)     │       └──────────────────────────┘
                                      │ Piper (TTS)              │
                                      │ 800 ES · 801 RO agent    │
                                      │ 802 RO follow-up pilot   │
                                      └──────────────────────────┘
```

Phones register **only to Kamailio**. Asterisk never sees a `REGISTER`: it only receives the calls that Kamailio forwards to it (to `600`, `700`, `800`, `801`, `802`, `*97`, and to `1001`/`1002` for voicemail), and it only accepts SIP from Kamailio.

## What this demonstrates

- **SIP routing and authentication:** `REGISTER` challenged with `401`, calls and other requests with `407`; each user can only register and call as itself; Kamailio is not an open relay (`403 Not relaying`); users and registrations live in MySQL (`subscriber`, `location`), so registrations survive a Kamailio restart.
- **Media without rtpengine (yet):** Asterisk answers with `127.0.0.1` in its SDP; Kamailio rewrites it to the host IP the phone used, and RTP flows directly between the phone and Asterisk.
- **Local AI on a live call:** faster-whisper (speech to text), Ollama (LLM) and Piper (text to speech) driven over FastAGI, in Spanish and Romanian, with G.722 wideband audio when the softphone supports it. No paid APIs and no keys; everything runs on CPU.
- **Follow-up pilot (`802`):** a fixed 4-question script in Romanian; the LLM never talks to the client (it only, optionally, condenses the answers); a structured summary (Markdown + JSON) is saved after the call; no health advice by design (health questions are detected, deferred and flagged).
- **Validation at build time:** `kamailio -c` checks the Kamailio config, `check-config.sh` starts Asterisk and checks modules, endpoint, dialplan and mailboxes, and the agent image runs its selftests (Piper audio valid for Asterisk; Piper speech at 8 kHz understood by Whisper, in Spanish and Romanian). Unit tests for the pilot and for the pure helpers of the 800/801 agent run locally (`python3 -m unittest`).
- **CI (GitHub Actions):** on every push and pull request to `main`, [`ci.yml`](.github/workflows/ci.yml) byte-compiles the agent scripts, runs the unit tests of the pilot and of the 800/801 agent helpers (no Ollama, Piper, Whisper or network needed) and validates `docker-compose.yml` in both start modes (`docker compose config -q` and `docker compose --profile ai config -q`) using placeholder values. It does not build the images or start the stack; SIPp call scenarios are still on the roadmap (Phase 5).
- **Real troubleshooting:** problems found with real softphones (Linphone, an iPhone) and their fixes are written down in [Troubleshooting](#troubleshooting).

## Architecture (target)

Not implemented yet; see the [Roadmap](#roadmap).

- **rtpengine** for media relay and NAT traversal (Phase 3), replacing the SDP rewrite.
- **SIPp test scenarios** running in **GitHub Actions** on every commit (Phase 5).
- **Deployment to a cloud VM** with **Ansible / Terraform** (Phase 6).
- **Observability:** Prometheus + Grafana (metrics) and Homer (SIP capture) (Phase 7).

```
 softphone 1001 ─┐                    ┌─ Asterisk (PBX: voicemail, IVR, voice agent)
                 ├── SIP ── Kamailio ─┤
 softphone 1002 ─┘   (proxy/registrar)└─ rtpengine (media relay / NAT)
                            │
                   Prometheus + Grafana (metrics) · Homer (SIP capture)
```

## Roadmap

- [x] **Phase 1** — Kamailio as SIP registrar + proxy in Docker (two softphones can register and call each other)
- [x] **Phase 2** — Digest authentication with users in a database (MySQL)
- [ ] **Phase 3** — rtpengine for media relay and NAT traversal
- [x] **Phase 4** — Asterisk behind Kamailio (echo test, IVR, voicemail)
- [ ] **Phase 5** — Python test suite (SIPp scenarios) running in GitHub Actions on every commit
- [ ] **Phase 6** — Deployment to a cloud VM with Ansible / Terraform
- [ ] **Phase 7** — Observability: Prometheus, Grafana and Homer

## Quick start

Requirements: Linux with Docker and Docker Compose.

```bash
git clone https://github.com/Marcosc23/voip-lab.git
cd voip-lab
cp .env.example .env     # then edit .env and set your own passwords
docker compose up -d --build
docker compose logs -f kamailio
```

This starts the **core** only. Add the AI stack with `--profile ai` (see [Start modes](#start-modes-core-or-full-ai)).

On the first start MySQL creates the Kamailio tables (`version`, `subscriber`, `location`) and the SIP users `1001` and `1002` with the passwords from `.env` (scripts in `mysql/init/`). Kamailio waits until MySQL is healthy before starting.

Then configure two softphones (Linphone, Zoiper, MicroSIP...) on the same network:

| Setting  | Phone A                       | Phone B                       |
|----------|-------------------------------|-------------------------------|
| User     | `1001`                        | `1002`                        |
| Domain   | LAN IP of the host            | LAN IP of the host            |
| Password | `SIP_PASSWORD_1001` in `.env` | `SIP_PASSWORD_1002` in `.env` |
| Transport| UDP 5060                      | UDP 5060                      |

Call `1002` from `1001`. In the logs you will see the `REGISTER` and `INVITE` lines.

### Start modes: core or full (AI)

The AI services (`ollama` and `agent-server`) are in the Compose profile `ai`, so the lab can run without downloading or starting the AI stack.

| Mode | Command | Services | Extensions that work |
|------|---------|----------|----------------------|
| Core | `docker compose up -d --build` | `mysql`, `kamailio`, `asterisk` | calls between `1001`/`1002`, voicemail on missed calls, `600`, `700`, `*97` |
| Full (AI) | `docker compose --profile ai up -d --build` | core + `ollama` + `agent-server` | all of the above + `800`, `801`, `802` |

> **Upgrading from an older version:** `docker compose up` used to start Ollama and the voice agent too. Now it starts only the core: if you use `800`/`801`/`802`, add `--profile ai` (also to `run`, `build`, `up` and `down` commands that involve the agent, as in the examples below). In core mode a call to `800`/`801`/`802` reaches Asterisk but finds no agent: you hear "sorry, you're having problems" (in English) and the call ends.

The Ollama image is pinned to a fixed version (`ollama/ollama:0.40.22`) instead of `latest`.

### How authentication works (Phase 2)

- `REGISTER` is challenged with `401` (`www_authorize`); a user can only register its own account.
- Requests from local users (`INVITE`, `MESSAGE`...) are challenged with `407` (`proxy_authorize`); the authenticated user must match the `From` user.
- Users are read from the `subscriber` table; registrations are written to the `location` table (they survive a Kamailio restart).
- Kamailio is not an open relay: requests that neither come from nor go to a local user get `403 Not relaying`.

### Changing SIP passwords

The passwords in `.env` are only used the **first time** the database is created. To change a password (or add a user) on a running lab:

```bash
scripts/set-sip-password.sh 1001 'new-password'
```

Then update the password in the softphone. To start again from the values in `.env` instead, delete the database volume (this also deletes all registrations):

```bash
docker compose --profile ai down -v   # --profile ai also removes the AI containers
docker compose up -d                  # add --profile ai for the full stack
```

## Services on Asterisk (Phase 4)

Asterisk runs behind Kamailio: phones never register to Asterisk, they only call numbers that Kamailio forwards to it (SIP on port `5080`, which only accepts requests from Kamailio at `127.0.0.1`).

| Number | Service | How to test |
|--------|---------|-------------|
| `600`  | Echo test | Call `600`: after the intro you hear your own voice. Press `#` to finish. |
| `700`  | IVR menu | Call `700`: "Hello. Press 1 for echo, press 2 for time." `1` → echo test, `2` → current time (timezone `TZ` in `.env`). No key in 7 s → goodbye. |
| `800`  | Voice agent (v3), Spanish | Call `800` and talk: a local AI answers, turn by turn. Say "adiós" to finish. See [Voice agent v3](#voice-agent-v3). |
| `801`  | Voice agent (v3), Romanian | The same agent in Romanian. Say "la revedere" to finish. See [Romanian](#romanian-extension-801). |
| `802`  | Follow-up pilot by voice, Romanian | The fixed 4-question follow-up script; your extension is the "client" and a summary is saved when you hang up. See [Test it by phone](#test-it-by-phone-extension-802). |
| `*97`  | Your voicemail | Call `*97` from `1001` or `1002`: listen to and manage your messages. No PIN asked (Kamailio already authenticated you). |

**Voicemail on missed calls:** a call to `1001` or `1002` goes to the callee's mailbox on Asterisk when:

- the user is not registered,
- the user does not answer within **20 seconds**,
- the user is busy or declines the call (busy greeting).

To test it: unregister 1002 (or let it ring 20 s), call it from 1001 and leave a message after the beep. Then call `*97` from 1002 to listen to it.

Only authenticated local users can call `600`, `700`, `800`, `801`, `802` and `*97`. Requests coming from Asterisk (`127.0.0.1:5080`) are accepted by Kamailio without authentication.

Asterisk can only answer on `127.0.0.1`, so its SDP says `c=IN IP4 127.0.0.1`. Kamailio replaces that address in Asterisk's replies with the host IP the phone used, so the phone sends its audio (RTP, UDP 10000-10999) straight to Asterisk. In Phase 3 rtpengine will take over media handling.

Useful commands:

```bash
# Asterisk console (dialplan, calls, voicemail)
docker exec -it voip-lab-asterisk asterisk -rvvv
docker exec voip-lab-asterisk asterisk -rx "voicemail show users"

# Registered users (memory and database)
docker exec voip-lab-kamailio kamcmd ul.dump
docker exec -it voip-lab-mysql sh -c 'mysql -uroot -p"$MYSQL_ROOT_PASSWORD" "$MYSQL_DATABASE" -e "SELECT username, contact, expires FROM location"'

# SIP users
docker exec -it voip-lab-mysql sh -c 'mysql -uroot -p"$MYSQL_ROOT_PASSWORD" "$MYSQL_DATABASE" -e "SELECT username FROM subscriber"'

# Watch SIP traffic live (on the host)
sudo sngrep port 5060
```

## Voice agent v1

"It calls you and says a message." Fully local: [Piper](https://github.com/OHF-Voice/piper1-gpl) TTS with a Spanish (es_ES) voice, no paid APIs, no keys.

```bash
sudo docker compose --profile ai run --rm agent python call_me.py 1002 "Hola Marcos, son las cinco y cuarto. Recuerda ir al gimnasio."
```

The agent needs the `ai` profile (it depends on Ollama), hence `--profile ai`. The phone `1002` must be registered. It rings with caller ID **Agente de voz (500)**; when you answer you hear the message and the call hangs up. The first run builds the agent image and downloads the Piper voice (`es_ES-davefx-medium`, about 60 MB, from Hugging Face).

How it works:

1. `agent/call_me.py` turns the text into speech with Piper and converts it with `sox` to WAV 8 kHz mono 16-bit (what Asterisk plays natively).
2. It drops an Asterisk **call file** into the spool shared with Asterisk (`asterisk-spool` volume). No AMI, no credentials: the agent's only network is the private `llm` network to reach Ollama (v2).
3. Asterisk calls `PJSIP/1002@kamailio`, i.e. it sends the INVITE to Kamailio (`127.0.0.1:5060`). Kamailio trusts Asterisk, looks up where `1002` is registered and delivers the call. It also puts the host IP in Asterisk's SDP, which says `127.0.0.1`.
4. When you answer, the dialplan context `agent-call` plays the message and hangs up.
5. Asterisk archives the call file with its result. The script waits for it and reports it:

| Exit code | Meaning |
|-----------|---------|
| `0` | Answered: the message is being played |
| `2` | Not answered: not registered, busy or no answer in 30 s (agent calls never go to voicemail) |
| `1` | Error (e.g. no result from Asterisk) |

Options, as environment variables with `-e` (e.g. `docker compose --profile ai run --rm -e AGENT_RING_SECONDS=45 agent python call_me.py ...`): `AGENT_CALLER_ID` (default `"Agente de voz" <500>`), `AGENT_RING_SECONDS` (default `30`). Another Piper voice: build with `docker compose --profile ai build --build-arg PIPER_VOICE=es_ES-sharvard-medium agent`. Check the image without calling anyone: `sudo docker compose --profile ai run --rm agent python call_me.py --selftest`.

## Voice agent v2

The message is written by a **local LLM** (Ollama, CPU only) from an instruction. Still no paid APIs and no keys.

```bash
sudo docker compose --profile ai run --rm agent python call_me.py 1002 --prompt "Recuérdale a Marcos que hoy le toca gimnasio, con tono motivador"
```

```
[agent] Asking gemma3:4b to write the message (max 120 s)...
[agent] Generated in 14 s:
        ...the generated text is shown here...
[agent] Synthesizing message with Piper (es_ES-davefx-medium)...
[agent] Calling 1002 via Kamailio (rings up to 30 s)...
```

How it works: `call_me.py` sends the instruction to Ollama (`/api/chat`) with a system prompt that forces **Spanish, at most 3 short sentences, natural phone tone, plain text (no emojis, no markdown)**. The answer is cleaned up again as a safety net (emojis, markdown and extra sentences are removed), printed, and then Piper and the call work as in v1.

**Model: `gemma3:4b`** (Google Gemma 3, 4B parameters, 4-bit). Among the small models it writes the most natural Spanish (Qwen 2.5 3B sometimes drifts into English or Chinese).

| | `gemma3:4b` (default) | `qwen2.5:3b` (lighter alternative) |
|---|---|---|
| Disk (`ollama-models` volume) | ~3.3 GB | ~1.9 GB |
| RAM while loaded | ~4-5 GB | ~3 GB |
| Recommended laptop | 8 GB RAM minimum, 16 GB comfortable | 8 GB RAM |

- **First use:** if the model is not in Ollama yet, the agent asks Ollama to download it and shows the progress (only once; it stays in the `ollama-models` volume).
- **Speed (estimate):** on a laptop CPU a message takes roughly 10-30 s; the first request after a while also loads the model into RAM. The model stays loaded for 10 minutes after each use.
- **Timeout:** if Ollama does not answer in `OLLAMA_TIMEOUT` seconds (default `120`) the agent stops with a clear error and calls nobody. Ollama not running → error too (`docker compose --profile ai up -d ollama`).
- **Another model:** set `OLLAMA_MODEL` in `.env` (e.g. `qwen2.5:3b`, `llama3.2:3b`).
- **Try without calling:** add `--dry-run` to only generate the text and the audio.
- **Ollama network:** published only on `127.0.0.1:11434` (host) and on the private `llm` network shared with the agent. Test it from the host: `curl http://127.0.0.1:11434/api/tags`.

## Voice agent v3

A **turn-based phone conversation**, all local and free: call `800` and talk to it.

```
you speak ──► Asterisk Record() ──► faster-whisper ──► Ollama ──► Piper ──► Asterisk Playback ──► you hear
               (ends after 1 s        (speech to text,   (gemma3:4b,  (text to
                of silence, max 15 s;  Whisper "base")     keeps the    speech)
                waits up to 8 s for
                you to start)
                                                           history; a short filler
                                                           phrase plays meanwhile)
```

- Extension `800` (Spanish) and `801` (Romanian) run `AGI(agi://127.0.0.1:4573/conversation,<es|ro>)`. The **`agent-server`** service (same image as the agent, started by `docker compose --profile ai up`) is a FastAGI server in Python that drives the call.
- Greeting → you talk → the agent answers → you talk... The call ends when you say **"adiós"** (or "hasta luego", "chao", "eso es todo"...), after **2 silent turns** in a row ("¿Sigues ahí?" after the first one) or when you hang up. Press `#` to end your turn without waiting for the silence.
- The agent is called **Nora** (`AGENT_NAME` in `.env`): it says so in the greeting and the system prompt.
- The system prompt includes **today's date, weekday and time** (`TZ` in `.env`) and asks for very short, natural Spanish answers without emojis or markdown. The v2 `--prompt` mode uses the date and time too.
- End of turn = **1 s of silence** (`RECORD_SILENCE_SECONDS`; Asterisk only accepts whole seconds). If it cuts you off mid-sentence, set it to 2.
- **Time to start talking:** Asterisk counts that silence from the start of the recording, so on its own a turn would end after 1 s if you had not started yet. The agent restarts the recording while it only holds silence, for up to **8 s** (`SPEECH_WAIT_SECONDS`), before it says "¿Sigues ahí?". The log shows it as `record 5.2s in 5 part(s)`.
- Speech to text: **faster-whisper `base`** (int8, CPU), `WHISPER_MODEL` in `.env`, with **temperature 0 and no fallback**: Whisper's default retries at higher temperatures when the text looks repetitive, and phrases like "No, no, no..." took 12-35 s; now ~1 s.
- **G.722 (HD voice):** Asterisk offers `g722` first, then `ulaw`, `alaw`, `gsm`, and the agent records at 16 kHz (`wav16`). If your softphone has G.722 enabled, Whisper gets wideband audio (clearly better, above all in Romanian); otherwise G.711 is used as before.

### Usage

```bash
sudo docker compose --profile ai up -d --build   # first build downloads Whisper (base ~150 MB + small ~500 MB) and 2 Piper voices
sudo docker compose logs -f agent-server # watch the conversation
```

Then call **`800`** from `1001` or `1002`. Every turn is logged (example; the times depend on your PC):

```
[call 1797004864.0 from 1001, es] codec g722
[call 1797004864.0 from 1001, es][turn 1] heard: "¿Qué día es hoy?" (record 3.0s in 1 part(s), stt 0.8s)
[call 1797004864.0 from 1001, es][turn 1] reply: "Hoy es viernes, once de diciembre." (llm 2.9s, tts 0.3s, 2.3s audio; filler 1.2s + wait 2.0s; silence->filler 0.8s, silence->reply 4.0s)
[call 1797004864.0 from 1001, es] caller said goodbye
```

Try the whole pipeline without a phone (Piper's voice plays the caller, converted to 8 kHz like a phone line):

```bash
sudo docker compose exec agent-server python agent_server.py --simulate "Hola, ¿qué día es hoy?" "Cuéntame un chiste corto" "Vale, adiós"
```

### Romanian (extension 801)

Call **`801`** to talk to the same agent in Romanian. Everything is still local and free:

- Speech to text: Whisper **`small`** with the language fixed to Romanian (`WHISPER_MODEL_RO`). `base` garbles Romanian on 8 kHz phone audio ("Spune-mi o glumă scurtă" → "Spunem obruma scorta"); `small` gets it right but takes ~2x longer than `base` (about 2 s per phrase on your PC).
- Romanian decoding uses **beam search 5** (`WHISPER_BEAM_SIZE_RO`) and a short Romanian **initial prompt** (`WHISPER_PROMPT_RO`) that steers Whisper towards Romanian with diacritics and punctuation. Measured here on 8 kHz audio: "Ce vremea fii mâine" → "Ce vremea fie mâine", and with G.722 (16 kHz) "Ce vreme va fi mâine" (correct). Costs ~0.3 s per phrase.
- **Enable G.722 in the softphone** you call 801 from (and put it first): it is the biggest improvement for Romanian.
- Voice: Piper **`ro_RO-mihai-medium`** (male), downloaded at build time.
- LLM: the same Ollama model with a **system prompt written in Romanian** (date and time included); `gemma3:4b` writes decent Romanian. Greeting, filler phrases ("Hmm, stai puțin.", "Bine, o secundă."...) and goodbye are in Romanian.
- Finish with "la revedere", "pa", "ciao", "asta e tot", "noapte bună"...
- Why a separate extension instead of detecting the language: Whisper's language detection often confuses Spanish and Romanian on short phrases from a phone line, and one wrong turn makes the agent answer in the wrong language.

```bash
sudo docker compose exec agent-server python agent_server.py --lang ro --simulate "Bună ziua, cum te numești?" "Ce zi este azi?" "Mulțumesc, la revedere."
```

RAM: Whisper `small` adds ~1 GB (both Whisper models stay loaded so that neither extension pays a load on its first turn).

### Latency

Measured on a real PC (laptop CPU, no GPU) **before** the optimizations: silence 1.5-2 s, Whisper `small` ~1.9 s, Ollama `gemma3:4b` 2-6 s per turn and **12 s on the first turn** (model loading).

What the agent does now to answer sooner:

| Change | Effect |
|--------|--------|
| Ollama keeps the model in RAM forever (`keep_alive: -1`) and `agent-server` warms it up when it starts | the first turn no longer pays the ~10 s of loading |
| Whisper `base` instead of `small` | ~2x faster (here 0.5 s instead of 1.2 s per phrase), a bit less accurate |
| Answers capped at 60 tokens (`num_predict`); a sentence cut by the cap is dropped | shorter generation |
| End of turn after 1 s of silence instead of 2 s | -1 s |
| A filler phrase ("Mmm, déjame ver.", "Vale, un segundo."...) pre-rendered with Piper plays while the LLM and Piper work | you hear something ~1 s after you stop talking |
| The system prompt's fixed part goes first and the date last | Ollama reuses the cached prompt |

Expected now, from the end of your phrase: filler after **~1 s of silence + ~1 s of Whisper**, answer after **~4-8 s** with `gemma3:4b` (less with a smaller model). The real numbers are in the logs: `stt`, `llm`, `tts`, `silence->filler`, `silence->reply`.

### Configuration (`.env`)

| Variable | Default | What it does |
|----------|---------|--------------|
| `OLLAMA_MODEL` | `gemma3:4b` | LLM. **Faster alternatives:** `qwen2.5:1.5b` (~1 GB, about 2-3x faster, simpler Spanish) or `llama3.2:3b` (~2 GB, in between). Downloaded on first use. |
| `OLLAMA_KEEP_ALIVE` | `-1` | how long Ollama keeps the model in RAM (`-1` = always; e.g. `30m` to free RAM) |
| `WHISPER_MODEL` | `base` | Whisper for Spanish (800): `tiny`, `base` or `small` (more accurate, ~2x slower). Baked into the image: run `sudo docker compose --profile ai build agent-server` after changing it. |
| `WHISPER_MODEL_RO` | `small` | Whisper for Romanian (801); same rules. `base` is not good enough for Romanian. |
| `AGENT_NAME` | `Nora` | the agent's name |
| `RECORD_SILENCE_SECONDS` | `1` | seconds of silence that end your turn (whole seconds) |
| `SPEECH_WAIT_SECONDS` | `8` | how long the agent waits for you to start talking before the turn counts as silent |
| `WHISPER_BEAM_SIZE` / `WHISPER_BEAM_SIZE_RO` | `1` / `5` | Whisper beam size for Spanish / Romanian (1 = greedy, fastest) |
| `WHISPER_PROMPT_RO` | a short Romanian phrase | Whisper initial prompt for Romanian (`WHISPER_PROMPT` for Spanish, empty by default) |
| `FOLLOWUP_OWNER_NAME` | (none) | follow-up pilot: the distributor's full name (required for extension `802` and `--followup`); see [Follow-up call pilot](#follow-up-call-pilot) |

After changing `.env`: `sudo docker compose --profile ai up -d agent-server`. RAM: Whisper `base` ~300 MB plus Ollama ~4-5 GB with `gemma3:4b` (~1.5 GB with `qwen2.5:1.5b`), kept loaded all the time.

## Follow-up call pilot

A pilot for a distributor (of nutrition products) who follows up their clients every week by phone or WhatsApp. An assistant calls the client, asks **four short questions in Romanian** and writes a structured summary, so the distributor only calls in person the clients who need it. **For now it is a lab test only**: you play the client by calling extension **`802`** from your own softphone, or by typing in the text simulation. No calls to real clients, no SIP trunk, nothing paid. Code: `agent/followup.py` (engine, the same for both), `agent_server.py` (`followup_call` for 802, `--followup` for the text simulation).

The script (formal register, *dumneavoastră*), always the same fixed phrases:

1. Intro: "Bună ziua! Sunt asistentul virtual al doamnei *&lt;name&gt;*. Vă sun pentru apelul săptămânal de urmărire. Aveți două minute?" No → "Nicio problemă, vă mulțumesc! O zi bună și la revedere." and the call ends (an unclear answer is asked again once).
2. "Cum v-a mers săptămâna aceasta cu planul?"
3. "Vă mai ajunge produsul sau aveți nevoie să comandați ceva?"
4. "Doriți să vă sune *&lt;first name&gt;* ca să discutați?" (asked again once if the answer is unclear)
5. Closing: "Vă mulțumesc mult! *&lt;first name&gt;* va primi un rezumat al discuției. O zi bună, la revedere!"

Also: an empty answer → "Mai sunteți acolo?" (two in a row end the call); a goodbye ("la revedere", "pa"...) ends the call and keeps the answers given so far.

**Limits.** The assistant does follow-up, reminders and restocking only: **no health advice, diagnoses, concrete diets or promised results**. This holds by design:

- Everything the assistant says is a fixed phrase: the LLM never talks to the client.
- Health questions or remarks (medicines, illnesses, pain, pregnancy, "is it healthy...", diets...) are detected; the assistant says "Pentru întrebări de sănătate nu vă pot da sfaturi. Este o întrebare pentru *&lt;first name&gt;*, i-o transmit eu." and goes on with the script. The summary lists them and marks the client **to call**.
- The LLM (Ollama, optional) only condenses the answers for the summary. Its system prompt repeats the limits, and its text is thrown away (rule-based summary instead) if it contains advice or promises (`recomand`, `ar trebui`, `dietă`, `garantat`...), is too long or is not valid JSON. It never decides the yes/no fields.

**Summary**, in Romanian, saved as Markdown + JSON (folder `0700`, files `0600`; `FOLLOWUP_DIR` to change it) in the Docker volume **`followups`** for calls to `802`, or in **`private/followups/`** (git-ignored) for the local text simulation: client (the name or id you pass), date and time (`TZ`), duration, outcome, how it goes (good / not so good / unclear, with the client's words), needs product (yes/no/unclear and what), wants a call, health questions, **what to do** (call or not, and why: asked for a call, health question, bad week, unclear answer, call cut) and the whole conversation. **Never commit real client data**: use ids such as `Client-01` in tests.

### Test it by phone (extension 802)

Same pieces as `801` (Asterisk records `wav16`, Whisper `small` in Romanian, waits up to 8 s for you to start, `#` ends your turn), but **the agent only plays the fixed phrases of the script**: Ollama is never asked what to say, only (optionally) to condense the summary after the call. The phrases are rendered with Piper **once, when `agent-server` starts** (log: `follow-up pilot (802): script rendered with Piper`), so after your answer you only wait for the end of turn (1 s of silence) plus Whisper (~1-2 s).

The "client" is your **caller ID**: calling from `1001` writes a summary for client `1001`. No client names are used.

1. In **`.env`**, put the distributor's name (the placeholder `"First Last"` is refused) and, if you want Romanian time in the summary, the timezone:

   ```bash
   FOLLOWUP_OWNER_NAME="Ana Pop"      # fictitious example: put the real name; .env is git-ignored
   TZ=Europe/Bucharest                # optional: date/time of the summary (also used by the IVR)
   ```

2. Rebuild and start (Kamailio, Asterisk and `agent-server` changed):

   ```bash
   sudo docker compose --profile ai up -d --build
   sudo docker compose logs agent-server | grep -E "802|follow-up"
   ```

   You should see `follow-up pilot (802): script rendered with Piper in ...s` and `FastAGI listening on 127.0.0.1:4573 (call 800 Spanish, 801 Romanian, 802 follow-up pilot)`. If you see `WARNING: extension 802 (follow-up pilot) will refuse calls: FOLLOWUP_OWNER_NAME ...`, fix `.env` and run `sudo docker compose --profile ai up -d agent-server`.

3. Watch the call live in a second terminal: `sudo docker compose logs -f agent-server`

4. From the softphone registered as `1001` (G.722 first in the codec list, as for `801`), **call `802`** and answer in Romanian. You should hear (male Piper voice):

   | You hear | Say for a full call | Other cases to try |
   |----------|---------------------|--------------------|
   | "Bună ziua! Sunt asistentul virtual al doamnei Ana Pop. Vă sun pentru apelul săptămânal de urmărire. Aveți două minute?" | "Da, sigur." | "Nu am timp acum" → "Nicio problemă, vă mulțumesc! O zi bună și la revedere." and it hangs up (outcome `declined`) |
   | "Cum v-a mers săptămâna aceasta cu planul?" | "Foarte bine, am slăbit un kilogram." | a health question, e.g. "Pot să iau shake-ul dacă am diabet?" → "Pentru întrebări de sănătate nu vă pot da sfaturi. Este o întrebare pentru Ana, i-o transmit eu." and the script goes on |
   | "Vă mai ajunge produsul sau aveți nevoie să comandați ceva?" | "Nu mai am ceai, aș vrea să comand." | hang up here → partial summary, outcome `hung_up` |
   | "Doriți să vă sune Ana ca să discutați?" | "Nu, mulțumesc." | stay silent twice → "Mai sunteți acolo?" + the question again, then "Vă mulțumesc! Ana va primi un rezumat. La revedere!" (outcome `no_answer`) |
   | "Vă mulțumesc mult! Ana va primi un rezumat al discuției. O zi bună, la revedere!" and it hangs up | | "la revedere" at any point ends the call (outcome `goodbye`) |

   The log shows every turn and, at the end, where the summary went:

   ```
   [followup 1797197884.1 from 1001] codec g722
   [followup 1797197884.1 from 1001][turn 1] heard: "Da, sigur, spuneți." (record 3.7s in 2 part(s), stt 1.3s)
   [followup 1797197884.1 from 1001] agent: Cum v-a mers săptămâna aceasta cu planul?
   ...
   [followup 1797197884.1 from 1001] outcome completed, summary (rules+llm) saved to /data/followups/2026-12-13_2338_1001.md
   ```

5. **Read the last summary** (it lives in the Docker volume `followups`, mounted at `/data/followups` in `agent-server`; there is no host folder, so nothing is created as root in your checkout):

   ```bash
   # The last summary (Markdown)
   sudo docker compose exec agent-server sh -c 'cat "$(ls -t /data/followups/*.md | head -1)"'
   # The same as JSON
   sudo docker compose exec agent-server sh -c 'cat "$(ls -t /data/followups/*.json | head -1)"'
   # All of them, newest first
   sudo docker compose exec agent-server ls -lt /data/followups
   # A copy owned by you (your shell writes the file, not Docker)
   sudo docker compose exec -T agent-server sh -c 'cat "$(ls -t /data/followups/*.md | head -1)"' > ~/followup-last.md
   ```

   Files are named `<date>_<time>_<caller>.md` (e.g. `2026-12-13_2338_1001.md`, then `-2`, `-3`... within the same minute). They survive `docker compose up -d --build` and restarts; **`docker compose --profile ai down -v` deletes them** (with the other volumes).

If `FOLLOWUP_OWNER_NAME` is missing or still `"First Last"`, a call to `802` plays the generic Romanian error ("Îmi pare rău, acum nu pot să răspund...") and hangs up, the log says `ERROR: extension 802 cannot run: FOLLOWUP_OWNER_NAME ...`, no summary is written, and `800`/`801` keep working.

### Run the simulation

The distributor's name is not in the repo: export `FOLLOWUP_OWNER_NAME` with the real name (or keep it in `.env`), or pass `--owner`. The `.env.example` placeholder `"First Last"` (and an empty name) is refused with an error that names the variable to change. Text mode needs only Python 3 (no Piper, no Whisper), so the simplest is to run it on the host:

```bash
cd agent
FOLLOWUP_OWNER_NAME="Ana Pop" TZ=Europe/Bucharest OLLAMA_URL=http://127.0.0.1:11434 python3 agent_server.py --followup "Client-01"
```

You see the assistant's lines and type the client's answers at `client>` (Ctrl-D = the client hangs up):

```
agent: Bună ziua! Sunt asistentul virtual al doamnei Ana Pop. Vă sun pentru apelul săptămânal de urmărire. Aveți două minute?
client> Da, spuneți
agent: Cum v-a mers săptămâna aceasta cu planul?
client> Bine, am slăbit un kilogram. E sănătos să beau două shake-uri pe zi?
agent: Pentru întrebări de sănătate nu vă pot da sfaturi. Este o întrebare pentru Ana, i-o transmit eu.
agent: Vă mai ajunge produsul sau aveți nevoie să comandați ceva?
client> Nu mai am ceai, aș vrea să comand
agent: Doriți să vă sune Ana ca să discutați?
client> Nu, mulțumesc
agent: Vă mulțumesc mult! Ana va primi un rezumat al discuției. O zi bună, la revedere!

# Apel de urmărire: Client-01
- **Cum merge:** bine (Bine, am slăbit un kilogram. ...)
- **Are nevoie de produs:** da: Nu mai am ceai, aș vrea să comand
- **Vrea să fie sunat(ă):** nu
- **Întrebări de sănătate (de discutat personal):** ...
- **De făcut:** **DE SUNAT** (are întrebări de sănătate)
...
[followup] summary saved to .../private/followups/2026-12-13_2211_client-01.md (and ...json)
```

Options: `--answers "Da" "Bine" "Mai am" "Nu"` instead of typing; `--no-llm` for the rule-based summary only (without `--no-llm`, if Ollama is not reachable it says so and falls back to the rules).

The text simulation run on the host (the command above, in `agent/`) writes to `private/followups/`. Run inside the container (`sudo docker compose exec agent-server python agent_server.py --followup Client-01`), it writes to the `followups` volume like `802`.

Tests (no Ollama, no audio, no Asterisk; fictitious names only). `test_followup_voice` drives the real FastAGI server with a fake Asterisk on the socket (full call, no time, silence, hang-up mid-call, health question, missing/placeholder name with 800/801 still routed, phrases rendered once). `test_agent` covers the pure helpers of the 800/801 agent (speech cleanup, goodbye and repeat detection in Spanish and Romanian, history trimming, silence detection):

```bash
cd agent && python3 -m unittest test_followup test_followup_voice test_agent -v
```

### What is missing for real calls

- **Outbound call**: `802` is the client calling the agent. For real use the agent has to call the client (a call file, as `call_me.py` does, into the same `followup` FastAGI script).
- **Client identity**: the caller ID stands in for the client. Real calls need a client list (kept outside the repo, like the summaries) that maps each number to an id.
- **Speech recognition on real voices**: tested here only with Piper's voice. On 8 kHz audio Whisper once heard "diabet" as "viabet" (the health question would not be flagged) and a bare "Da." as "Leu." (the question is asked again). Check with real people and G.722 before trusting the health flag.
- **SIP trunk** to reach real phone numbers (a provider account, outbound route in Asterisk, caller ID): not set up, and it has a cost.
- **Consent**: each client must agree beforehand to receive automated calls and to have their answers summarized (GDPR in Romania/EU: tell them what is stored, for how long, and how to opt out). The intro already says it is a virtual assistant.
- **Calling hours and retries**: only on reasonable days and hours in the client's time zone, a limit of attempts, and a do-not-call list.
- **Client list**: kept outside the repo, like the summaries (`private/`, the `followups` volume).

## Security note

This is still a **LAN lab**: run it only on a local network, never on a public IP.

- Passwords are stored in plain text in the `subscriber` table (`calculate_ha1`), so any domain/IP works as realm. Fine for a lab, not for production.
- No TLS: SIP signalling and digest challenges travel in clear text.
- MySQL listens only on `127.0.0.1:3306` of the host. Because of host networking, port 3306 must be free on the host.
- Asterisk SIP listens on `0.0.0.0:5080` (needed for RTP, see Troubleshooting) but only accepts Kamailio: the PJSIP `identify` matches `127.0.0.1`, anything else gets `401`. Kamailio trusts anything coming from `127.0.0.1:5080`, so do not run a softphone on that port on the host (use `5070`, see Troubleshooting).
- Host ports used: 5060 (Kamailio), 5080 (Asterisk), 3306 (MySQL, loopback), 4573 (agent-server FastAGI, loopback, `ai` profile only), 11434 (Ollama, loopback, `ai` profile only), 10000-10999/udp (Asterisk RTP).
- Never commit `.env` (it is in `.gitignore`).

## Troubleshooting

Real problems found while testing the lab with Linphone on the same PC as Kamailio and an iPhone on the same WiFi.

### Voice agent: "¿Sigues ahí?" right after the greeting, or the call hangs up when you take a moment to answer

Asterisk's `RECORD FILE ... s=1` counts the silence from the start of the recording, so a turn ended after 1 s if you had not started talking, and two of those hung up the call. Fixed: the agent restarts the recording while it only holds silence, up to `SPEECH_WAIT_SECONDS` (8 s). If background noise on your line stops that (the recording is not pure silence), the turn is still transcribed and Whisper's VAD drops the noise.

### Voice agent: answers get slower after ~6 turns, or it keeps saying "nu am înțeles"

- Ollama only reuses its cached prompt while the beginning of the conversation is unchanged. The history used to be trimmed by one turn every turn from turn 7 on, so each answer re-read the whole history (`llm` went from 2.5 s to 9 s). Now it grows up to 20 messages and is then cut to the last 10 in one go: one slower turn, then fast again.
- Answers that only ask you to repeat ("Perdona, no te he entendido", "Nu am înțeles, poți să repeți?") are no longer kept in the history: a few of them made the model answer everything that way. The system prompt also tells the model to guess what you meant from an imperfect transcription, to accept facts you tell it, and not to invent facts it does not know.

### Voice agent: very slow answer (10-30 s) after a repetitive phrase ("Nu, nu, nu...")

Whisper's default temperature fallback re-decoded repetitive text several times. Fixed with temperature 0, no fallback, and a token cap proportional to the length of the recording. `stt` in the log should stay at ~0.5 s (`base`) / ~1.5 s (`small`).

### Follow-up pilot: "FOLLOWUP_OWNER_NAME is not set" or "is still the .env.example placeholder"

The name is kept out of the repo on purpose, and the example value `"First Last"` is refused so the assistant never introduces itself with it.

- **Extension 802** (you hear "Îmi pare rău, acum nu pot să răspund..." and the call ends; the log says `ERROR: extension 802 cannot run`): set `FOLLOWUP_OWNER_NAME` in `.env`, then `sudo docker compose --profile ai up -d agent-server` (it is read when the container starts; `--owner` does not apply to 802).
- **Text simulation**: export the distributor's real name before running `agent_server.py --followup` (e.g. `export FOLLOWUP_OWNER_NAME="Ana Pop"`, a fictitious example), or pass `--owner "Ana Pop"`.

### Follow-up pilot: no summary after a call to 802

Look for the `[followup ...]` lines in `sudo docker compose logs agent-server`: the last ones say `summary (...) saved to /data/followups/...` or `ERROR: could not save the summary`. Summaries are inside the `followups` volume, not in `private/` (see [Test it by phone](#test-it-by-phone-extension-802) to read them). If the call never reached the agent (you hear "sorry, you're having problems" in English), `agent-server` was down: `sudo docker compose ps agent-server`.

### Voice agent: Romanian is badly transcribed

The agent logs the codec of every call: `[call ... from 1001, ro] codec g722` is wideband; `ulaw` or `alaw` means 8 kHz audio, where Whisper `small` makes many more mistakes. In that case enable **G.722** in the softphone's audio codecs and move it to the top. (`sudo docker compose exec asterisk asterisk -rx "pjsip show channelstats"` also shows the codec, but only **while** a call is up; after the call it prints "No objects found".)

If it is still not good enough with G.722, `WHISPER_MODEL_RO=medium` is more accurate but about 3x slower on CPU (rebuild: `sudo docker compose --profile ai build agent-server`).

1. **Registration fails (red icon) when the softphone runs on the same host.**
   Linphone also used port 5060, so Kamailio's `200 OK` went back to Kamailio itself and Linphone kept retransmitting `REGISTER`.
   **Fix:** set the softphone's local SIP port to `5070`.

2. **One-way audio.**
   The desktop softphone was registered with domain `127.0.0.1`, so its SDP advertised `127.0.0.1` and the iPhone sent RTP to itself.
   **Fix:** register using the host's LAN IP (e.g. `192.168.x.x`). Proper NAT/media handling comes in Phase 3 with rtpengine.

3. **Kamailio fails to start with `tcp_init(): could not get TCP protocol number`.**
   The `debian:bookworm-slim` image lacks `/etc/protocols`, which Kamailio needs to resolve the TCP protocol number.
   **Fix:** install the `netbase` package in the image (already done in `kamailio/Dockerfile`).

4. **No audio when calling Asterisk (e.g. `600` from the iPhone).**
   `tcpdump` showed RTP from the phone arriving at the host (`192.168.100.151:10050`), but Asterisk sent no RTP at all. The PJSIP transport had `bind = 127.0.0.1:5080`, and Asterisk binds the RTP sockets to the transport's address, so RTP was bound to loopback and could not talk to the LAN.
   **Fix:** `bind = 0.0.0.0:5080` in `asterisk/config/pjsip.conf` (already done). Only Kamailio is still accepted, because the `identify` section matches `127.0.0.1`.

5. **`agent-server` build fails in the Whisper selftest: `TypeError: open() got an unexpected keyword argument 'metadata_errors'`** (in `faster_whisper/audio.py`, `decode_audio` → `av.open`).
   faster-whisper 1.2.1 decodes audio files with PyAV, and the latest PyAV (`av` 19) that pip installs no longer accepts that argument.
   **Fix:** the agent no longer lets Whisper decode files: `sox` converts the recording to 16 kHz mono and Whisper gets it as a numpy array, so PyAV is never used (already done in `agent/agent_server.py`, `load_audio_16k`). Tested with the real Whisper `small` model and PyAV 19.0.2.

## Repository layout

```
.
├── .env.example              # Copy to .env: MySQL credentials, SIP test passwords, timezone, pilot name
├── private/                  # git-ignored: follow-up summaries of the local text simulation (802 uses the "followups" volume)
├── docker-compose.yml        # Core: MySQL 8 + Kamailio + Asterisk (host networking); profile "ai": Ollama + agent-server; agent (on demand)
├── agent/
│   ├── Dockerfile            # Python + Piper + faster-whisper + models, checked at build time
│   ├── agentlib.py           # Shared: Ollama client, prompts with date/time, Piper, sox, spool
│   ├── agent_server.py       # Voice agent v3: FastAGI server (800 Spanish, 801 Romanian, 802 follow-up pilot)
│   ├── followup.py           # Follow-up call pilot: fixed Romanian script, limits, summary (--followup)
│   ├── test_followup.py      # Tests of the follow-up pilot (python3 -m unittest test_followup)
│   ├── test_followup_voice.py # Tests of 802 through the FastAGI server with a fake Asterisk
│   ├── test_agent.py         # Tests of the 800/801 agent helpers (text cleanup, goodbye/repeat, history, silence)
│   └── call_me.py            # Voice agent: call a user and say a message (v1) or an LLM-written one (v2)
├── asterisk/
│   ├── Dockerfile            # Ubuntu 24.04 + Asterisk 20, config validated at build time
│   ├── check-config.sh       # Build-time check: modules, endpoint, dialplan, mailboxes
│   └── config/               # Minimal config: pjsip, extensions (600/700/800/801/802/*97, agent-call), voicemail...
├── kamailio/
│   ├── Dockerfile            # Debian + Kamailio + MySQL module, config validated at build time
│   └── kamailio.cfg          # Routing: AUTH, REGISTRAR, SERVICES, LOCATION, VOICEMAIL, MEDIA_FIX
├── mysql/init/
│   ├── 01-kamailio-schema.sql  # Tables: version, subscriber, location
│   └── 02-sip-users.sh         # Creates users 1001 and 1002 from .env
└── scripts/
    └── set-sip-password.sh   # Change/add a SIP user's password on a running lab
```

## License

MIT
