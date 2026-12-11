#!/usr/bin/env python3
"""voip-lab voice agent v3: turn-based phone conversation over FastAGI.

Asterisk extension 800 runs AGI(agi://127.0.0.1:4573/conversation). For each call:

    greeting -> [ RECORD FILE (stops after 2 s of silence, max 15 s)
                  -> faster-whisper (STT, CPU)
                  -> Ollama (LLM, with the conversation history)
                  -> Piper (TTS) -> STREAM FILE ]  ... repeat

The call ends when the caller says goodbye ("adiós", "hasta luego"...), after two
silent turns in a row, or when the caller hangs up. Every turn is logged with
what Whisper heard, what the LLM answered and how long each step took.

    python agent_server.py                      # run the FastAGI server
    python agent_server.py --selftest           # Piper -> 8 kHz -> Whisper (build check)
    python agent_server.py --simulate "Hola" "¿Qué día es hoy?"   # full turns, no phone
"""
import argparse
import array
import functools
import os
import re
import shutil
import socketserver
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
import wave
from pathlib import Path

import agentlib
from agentlib import (OLLAMA_MODEL, WORK, AgentError, check_asterisk_wav, clean_for_speech,
                      conversation_system_prompt, ensure_model, give_to_asterisk, log,
                      to_asterisk_wav)

AGI_LISTEN = os.environ.get("AGI_LISTEN", "127.0.0.1:4573")
WHISPER_MODEL = os.environ.get("WHISPER_MODEL", "small")
WHISPER_DIR = os.environ.get("WHISPER_DIR", "/opt/whisper")
WHISPER_THREADS = int(os.environ.get("WHISPER_THREADS", "0"))     # 0 = all cores
LLM_TIMEOUT = int(os.environ.get("CONVERSATION_LLM_TIMEOUT", "60"))

RECORD_MAX_MS = 15000      # longest user turn
SILENCE_S = 2              # end of turn after this much silence (Asterisk: whole seconds)
MAX_SILENT_TURNS = 2       # this many silent turns in a row -> goodbye
MAX_TURNS = 20
HISTORY_MESSAGES = 12      # user/assistant messages kept (plus the system prompt)
SILENCE_RMS = 200          # below this RMS (16-bit) a recording counts as silence

PROMPTS = {  # fixed phrases, rendered once at startup (no LLM latency)
    "greeting": "Hola, soy el asistente de voz del laboratorio. ¿En qué te puedo ayudar?",
    "still_there": "¿Sigues ahí? Te escucho.",
    "goodbye": "Hasta luego, que vaya bien.",
    "repeat": "Perdona, no te he entendido. ¿Me lo repites?",
    "error": "Lo siento, ahora mismo no puedo responder. Inténtalo un poco más tarde. Hasta luego.",
}
GOODBYE_RE = re.compile(
    r"\b(adios|hasta luego|hasta pronto|hasta manana|hasta otra|chao|chau|nos vemos|"
    r"cuelga|puedes colgar|eso es todo|bye|buenas noches)\b")

PROMPT_DIR = WORK / "prompts"
CONV_DIR = WORK / "conv"


# --- Speech to text ----------------------------------------------------------
@functools.lru_cache(maxsize=1)
def whisper_model():
    from faster_whisper import WhisperModel

    return WhisperModel(WHISPER_MODEL, device="cpu", compute_type="int8",
                        cpu_threads=WHISPER_THREADS, download_root=WHISPER_DIR,
                        local_files_only=True)


_whisper_lock = threading.Lock()


def load_audio_16k(wav_path: Path):
    """WAV -> float32 numpy array, 16 kHz mono, as Whisper expects.

    Decoded with sox instead of faster-whisper's own decode_audio(), which uses
    PyAV and breaks with new PyAV releases ("open() got an unexpected keyword
    argument 'metadata_errors'"). Passing an array means PyAV is never used.
    """
    import numpy as np

    raw = subprocess.run(
        ["sox", str(wav_path), "-t", "raw", "-r", "16000", "-c", "1", "-b", "16",
         "-e", "signed-integer", "-L", "-"],
        check=True, capture_output=True).stdout
    return np.frombuffer(raw, dtype="<i2").astype(np.float32) / 32768.0


