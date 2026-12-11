FROM debian:bookworm-slim

RUN apt-get update \
 && apt-get install -y --no-install-recommends kamailio kamailio-mysql-modules netbase \
 && rm -rf /var/lib/apt/lists/*

COPY kamailio.cfg /etc/kamailio/kamailio.cfg

# Validate the config at build time: a broken config fails the build.
# The real database URL is given at runtime (KAMAILIO_DBURL in docker-compose.yml).
RUN KAMAILIO_DBURL=mysql://check:check@127.0.0.1:3306/kamailio \
    kamailio -c -f /etc/kamailio/kamailio.cfg

EXPOSE 5060/udp 5060/tcp

# -DD: stay in foreground, -E: log to stderr (docker logs)
CMD ["kamailio", "-DD", "-E", "-f", "/etc/kamailio/kamailio.cfg"]
