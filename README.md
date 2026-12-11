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
- [ ] **Phase 4** — Asterisk behind Kamailio (voicemail, IVR)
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

Useful commands:

```bash
# Registered users (memory and database)
docker exec voip-lab-kamailio kamcmd ul.dump
docker exec -it voip-lab-mysql sh -c 'mysql -uroot -p"$MYSQL_ROOT_PASSWORD" "$MYSQL_DATABASE" -e "SELECT username, contact, expires FROM location"'

# SIP users
docker exec -it voip-lab-mysql sh -c 'mysql -uroot -p"$MYSQL_ROOT_PASSWORD" "$MYSQL_DATABASE" -e "SELECT username FROM subscriber"'

# Watch SIP traffic live (on the host)
sudo sngrep port 5060
```

## Security note

This is still a **LAN lab**: run it only on a local network, never on a public IP.

- Passwords are stored in plain text in the `subscriber` table (`calculate_ha1`), so any domain/IP works as realm. Fine for a lab, not for production.
- No TLS: SIP signalling and digest challenges travel in clear text.
- MySQL listens only on `127.0.0.1:3306` of the host. Because of host networking, port 3306 must be free on the host.
- Never commit `.env` (it is in `.gitignore`).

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
├── .env.example              # Copy to .env: MySQL credentials and SIP test passwords
├── docker-compose.yml        # MySQL 8 + Kamailio (host networking)
├── kamailio/
│   ├── Dockerfile            # Debian + Kamailio + MySQL module, config validated at build time
│   └── kamailio.cfg          # Routing: REQINIT, WITHINDLG, AUTH, REGISTRAR, LOCATION, RELAY
├── mysql/init/
│   ├── 01-kamailio-schema.sql  # Tables: version, subscriber, location
│   └── 02-sip-users.sh         # Creates users 1001 and 1002 from .env
└── scripts/
    └── set-sip-password.sh   # Change/add a SIP user's password on a running lab
```

## License

MIT
