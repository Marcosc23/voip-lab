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
- [ ] **Phase 2** — Digest authentication with users in a database (PostgreSQL/MySQL)
- [ ] **Phase 3** — rtpengine for media relay and NAT traversal
- [ ] **Phase 4** — Asterisk behind Kamailio (voicemail, IVR)
- [ ] **Phase 5** — Python test suite (SIPp scenarios) running in GitHub Actions on every commit
- [ ] **Phase 6** — Deployment to a cloud VM with Ansible / Terraform
- [ ] **Phase 7** — Observability: Prometheus, Grafana and Homer

## Quick start (Phase 1)

Requirements: Linux with Docker and Docker Compose.

```bash
git clone https://github.com/Marcosc23/voip-lab.git
cd voip-lab
docker compose up -d --build
docker compose logs -f kamailio
```

Then configure two softphones (Linphone, Zoiper, MicroSIP...) on the same network:

| Setting  | Phone A          | Phone B          |
|----------|------------------|------------------|
| User     | `1001`           | `1002`           |
| Domain   | IP of the host   | IP of the host   |
| Password | (none, Phase 1)  | (none, Phase 1)  |
| Transport| UDP 5060         | UDP 5060         |

Call `1002` from `1001`. In the logs you will see the `REGISTER` and `INVITE` lines.

Useful commands:

```bash
# Registered users
docker exec voip-lab-kamailio kamcmd ul.dump

# Watch SIP traffic live (on the host)
sudo sngrep port 5060
```

## Security note

Phase 1 has **no authentication**. Run it only on a local network, never on a public IP.

## Troubleshooting

Real problems found while testing Phase 1 with Linphone on the same PC as Kamailio and an iPhone on the same WiFi.

1. **Registration fails (red icon) when the softphone runs on the same host.**
   Linphone also used port 5060, so Kamailio's `200 OK` went back to Kamailio itself and Linphone kept retransmitting `REGISTER`.
   **Fix:** set the softphone's local SIP port to `5070`.

2. **One-way audio.**
   The desktop softphone was registered with domain `127.0.0.1`, so its SDP advertised `127.0.0.1` and the iPhone sent RTP to itself.
   **Fix:** register using the host's LAN IP (e.g. `192.168.x.x`). Proper NAT/media handling comes in Phase 3 with rtpengine.

3. **Kamailio fails to start with `tcp_init(): could not get TCP protocol number`.**
   The `debian:bookworm-slim` image lacks `/etc/protocols`, which Kamailio needs to resolve the TCP protocol number.
   **Fix:** install the `netbase` package in the image (already done in `kamailio/Dockerfile`).

## Repository layout

```
.
├── docker-compose.yml
└── kamailio/
    ├── Dockerfile        # Debian + Kamailio, config validated at build time
    └── kamailio.cfg      # Routing logic: REQINIT, WITHINDLG, REGISTRAR, LOCATION, RELAY
```

## License

MIT
