# Debian bookworm has no "asterisk" package; Ubuntu 24.04 ships Asterisk 20 LTS.
FROM ubuntu:24.04

RUN apt-get update \
 && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
      asterisk asterisk-core-sounds-en-gsm tzdata \
 && rm -rf /var/lib/apt/lists/*

# Replace the ~100 sample configs with our minimal set. Keep the package
# defaults of a few configs the Asterisk core always reads.
RUN mkdir /tmp/keep \
 && cd /etc/asterisk \
 && mv acl.conf ccss.conf cdr.conf cel.conf features.conf indications.conf pjproject.conf udptl.conf /tmp/keep/ \
 && rm -rf /etc/asterisk/* \
 && mv /tmp/keep/* /etc/asterisk/ && rmdir /tmp/keep \
 && mkdir -p /var/run/asterisk /var/spool/asterisk/voicemail \
      /var/spool/asterisk/outgoing /var/spool/asterisk/outgoing_done \
 && chown -R asterisk:asterisk /var/run/asterisk /var/spool/asterisk /var/lib/asterisk /var/log/asterisk
COPY config/ /etc/asterisk/

# Validate the config at build time: start Asterisk, check endpoint,
# dialplan and mailboxes, stop it. A broken config fails the build.
COPY check-config.sh /usr/local/bin/check-config.sh
RUN chown -R asterisk:asterisk /etc/asterisk \
 && chmod +x /usr/local/bin/check-config.sh \
 && check-config.sh

# SIP (only Kamailio is accepted) and RTP
EXPOSE 5080/udp 10000-10999/udp

# -f: stay in foreground, -vvv: verbose output to docker logs
CMD ["asterisk", "-f", "-vvv"]
