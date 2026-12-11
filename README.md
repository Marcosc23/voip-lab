# voip-lab

Reproducible SIP platform lab: Kamailio + Asterisk + rtpengine in Docker, automated with Ansible and CI.

I work with carrier-grade VoIP platforms in production (Kamailio, Asterisk, IvozProvider, SBCs). This repo is where I rebuild that kind of platform from scratch, in public, and automate it step by step.

## Architecture (target)

```
 softphone 1001 ─┐                    ┌─ Asterisk (PBX: voicemail, IVR, queues)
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

On the first start MySQL creates the Kamailio tables (`version`, `subscriber`, `location`) and the SIP users `1001` and `1002` with the passwords from `.env` (scripts in `mysql/init/`). Kamailio waits until MySQL is healthy before starting.

Then configure two softphones (Linphone, Zoiper, MicroSIP...) on the same network:

| Setting  | Phone A                       | Phone B                       |
|----------|-------------------------------|-------------------------------|
| User     | `1001`                        | `1002`                        |
| Domain   | LAN IP of the host            | LAN IP of the host            |
| Password | `SIP_PASSWORD_1001` in `.env` | `SIP_PASSWORD_1002` in `.env` |
| Transport| UDP 5060                      | UDP 5060                      |

Call `1002` from `1001`. In the logs you will see the `REGISTER` and `INVITE` lines.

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
docker compose down -v
docker compose up -d
```

## Services on Asterisk (Phase 4)

Asterisk runs behind Kamailio: phones never register to Asterisk, they only call numbers that Kamailio forwards to it (SIP on port `5080`, which only accepts requests from Kamailio at `127.0.0.1`).

| Number | Service | How to test |
|--------|---------|-------------|
| `600`  | Echo test | Call `600`: after the intro you hear your own voice. Press `#` to finish. |
| `700`  | IVR menu | Call `700`: "Hello. Press 1 for echo, press 2 for time." `1` → echo test, `2` → current time (timezone `TZ` in `.env`). No key in 7 s → goodbye. |
| `*97`  | Your voicemail | Call `*97` from `1001` or `1002`: listen to and manage your messages. No PIN asked (Kamailio already authenticated you). |

**Voicemail on missed calls:** a call to `1001` or `1002` goes to the callee's mailbox on Asterisk when:

- the user is not registered,
- the user does not answer within **20 seconds**,
- the user is busy or declines the call (busy greeting).

To test it: unregister 1002 (or let it ring 20 s), call it from 1001 and leave a message after the beep. Then call `*97` from 1002 to listen to it.

Only authenticated local users can call `600`, `700` and `*97`. Requests coming from Asterisk (`127.0.0.1:5080`) are accepted by Kamailio without authentication.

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
sudo docker compose run --rm agent python call_me.py 1002 "Hola Marcos, son las cinco y cuarto. Recuerda ir al gimnasio."
```

The phone `1002` must be registered. It rings with caller ID **Agente de voz (500)**; when you answer you hear the message and the call hangs up. The first run builds the agent image and downloads the Piper voice (`es_ES-davefx-medium`, about 60 MB, from Hugging Face).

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

Options, as environment variables with `-e` (e.g. `docker compose run --rm -e AGENT_RING_SECONDS=45 agent python call_me.py ...`): `AGENT_CALLER_ID` (default `"Agente de voz" <500>`), `AGENT_RING_SECONDS` (default `30`). Another Piper voice: build with `docker compose build --build-arg PIPER_VOICE=es_ES-sharvard-medium agent`. Check the image without calling anyone: `sudo docker compose run --rm agent python call_me.py --selftest`.

## Voice agent v2

The message is written by a **local LLM** (Ollama, CPU only) from an instruction. Still no paid APIs and no keys.

```bash
sudo docker compose run --rm agent python call_me.py 1002 --prompt "Recuérdale a Marcos que hoy le toca gimnasio, con tono motivador"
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
- **Timeout:** if Ollama does not answer in `OLLAMA_TIMEOUT` seconds (default `120`) the agent stops with a clear error and calls nobody. Ollama not running → error too (`docker compose up -d ollama`).
- **Another model:** set `OLLAMA_MODEL` in `.env` (e.g. `qwen2.5:3b`, `llama3.2:3b`).
- **Try without calling:** add `--dry-run` to only generate the text and the audio.
- **Ollama network:** published only on `127.0.0.1:11434` (host) and on the private `llm` network shared with the agent. Test it from the host: `curl http://127.0.0.1:11434/api/tags`.

## Security note

This is still a **LAN lab**: run it only on a local network, never on a public IP.

- Passwords are stored in plain text in the `subscriber` table (`calculate_ha1`), so any domain/IP works as realm. Fine for a lab, not for production.
- No TLS: SIP signalling and digest challenges travel in clear text.
- MySQL listens only on `127.0.0.1:3306` of the host. Because of host networking, port 3306 must be free on the host.
- Asterisk SIP listens on `0.0.0.0:5080` (needed for RTP, see Troubleshooting) but only accepts Kamailio: the PJSIP `identify` matches `127.0.0.1`, anything else gets `401`. Kamailio trusts anything coming from `127.0.0.1:5080`, so do not run a softphone on that port on the host (use `5070`, see Troubleshooting).
- Host ports used: 5060 (Kamailio), 5080 (Asterisk), 3306 (MySQL, loopback), 11434 (Ollama, loopback), 10000-10999/udp (Asterisk RTP).
- Never commit `.env` (it is in `.gitignore`).

## Troubleshooting

Real problems found while testing the lab with Linphone on the same PC as Kamailio and an iPhone on the same WiFi.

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

## Repository layout

```
.
├── .env.example              # Copy to .env: MySQL credentials, SIP test passwords, timezone
├── docker-compose.yml        # MySQL 8 + Kamailio + Asterisk (host networking) + Ollama + agent (on demand)
├── agent/
│   ├── Dockerfile            # Python + Piper TTS + Spanish voice, TTS checked at build time
│   └── call_me.py            # Voice agent: call a user and say a message (v1) or an LLM-written one (v2)
├── asterisk/
│   ├── Dockerfile            # Ubuntu 24.04 + Asterisk 20, config validated at build time
│   ├── check-config.sh       # Build-time check: modules, endpoint, dialplan, mailboxes
│   └── config/               # Minimal config: pjsip, extensions (600/700/*97, agent-call), voicemail...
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