def transcribe(wav_path: Path) -> str:
    """Spanish STT on CPU. Greedy decoding + VAD: fast and drops pure noise."""
    audio = load_audio_16k(wav_path)
    with _whisper_lock:
        segments, _ = whisper_model().transcribe(
            audio, language="es", beam_size=1, vad_filter=True,
            condition_on_previous_text=False)
        return " ".join(s.text.strip() for s in segments).strip()


def is_silent(wav_path: Path) -> bool:
    """Recording is (almost) only silence: too short or too quiet."""
    try:
        with wave.open(str(wav_path), "rb") as w:
            if w.getsampwidth() != 2 or w.getnframes() < w.getframerate() * 0.3:
                return True
            samples = array.array("h", w.readframes(w.getnframes()))
    except (FileNotFoundError, wave.Error, EOFError):
        return True
    rms = (sum(s * s for s in samples) / len(samples)) ** 0.5
    return rms < SILENCE_RMS


def is_goodbye(text: str) -> bool:
    plain = unicodedata.normalize("NFD", text.lower())
    plain = "".join(c for c in plain if unicodedata.category(c) != "Mn")  # no accents
    return bool(GOODBYE_RE.search(plain))


def tts_to(text: str, dst: Path) -> None:
    """Piper -> WAV 8 kHz mono, owned by Asterisk."""
    with tempfile.TemporaryDirectory() as tmp:
        raw = Path(tmp, "raw.wav")
        agentlib.synthesize(text, raw)
        to_asterisk_wav(raw, dst)
    give_to_asterisk(dst)


# --- Minimal FastAGI ---------------------------------------------------------
class Hangup(Exception):
    pass


class AGI:
    def __init__(self, rfile, wfile):
        self.rfile, self.wfile = rfile, wfile
        self.env = {}
        while True:
            line = self._readline()
            if not line:
                break
            key, _, value = line.partition(":")
            self.env[key.strip()] = value.strip()

    def _readline(self) -> str:
        raw = self.rfile.readline()
        if not raw:
            raise Hangup()
        return raw.decode("utf-8", errors="replace").rstrip("\r\n")

    def cmd(self, command: str) -> int:
        """Send one AGI command, return its result=; raise Hangup if the call is gone."""
        self.wfile.write((command + "\n").encode())
        self.wfile.flush()
        while True:
            line = self._readline()
            if line == "HANGUP":          # async notice, the real reply follows
                continue
            if re.match(r"^\d{3} ", line):
                break
        if line.startswith("511"):        # command on a dead channel
            raise Hangup()
        if not line.startswith("200"):
            raise AgentError(f"AGI '{command.split()[0]}' failed: {line}")
        m = re.search(r"result=(-?\d+)", line)
        result = int(m.group(1)) if m else 0
        if result == -1:
            raise Hangup()
        return result

    def play(self, wav: Path) -> None:
        self.cmd(f'STREAM FILE {wav.with_suffix("")} ""')

    def record(self, base: Path) -> None:
        # format wav (8 kHz), "#" ends the turn too, offset 0, stop after SILENCE_S of silence
        self.cmd(f"RECORD FILE {base} wav # {RECORD_MAX_MS} 0 s={SILENCE_S}")


