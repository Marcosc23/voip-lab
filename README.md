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
