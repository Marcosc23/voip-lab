#!/usr/bin/env python3
"""voip-lab voice agent: call a SIP user and say a message.

    python call_me.py 1002 "Hola Marcos, son las cinco y cuarto."     (v1)
    python call_me.py 1002 --prompt "Recuérdale a Marcos el gimnasio"  (v2)

0. (v2, --prompt) A local LLM (Ollama) writes the message from an instruction.
1. Piper TTS (local, no API keys) turns the text into speech.
2. sox converts it to WAV 8 kHz mono 16-bit, which Asterisk plays natively.
3. A call file is dropped into Asterisk's spool (shared Docker volume).
   Asterisk calls PJSIP/<number>@kamailio -> Kamailio -> the registered phone.
4. When the phone answers, Asterisk (context agent-call) plays the message
   and hangs up. Asterisk archives the call file with its result, which this
   script waits for and reports.
"""
import argparse
import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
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

# v2: local LLM with Ollama
OLLAMA_URL = os.environ.get("OLLAMA_URL", "http://ollama:11434").rstrip("/")
OLLAMA_MODEL = os.environ.get("OLLAMA_MODEL", "gemma3:4b")
OLLAMA_TIMEOUT = int(os.environ.get("OLLAMA_TIMEOUT", "120"))  # seconds to write the message

SYSTEM_PROMPT = """Eres un asistente que escribe mensajes que se leerán en voz alta en una llamada telefónica.
Reglas obligatorias:
- Responde siempre en español de España, aunque la instrucción esté en otro idioma.
- Como máximo tres frases cortas, en total menos de 60 palabras.
- Tono natural y cercano, como una persona que habla por teléfono.
- Solo texto plano: sin emojis, sin markdown, sin listas, sin asteriscos, sin comillas y sin títulos.
- Escribe números y horas como se dicen en voz alta, por ejemplo las cinco y cuarto en lugar de 17:15.
- Devuelve solo el mensaje que se va a leer, sin explicaciones ni comentarios."""


class AgentError(Exception):
    """An error with a message meant for the user."""


def ollama_request(path: str, payload: dict | None, timeout: float):
    """POST (or GET if payload is None) to Ollama; returns the open response.
    Timeouts are raised as TimeoutError so each caller can explain them."""
    data = None if payload is None else json.dumps(payload).encode()
    req = urllib.request.Request(f"{OLLAMA_URL}{path}", data=data,
                                 headers={"Content-Type": "application/json"})
    try:
        return urllib.request.urlopen(req, timeout=timeout)
    except urllib.error.HTTPError as e:
        detail = e.read().decode(errors="ignore")[:200]
        raise AgentError(f"Ollama returned HTTP {e.code} for {path}: {detail}") from None
    except (urllib.error.URLError, ConnectionError) as e:
        if isinstance(getattr(e, "reason", None), (TimeoutError, socket.timeout)):
            raise TimeoutError from None
        raise AgentError(f"cannot reach Ollama at {OLLAMA_URL} ({getattr(e, 'reason', e)}). "
                         "Is the 'ollama' service running? (docker compose up -d ollama)") from None


def ensure_model() -> None:
    """Download the model the first time (Ollama pulls it; can take minutes)."""
    try:
        with ollama_request("/api/tags", None, timeout=10) as resp:
            names = {m.get("name", "") for m in json.load(resp).get("models", [])}
    except (TimeoutError, socket.timeout):
        raise AgentError(f"Ollama at {OLLAMA_URL} did not answer within 10 s") from None
    wanted = OLLAMA_MODEL if ":" in OLLAMA_MODEL else f"{OLLAMA_MODEL}:latest"
    if wanted in names or OLLAMA_MODEL in names:
        return
    print(f"[agent] First use: downloading model {OLLAMA_MODEL} into Ollama (only once)...")
    last_pct = -10
    try:
        # Long download: no global timeout, but fail if Ollama is silent for 5 min
        with ollama_request("/api/pull", {"model": OLLAMA_MODEL, "stream": True}, timeout=300) as resp:
            for line in resp:
                msg = json.loads(line or b"{}")
                if "error" in msg:
                    raise AgentError(f"Ollama could not download {OLLAMA_MODEL}: {msg['error']}")
                total, done = msg.get("total"), msg.get("completed")
                if total and done:
                    pct = int(done * 100 / total)
                    if pct >= last_pct + 10:
                        print(f"[agent]   {msg.get('status', 'downloading')}: {pct}% of {total / 1e9:.1f} GB")
                        last_pct = pct
                if msg.get("status") == "success":
                    print("[agent] Model downloaded.")
                    return
    except (TimeoutError, socket.timeout):
        raise AgentError(f"download of {OLLAMA_MODEL} stalled for 5 minutes") from None
    raise AgentError(f"download of {OLLAMA_MODEL} ended without success")


def clean_for_speech(text: str, max_sentences: int = 3) -> str:
    """Safety net for the TTS: plain text, no emojis/markdown, at most 3 sentences."""
    text = re.sub(r"[\U0001F000-\U0001FAFF\u2600-\u27BF\uFE0F\u200D]", "", text)  # emojis
    text = re.sub(r"(?m)^\s*(?:[-*+•]|\d+[.)])\s+", "", text)                     # list markers
    text = re.sub(r"[*_#`~>|\[\]]", "", text)                                       # markdown
    text = text.replace('"', "").replace("“", "").replace("”", "").replace("«", "").replace("»", "")
    text = re.sub(r"\s+", " ", text).strip()
    sentences = re.split(r"(?<=[.!?…])\s+", text)
    return " ".join(sentences[:max_sentences]).strip()


def generate_message(instruction: str) -> str:
    """Ask the local LLM to write the message for the call."""
    ensure_model()
    print(f"[agent] Asking {OLLAMA_MODEL} to write the message (max {OLLAMA_TIMEOUT} s)...")
    payload = {
        "model": OLLAMA_MODEL,
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": instruction},
        ],
        "stream": False,
        "keep_alive": "10m",
        "options": {"temperature": 0.7, "num_predict": 150, "num_ctx": 2048},
    }
    started = time.time()
    try:
        with ollama_request("/api/chat", payload, timeout=OLLAMA_TIMEOUT) as resp:
            answer = json.load(resp).get("message", {}).get("content", "")
    except (TimeoutError, socket.timeout):
        raise AgentError(f"Ollama did not answer within {OLLAMA_TIMEOUT} s. On CPU the first "
                         "request also loads the model into RAM; try again or raise "
                         "OLLAMA_TIMEOUT (e.g. -e OLLAMA_TIMEOUT=300).") from None
    text = clean_for_speech(answer)
    if not text:
        raise AgentError(f"{OLLAMA_MODEL} returned an empty message")
    print(f"[agent] Generated in {time.time() - started:.0f} s:")
    print(f"        {text}")
    return text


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
        ["sox", str(src), "-r", "8000", "-c", "1", "-b", "16", "-e", "signed-integer", str(dst),
         # -3 dB of headroom: resampling Piper's near full-scale audio would clip
         "gain", "-3"],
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
    except AgentError as e:
        print(f"[agent] ERROR: {e}", file=sys.stderr)
        return 1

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
