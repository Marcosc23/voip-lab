#!/bin/sh
# Start Asterisk with the lab config, verify that everything loaded, stop it.
set -u
fail=0

asterisk
i=0
until asterisk -rx "core waitfullybooted" >/dev/null 2>&1; do
    i=$((i + 1))
    if [ "$i" -ge 30 ]; then echo "check-config: Asterisk did not start"; exit 1; fi
    sleep 1
done

check() {   # check "<CLI command>" "<text the output must contain>"
    out="$(asterisk -rx "$1" 2>&1)"
    if printf '%s\n' "$out" | grep -q -- "$2"; then
        echo "check-config: OK   $1"
    else
        echo "check-config: FAIL $1 (expected: $2)"; printf '%s\n' "$out"; fail=1
    fi
}

for m in chan_pjsip res_pjsip_endpoint_identifier_ip res_rtp_asterisk app_echo app_voicemail app_sayunixtime pbx_spool res_agi codec_g722 codec_resample format_wav func_channel; do
    check "module show like ${m}.so" "1 modules loaded"
done
check "pjsip show transport transport-udp" "0.0.0.0:5080"
check "pjsip show endpoint kamailio"       "Match: 127.0.0.1"
check "pjsip show endpoint kamailio"       "g722"
check "dialplan show 600@from-kamailio"    "Echo()"
check "dialplan show 700@from-kamailio"    "ivr-main"
check "dialplan show s@ivr-main"           "WaitExten"
check "dialplan show *97@from-kamailio"    "VoiceMailMain"
check "dialplan show vmu1001@from-kamailio" "VoiceMail("
check "dialplan show 800@from-kamailio"    "AGENT_LANG=es"
check "dialplan show 801@from-kamailio"    "AGENT_LANG=ro"
check "dialplan show 802@from-kamailio"    "followup-agent"
check "dialplan show s@followup-agent"     "agi://127.0.0.1:4573/followup"
check "dialplan show s@voice-agent"        "agi://127.0.0.1:4573/conversation,\${AGENT_LANG}"
check "dialplan show s@agent-call"         "Playback(\${AGENT_SOUND})"
check "voicemail show users"               "1001"
check "voicemail show users"               "1002"

asterisk -rx "core stop now" >/dev/null 2>&1
sleep 1
exit "$fail"