# --- One call ----------------------------------------------------------------
def conversation(agi: AGI) -> None:
    caller = agi.env.get("agi_callerid", "?")
    uid = re.sub(r"[^0-9A-Za-z._-]", "_", agi.env.get("agi_uniqueid", str(time.time())))
    tag = f"[call {uid} from {caller}]"
    workdir = CONV_DIR / uid
    workdir.mkdir(parents=True, exist_ok=True)
    give_to_asterisk(workdir)
    log(f"{tag} started")

    messages = [{"role": "system", "content": conversation_system_prompt()},
                {"role": "assistant", "content": PROMPTS["greeting"]}]
    silent_turns, call_start = 0, time.time()
    try:
        agi.cmd("ANSWER")
        agi.play(PROMPT_DIR / "greeting.wav")
        for turn in range(1, MAX_TURNS + 1):
            t0 = time.time()
            rec = workdir / f"user-{turn}"
            agi.record(rec)
            t_rec = time.time() - t0

            text, t_stt = "", 0.0
            if not is_silent(rec.with_suffix(".wav")):
                t1 = time.time()
                text = transcribe(rec.with_suffix(".wav"))
                t_stt = time.time() - t1
            if not text:
                silent_turns += 1
                log(f"{tag}[turn {turn}] silence ({silent_turns}/{MAX_SILENT_TURNS}) "
                    f"record {t_rec:.1f}s stt {t_stt:.1f}s")
                if silent_turns >= MAX_SILENT_TURNS:
                    agi.play(PROMPT_DIR / "goodbye.wav")
                    log(f"{tag} two silent turns: goodbye")
                    break
                agi.play(PROMPT_DIR / "still_there.wav")
                continue
            silent_turns = 0
            log(f"{tag}[turn {turn}] heard: \"{text}\" (record {t_rec:.1f}s, stt {t_stt:.1f}s)")

            if is_goodbye(text):
                agi.play(PROMPT_DIR / "goodbye.wav")
                log(f"{tag} caller said goodbye")
                break

            t2 = time.time()
            messages.append({"role": "user", "content": text})
            answer = clean_for_speech(agentlib.chat(messages, timeout=LLM_TIMEOUT, max_tokens=100),
                                      max_sentences=2)
            t_llm = time.time() - t2
            if not answer:
                agi.play(PROMPT_DIR / "repeat.wav")
                messages.pop()
                log(f"{tag}[turn {turn}] empty LLM answer ({t_llm:.1f}s): asked to repeat")
                continue
            messages.append({"role": "assistant", "content": answer})
            messages[1:] = messages[1:][-HISTORY_MESSAGES:]

            t3 = time.time()
            reply = workdir / f"agent-{turn}.wav"
            tts_to(answer, reply)
            t_tts = time.time() - t3
            log(f"{tag}[turn {turn}] reply: \"{answer}\" (llm {t_llm:.1f}s, tts {t_tts:.1f}s, "
                f"{check_asterisk_wav(reply):.1f}s audio; silence->reply {t_stt + t_llm + t_tts:.1f}s)")
            agi.play(reply)
        else:
            agi.play(PROMPT_DIR / "goodbye.wav")
            log(f"{tag} max turns reached: goodbye")
        agi.cmd("HANGUP")
    except Hangup:
        log(f"{tag} caller hung up")
    except AgentError as e:
        log(f"{tag} ERROR: {e}")
        try:
            agi.play(PROMPT_DIR / "error.wav")
            agi.cmd("HANGUP")
        except (Hangup, AgentError):
            pass
    finally:
        shutil.rmtree(workdir, ignore_errors=True)
        log(f"{tag} ended after {time.time() - call_start:.0f}s")


class Handler(socketserver.StreamRequestHandler):
    def handle(self):
        try:
            agi = AGI(self.rfile, self.wfile)
        except Hangup:
            return
        if not agi.env.get("agi_network_script", "").startswith("conversation"):
            log(f"unknown AGI script {agi.env.get('agi_network_script')!r}")
            return
        conversation(agi)


