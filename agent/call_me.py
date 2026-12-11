#!/usr/bin/env python3
"""voip-lab voice agent: call a SIP user and say a message.

    python call_me.py 1002 "Hola Marcos, son las cinco y cuarto."     (v1)
    python call_me.py 1002 --prompt "Recuérdale a Marcos el gimnasio"  (v2)

0. (v2, --prompt) A local LLM (Ollama) writes the message from an instruction;
   the system prompt includes today's date, weekday and time (TZ).
1. Piper TTS (local, no API keys) turns the text into speech.
2. sox converts it to WAV 8 kHz mono 16-bit, which Asterisk plays natively.
3. A call file is dropped into Asterisk's spool (shared Docker volume).
   Asterisk calls PJSIP/<number>@kamailio -> Kamailio -> the registered phone.
4. When the phone answers, Asterisk (context agent-call) plays the message
   and hangs up. Asterisk archives the call file with its result, which this
   script waits for and reports.
"""
import argparse
import os
import re
import sys
import tempfile
import time
import uuid
from pathlib import Path

from agentlib import (DONE, OLLAMA_MODEL, OLLAMA_TIMEOUT, OUTGOING, VOICE, WORK, AgentError,
                      chat, check_asterisk_wav, clean_for_speech, ensure_model, fail,
                      give_to_asterisk, message_system_prompt, synthesize, to_asterisk_wav)

CALLER_ID = os.environ.get("AGENT_CALLER_ID", '"Agente de voz" <500>')
RING_SECONDS = int(os.environ.get("AGENT_RING_SECONDS", "30"))
KEEP_SOUNDS_SECONDS = 24 * 3600        # old messages are deleted after a day

NUMBER_RE = re.compile(r"^[0-9A-Za-z*#+]{1,32}$")


def generate_message(instruction: str) -> str:
    """v2: ask the local LLM to write the message for the call."""
    ensure_model()
    print(f"[agent] Asking {OLLAMA_MODEL} to write the message (max {OLLAMA_TIMEOUT} s)...")
    started = time.time()
    answer = chat([
        {"role": "system", "content": message_system_prompt()},
        {"role": "user", "content": instruction},
    ])
    text = clean_for_speech(answer)
    if not text:
        raise AgentError(f"{OLLAMA_MODEL} returned an empty message")
    print(f"[agent] Generated in {time.time() - started:.0f} s:")
    print(f"        {text}")
    return text


def cleanup_old_sounds(sounds: Path) -> None:
    limit = time.time() - KEEP_SOUNDS_SECONDS
    for f in sounds.glob("*.wav"):
        if f.stat().st_mtime < limit:
            f.unlink(missing_ok=True)


def place_call(number: str, sound_base: Path, call_id: str) -> Path:
    """Write the call file in a staging dir, then move it atomically into outgoing/."""
    content = (
        f"Channel: PJSIP/{number}@kamailio\n"
        f"CallerID: {CALLER_ID}\n"
        "MaxRetries: 0\n"
        "RetryTime: 60\n"
        f"WaitTime: {RING_SECONDS}\n"
        "Context: agent-call\n"
        "Extension: s\n"
        "Priority: 1\n"
        f"Setvar: AGENT_SOUND={sound_base}\n"
        "Archive: yes\n"
    )
    staging = WORK / "tmp" / f"{call_id}.call"
    staging.write_text(content)
    give_to_asterisk(staging)
    target = OUTGOING / staging.name
    os.rename(staging, target)  # same volume -> atomic, Asterisk never reads half a file
    return target


def wait_result(call_id: str, timeout: int) -> str:
    """Wait until Asterisk archives the call file; return its Status."""
    archived = DONE / f"{call_id}.call"
    deadline = time.time() + timeout
    while time.time() < deadline:
        if archived.exists():
            match = re.search(r"^Status:\s*(\w+)", archived.read_text(errors="ignore"), re.M)
            if match:
                archived.unlink(missing_ok=True)
                return match.group(1)
        time.sleep(0.5)
    return "Timeout"


def selftest() -> None:
    """Build-time check: the voice loads and the output is valid for Asterisk."""
    with tempfile.TemporaryDirectory() as tmp:
        raw, out = Path(tmp, "raw.wav"), Path(tmp, "out.wav")
        synthesize("Prueba de voz del laboratorio.", raw)
        to_asterisk_wav(raw, out)
        print(f"selftest OK: {VOICE}, {check_asterisk_wav(out):.1f} s of audio at 8 kHz mono")


def main() -> int:
    parser = argparse.ArgumentParser(description="Call a SIP user and say a message (Piper TTS).")
    parser.add_argument("number", nargs="?", help="SIP user to call, e.g. 1002")
    parser.add_argument("text", nargs="?", help="Message to say, as is (v1)")
    parser.add_argument("--prompt", help="Instruction for the local LLM, which writes the message (v2)")
    parser.add_argument("--dry-run", action="store_true",
                        help="write the message and the audio, but do not call")
    parser.add_argument("--selftest", action="store_true", help="only check TTS + conversion")
    args = parser.parse_args()

    if args.selftest:
        selftest()
        return 0
    if not args.number:
        parser.error("number is required")
    if bool(args.text) == bool(args.prompt):
        parser.error('give either a text or --prompt "instruction" (not both)')
    if not NUMBER_RE.match(args.number):
        parser.error(f"invalid number: {args.number!r}")
    source = (args.text or args.prompt).strip()
    if not source or len(source) > 1000:
        parser.error("text/prompt must be 1-1000 characters")
    if not args.dry_run and not OUTGOING.is_dir():
        sys.exit(f"{OUTGOING} not found: run me with 'docker compose run --rm agent ...'")

    try:
        text = generate_message(source) if args.prompt else source

        if args.dry_run:
            with tempfile.TemporaryDirectory() as tmp:
                raw, out = Path(tmp, "raw.wav"), Path(tmp, "out.wav")
                synthesize(text, raw)
                to_asterisk_wav(raw, out)
                print(f"[agent] Dry run: {check_asterisk_wav(out):.1f} s of audio, no call placed.")
            return 0

        sounds, staging = WORK / "sounds", WORK / "tmp"
        for d in (WORK, sounds, staging):
            d.mkdir(exist_ok=True)
            give_to_asterisk(d)
        cleanup_old_sounds(sounds)

        call_id = time.strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:8]
        sound = sounds / f"{call_id}.wav"
        print(f"[agent] Synthesizing message with Piper ({VOICE})...")
        with tempfile.TemporaryDirectory() as tmp:
            raw = Path(tmp, "raw.wav")
            synthesize(text, raw)
            to_asterisk_wav(raw, sound)
        give_to_asterisk(sound)
        print(f"[agent] Audio ready: {check_asterisk_wav(sound):.1f} s, 8 kHz mono")
    except AgentError as e:
        return fail(str(e))

    place_call(args.number, sound.with_suffix(""), call_id)
    print(f"[agent] Calling {args.number} via Kamailio (rings up to {RING_SECONDS} s)...")

    status = wait_result(call_id, RING_SECONDS + 30)
    if status == "Completed":
        print(f"[agent] {args.number} answered: playing the message, then hanging up.")
        return 0
    if status in ("Expired", "Failed"):
        print(f"[agent] {args.number} did not answer (not registered, busy or no answer).")
        return 2
    print(f"[agent] No result from Asterisk ({status}). Is the asterisk service running?")
    return 1


if __name__ == "__main__":
    sys.exit(main())
