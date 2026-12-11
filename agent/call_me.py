#!/usr/bin/env python3
"""voip-lab voice agent v1: call a SIP user and say a message.

    python call_me.py 1002 "Hola Marcos, son las cinco y cuarto."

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
import subprocess
import sys
import tempfile
import time
import uuid
import wave
from pathlib import Path

SPOOL = Path(os.environ.get("ASTERISK_SPOOL", "/var/spool/asterisk"))
OUTGOING = SPOOL / "outgoing"          # Asterisk picks up call files here
DONE = SPOOL / "outgoing_done"         # ...and archives them here with "Status:"
WORK = SPOOL / "agent"                 # our sounds and staging area
VOICE_DIR = Path(os.environ.get("PIPER_DATA_DIR", "/opt/piper-voices"))
VOICE = os.environ.get("PIPER_VOICE", "es_ES-davefx-medium")
CALLER_ID = os.environ.get("AGENT_CALLER_ID", '"Agente de voz" <500>')
RING_SECONDS = int(os.environ.get("AGENT_RING_SECONDS", "30"))
KEEP_SOUNDS_SECONDS = 24 * 3600        # old messages are deleted after a day

NUMBER_RE = re.compile(r"^[0-9A-Za-z*#+]{1,32}$")


def synthesize(text: str, out_wav: Path) -> None:
    """Text -> WAV with Piper (22.05 kHz for 'medium' voices)."""
    from piper import PiperVoice

    model = VOICE_DIR / f"{VOICE}.onnx"
    if not model.exists():
        sys.exit(f"Piper voice not found: {model}")
    voice = PiperVoice.load(model)
    with wave.open(str(out_wav), "wb") as wav_file:
        voice.synthesize_wav(text, wav_file)


def to_asterisk_wav(src: Path, dst: Path) -> None:
    """Any WAV -> WAV 8 kHz, mono, 16-bit signed (Asterisk's native .wav)."""
    subprocess.run(
        ["sox", str(src), "-r", "8000", "-c", "1", "-b", "16", "-e", "signed-integer", str(dst)],
        check=True,
    )


def check_asterisk_wav(path: Path) -> float:
    """Return the duration in seconds; fail if the format is not 8 kHz mono 16-bit."""
    with wave.open(str(path), "rb") as w:
        if (w.getframerate(), w.getnchannels(), w.getsampwidth()) != (8000, 1, 2):
            sys.exit(f"Unexpected WAV format in {path}")
        return w.getnframes() / 8000


def give_to_asterisk(path: Path) -> None:
    """Make a file ours -> Asterisk's (same owner as the spool dir)."""
    st = os.stat(OUTGOING)
    os.chown(path, st.st_uid, st.st_gid)
    os.chmod(path, 0o664 if path.is_file() else 0o775)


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
    parser.add_argument("text", nargs="?", help="Message to say (Spanish voice)")
    parser.add_argument("--selftest", action="store_true", help="only check TTS + conversion")
    args = parser.parse_args()

    if args.selftest:
        selftest()
        return 0
    if not args.number or not args.text:
        parser.error("number and text are required")
    if not NUMBER_RE.match(args.number):
        parser.error(f"invalid number: {args.number!r}")
    text = args.text.strip()
    if not text or len(text) > 1000:
        parser.error("text must be 1-1000 characters")
    if not OUTGOING.is_dir():
        sys.exit(f"{OUTGOING} not found: run me with 'docker compose run --rm agent ...'")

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
