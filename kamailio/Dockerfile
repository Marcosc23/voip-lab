FROM debian:bookworm-slim

RUN apt-get update \
 && apt-get install -y --no-install-recommends kamailio netbase \
 && rm -rf /var/lib/apt/lists/*

COPY kamailio.cfg /etc/kamailio/kamailio.cfg

# Validate the config at build time: a broken config fails the build
RUN kamailio -c -f /etc/kamailio/kamailio.cfg

EXPOSE 5060/udp 5060/tcp

# -DD: stay in foreground, -E: log to stderr (docker logs)
CMD ["kamailio", "-DD", "-E", "-f", "/etc/kamailio/kamailio.cfg"]