class Server(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


def render_prompts() -> None:
    PROMPT_DIR.mkdir(parents=True, exist_ok=True)
    CONV_DIR.mkdir(parents=True, exist_ok=True)
    for d in (WORK, PROMPT_DIR, CONV_DIR):
        give_to_asterisk(d)
    for name, text in PROMPTS.items():
        tts_to(text, PROMPT_DIR / f"{name}.wav")


def warm_up() -> None:
    """Load the models before the first call; download the LLM if needed."""
    t = time.time()
    whisper_model()
    log(f"[agent-server] Whisper '{WHISPER_MODEL}' loaded in {time.time() - t:.1f}s")
    try:
        ensure_model()
        log(f"[agent-server] Ollama model {OLLAMA_MODEL} ready")
    except AgentError as e:
        log(f"[agent-server] WARNING: {e} (calls will fail until Ollama is ready)")


def serve() -> int:
    host, port = AGI_LISTEN.rsplit(":", 1)
    t = time.time()
    render_prompts()
    log(f"[agent-server] Phrases rendered with Piper in {time.time() - t:.1f}s")
    server = Server((host, int(port)), Handler)
    threading.Thread(target=warm_up, daemon=True).start()
    log(f"[agent-server] FastAGI listening on {AGI_LISTEN} (call extension 800)")
    server.serve_forever()
    return 0


# --- Offline tools -----------------------------------------------------------
def phone_audio(text: str, dst: Path) -> None:
    """Simulate the caller: Piper voice resampled to 8 kHz like a phone line."""
    with tempfile.TemporaryDirectory() as tmp:
        raw = Path(tmp, "raw.wav")
        agentlib.synthesize(text, raw)
        to_asterisk_wav(raw, dst)


def selftest() -> int:
    """Build-time check: Piper speech at 8 kHz is transcribed by Whisper."""
    phrase = "Hola, quiero saber qué tiempo va a hacer mañana en Madrid."
    with tempfile.TemporaryDirectory() as tmp:
        wav = Path(tmp, "user.wav")
        phone_audio(phrase, wav)
        t = time.time()
        heard = transcribe(wav)
    words = lambda s: set(re.findall(r"\w+", s.lower()))
    overlap = len(words(phrase) & words(heard)) / len(words(phrase))
    print(f"selftest: Whisper '{WHISPER_MODEL}' heard \"{heard}\" in {time.time() - t:.1f}s "
          f"({overlap:.0%} of the words)")
    return 0 if overlap >= 0.6 else 1


def simulate(phrases: list[str]) -> int:
    """Full turns without a phone: Piper(user) -> 8 kHz -> Whisper -> Ollama -> Piper."""
    try:
        ensure_model()
        messages = [{"role": "system", "content": conversation_system_prompt()},
                    {"role": "assistant", "content": PROMPTS["greeting"]}]
        log(f"agent: {PROMPTS['greeting']}")
        with tempfile.TemporaryDirectory() as tmp:
            for i, phrase in enumerate(phrases, 1):
                wav = Path(tmp, f"user-{i}.wav")
                phone_audio(phrase, wav)
                t1 = time.time(); text = transcribe(wav); t_stt = time.time() - t1
                log(f"[turn {i}] user said \"{phrase}\" -> Whisper heard \"{text}\" (stt {t_stt:.1f}s)")
                if is_goodbye(text):
                    log(f"agent: {PROMPTS['goodbye']}  (goodbye detected)")
                    break
                messages.append({"role": "user", "content": text})
                t2 = time.time()
                answer = clean_for_speech(agentlib.chat(messages, timeout=LLM_TIMEOUT, max_tokens=100), 2)
                t_llm = time.time() - t2
                messages.append({"role": "assistant", "content": answer})
                t3 = time.time(); reply = Path(tmp, f"agent-{i}.wav")
                with tempfile.TemporaryDirectory() as t2dir:
                    raw = Path(t2dir, "raw.wav"); agentlib.synthesize(answer, raw); to_asterisk_wav(raw, reply)
                t_tts = time.time() - t3
                log(f"agent: {answer}  (llm {t_llm:.1f}s, tts {t_tts:.1f}s; "
                    f"silence->reply {t_stt + t_llm + t_tts:.1f}s)")
    except AgentError as e:
        return agentlib.fail(str(e))
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Voice agent v3: FastAGI conversation server")
    parser.add_argument("--selftest", action="store_true", help="check Piper + Whisper and exit")
    parser.add_argument("--simulate", nargs="+", metavar="PHRASE",
                        help="simulate a conversation with these caller phrases (no phone)")
    args = parser.parse_args()
    if args.selftest:
        return selftest()
    if args.simulate:
        return simulate(args.simulate)
    return serve()


if __name__ == "__main__":
    sys.exit(main())
