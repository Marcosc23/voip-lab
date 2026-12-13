#!/usr/bin/env python3
"""voip-lab voice agent v3: turn-based phone conversation over FastAGI.

Asterisk extensions 800 (Spanish) and 801 (Romanian) run
AGI(agi://127.0.0.1:4573/conversation,<es|ro>); extension 802 runs
AGI(agi://127.0.0.1:4573/followup), the follow-up pilot by voice (followup.py:
fixed Romanian script, no LLM in the call, summary saved when it ends). For each
conversation call:

    greeting -> [ RECORD FILE wav16 (stops after 1 s of silence, max 15 s; while the
                  caller has not started talking it is restarted, up to ~8 s)
                  -> faster-whisper (STT, CPU, temperature 0, no fallback)
                  -> Ollama (LLM, with the conversation history) + Piper (TTS),
                     in a worker thread while a short filler phrase plays
                  -> STREAM FILE ]  ... repeat

Latency: the LLM stays loaded in Ollama (keep_alive -1) and is warmed up when the
server starts, Whisper 'base' is the default and answers are capped at a few tokens.

The call ends when the caller says goodbye ("adiós", "hasta luego"...), after two
silent turns in a row, or when the caller hangs up. Every turn is logged with
what Whisper heard, what the LLM answered and how long each step took.

    python agent_server.py                      # run the FastAGI server
    python agent_server.py --selftest           # Piper -> 8 kHz -> Whisper (build check)
    python agent_server.py --simulate "Hola" "¿Qué día es hoy?"   # full turns, no phone
    python agent_server.py --followup CLIENT-01  # follow-up pilot (followup.py), typed answers
"""
import argparse
import array
import functools
import os
import random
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
from agentlib import (AGENT_NAME, OLLAMA_KEEP_ALIVE, OLLAMA_MODEL, WORK, AgentError, check_asterisk_wav, clean_for_speech,
                      conversation_system_prompt, ensure_model, give_to_asterisk, log,
                      to_asterisk_wav)

# followup.py does "from agent_server import ...". When this file runs as a script
# it is "__main__": register it as "agent_server" too, so that import reuses this
# module (one Whisper cache, one set of settings) instead of loading a second copy.
sys.modules.setdefault("agent_server", sys.modules[__name__])

AGI_LISTEN = os.environ.get("AGI_LISTEN", "127.0.0.1:4573")
# Whisper model per language: tiny|base|small. Romanian needs 'small': 'base'
# garbles it on 8 kHz phone audio.
WHISPER_MODEL = os.environ.get("WHISPER_MODEL", "").strip() or "base"
WHISPER_MODEL_RO = os.environ.get("WHISPER_MODEL_RO", "").strip() or "small"
WHISPER_MODELS = {"es": WHISPER_MODEL, "ro": WHISPER_MODEL_RO}
LANGS = ("es", "ro")       # 800 = Spanish, 801 = Romanian (first AGI argument)
WHISPER_DIR = os.environ.get("WHISPER_DIR", "/opt/whisper")
WHISPER_THREADS = int(os.environ.get("WHISPER_THREADS", "0"))     # 0 = all cores
# Beam search: 1 = greedy (fastest). Romanian is harder on phone audio and gains
# accuracy with a beam of 5.
WHISPER_BEAM = {"es": int(os.environ.get("WHISPER_BEAM_SIZE", "1")),
                "ro": int(os.environ.get("WHISPER_BEAM_SIZE_RO", "5"))}
# Initial prompt: a short text in the expected style (language, diacritics,
# punctuation) that steers Whisper. Helps Romanian a lot; not needed for Spanish.
WHISPER_PROMPT = {
    "es": os.environ.get("WHISPER_PROMPT", "").strip() or None,
    "ro": os.environ.get("WHISPER_PROMPT_RO", "").strip()
          or "Bună ziua. Da, sigur, mulțumesc. Ce mai faci? Vorbim în limba română, la telefon.",
}
LLM_TIMEOUT = int(os.environ.get("CONVERSATION_LLM_TIMEOUT", "60"))
# Answers are one or two short sentences (~25-40 Spanish words): a low cap keeps
# generation short; an answer cut by the cap loses its unfinished last sentence.
LLM_MAX_TOKENS = int(os.environ.get("CONVERSATION_MAX_TOKENS", "60"))

# End of turn after this much silence. Asterisk's RECORD FILE only takes whole
# seconds, so 1 is the minimum.
RECORD_SILENCE_S = max(1, int(os.environ.get("RECORD_SILENCE_SECONDS", "1")))
RECORD_MAX_MS = 1000 * int(os.environ.get("RECORD_MAX_SECONDS", "15"))   # longest user turn
# res_agi counts the silence from the start of the recording, so a caller who
# needs more than RECORD_SILENCE_S to start talking would get an empty turn.
# While a recording is only silence it is restarted, up to this many seconds,
# before the turn counts as silent.
SPEECH_WAIT_S = float(os.environ.get("SPEECH_WAIT_SECONDS", "8"))
# Recording format: wav16 = 16 kHz. With a G.722 phone this keeps the wideband
# audio (much better STT, above all for Romanian); with G.711 Asterisk just
# upsamples the 8 kHz audio.
RECORD_FORMAT = "wav16"
FILLER_DELAY_S = 0.3       # no filler if the reply is ready within this time
MAX_SILENT_TURNS = 2       # this many silent turns in a row -> goodbye
MAX_TURNS = 20
# History (user/assistant messages after the system prompt). Ollama reuses the
# cached prompt only while its beginning is unchanged, so the history is trimmed
# in one go (HISTORY_MAX -> HISTORY_KEEP) instead of by one turn every turn:
# trimming each turn made every LLM call re-read the whole history (2.5 s -> 9 s).
HISTORY_MAX = 20
HISTORY_KEEP = 10
SILENCE_RMS = 200          # below this RMS (16-bit) a recording counts as silence

# Fixed phrases per language, rendered once at startup (no LLM latency)
PROMPTS = {
    "es": {
        "greeting": f"Hola, soy {AGENT_NAME}, el asistente de voz del laboratorio. ¿En qué te puedo ayudar?",
        "still_there": "¿Sigues ahí? Te escucho.",
        "goodbye": "Hasta luego, que vaya bien.",
        "repeat": "Perdona, no te he entendido. ¿Me lo repites?",
        "error": "Lo siento, ahora mismo no puedo responder. Inténtalo un poco más tarde. Hasta luego.",
    },
    "ro": {
        "greeting": f"Bună, sunt {AGENT_NAME}, asistentul vocal al laboratorului. Cu ce te pot ajuta?",
        "still_there": "Mai ești acolo? Te ascult.",
        "goodbye": "La revedere, numai bine.",
        "repeat": "Scuze, nu te-am înțeles. Poți să repeți?",
        "error": "Îmi pare rău, acum nu pot să răspund. Încearcă puțin mai târziu. La revedere.",
    },
}
# Played while the LLM thinks, so the caller hears something right away.
FILLERS = {
    "es": ["Mmm, déjame ver.", "Vale, un segundo.", "A ver...", "Mmm, vale."],
    "ro": ["Hmm, stai puțin.", "Bine, o secundă.", "Ia să vedem...", "Hmm, bine."],
}
# The LLM asking the caller to repeat. Such answers are not kept in the history:
# a few of them in a row made the model answer everything with "nu am înțeles".
# Matched on lowercase text without accents/diacritics.
REPEAT_RE = {
    "es": re.compile(r"\b(no (te )?(he|lo he) entendido|no te entiendo|no te he oido|"
                     r"me lo (puedes )?repetir|(puedes|podrias) repetir|repitelo)\b"),
    "ro": re.compile(r"\b(nu (te-)?am inteles|nu inteleg|nu te-am auzit|"
                     r"(poti|ai putea) (sa )?(il |o )?repeti|repeta,? te rog)\b"),
}
# Matched on lowercase text without accents/diacritics
GOODBYE_RE = {
    "es": re.compile(r"\b(adios|hasta luego|hasta pronto|hasta manana|hasta otra|chao|chau|"
                     r"nos vemos|cuelga|puedes colgar|eso es todo|bye|buenas noches)\b"),
    "ro": re.compile(r"\b(la revedere|pa|pa pa|ciao|o zi buna|noapte buna|asta e tot|"
                     r"asta a fost tot|poti sa inchizi|inchide|bye)\b"),
}

PROMPT_DIR = WORK / "prompts"
CONV_DIR = WORK / "conv"
FOLLOWUP_LANG = "ro"       # extension 802: the follow-up script is only in Romanian
FOLLOWUP_MAX_TURNS = 15    # safety net: the script itself ends in fewer turns


# --- Speech to text ----------------------------------------------------------
@functools.lru_cache(maxsize=2)
def whisper_model(name: str = WHISPER_MODEL):
    from faster_whisper import WhisperModel

    return WhisperModel(name, device="cpu", compute_type="int8",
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
        ["sox", "-t", "wav", str(wav_path), "-t", "raw", "-r", "16000", "-c", "1", "-b", "16",
         "-e", "signed-integer", "-L", "-"],
        check=True, capture_output=True).stdout
    return np.frombuffer(raw, dtype="<i2").astype(np.float32) / 32768.0


def transcribe(wav_path: Path, lang: str = "es") -> str:
    """STT on CPU with VAD (drops pure noise).

    temperature 0 with no fallback: by default Whisper re-decodes a segment at
    temperatures 0.2...1.0 when the text looks repetitive (compression ratio),
    and repetitive speech such as "Nu, nu, nu..." triggered up to 15 s of
    retries. A token cap proportional to the audio length also stops runaway
    repetition loops."""
    audio = load_audio_16k(wav_path)
    seconds = len(audio) / 16000
    with _whisper_lock:
        segments, _ = whisper_model(WHISPER_MODELS[lang]).transcribe(
            audio, language=lang, beam_size=WHISPER_BEAM[lang],
            temperature=0.0, initial_prompt=WHISPER_PROMPT[lang],
            without_timestamps=True, max_new_tokens=min(220, int(seconds * 10) + 20),
            vad_filter=True, condition_on_previous_text=False)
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


def plain_text(text: str) -> str:
    """Lowercase, without accents/diacritics."""
    plain = unicodedata.normalize("NFD", text.lower())
    return "".join(c for c in plain if unicodedata.category(c) != "Mn")


def is_goodbye(text: str, lang: str = "es") -> bool:
    return bool(GOODBYE_RE[lang].search(plain_text(text)))


def asks_to_repeat(text: str, lang: str = "es") -> bool:
    return bool(REPEAT_RE[lang].search(plain_text(text)))


def trim_history(messages: list[dict]) -> None:
    """Keep the system prompt; cut the history in one go when it grows too long."""
    if len(messages) - 1 > HISTORY_MAX:
        messages[1:] = messages[1:][-HISTORY_KEEP:]


def tts_to(text: str, dst: Path, lang: str = "es") -> None:
    """Piper (voice of the language) -> WAV 8 kHz mono, owned by Asterisk."""
    with tempfile.TemporaryDirectory() as tmp:
        raw = Path(tmp, "raw.wav")
        agentlib.synthesize(text, raw, lang)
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

    def get_variable(self, name: str) -> str:
        """GET VARIABLE: '200 result=1 (value)' -> 'value' ('' if not set)."""
        self.wfile.write(f"GET VARIABLE {name}\n".encode())
        self.wfile.flush()
        line = self._readline()
        while line == "HANGUP":
            line = self._readline()
        if line.startswith("511"):
            raise Hangup()
        m = re.search(r"result=1 \((.*)\)", line)
        return m.group(1).strip("()") if m else ""

    def record(self, base: Path) -> Path:
        # "#" ends the turn too, offset 0, stop after N s of silence (counted from the start)
        self.cmd(f"RECORD FILE {base} {RECORD_FORMAT} # {RECORD_MAX_MS} 0 s={RECORD_SILENCE_S}")
        return base.with_suffix("." + RECORD_FORMAT)

    def listen(self, base: Path) -> tuple[Path | None, int]:
        """Record one caller turn. While the caller has not started talking, each
        recording ends after RECORD_SILENCE_S of pure silence: restart it (without
        counting it as a silent turn) for up to SPEECH_WAIT_S. Returns the recording
        with speech (None if the caller stayed silent) and how many were made."""
        start, part = time.time(), 0
        while True:
            part += 1
            wav = self.record(base.with_name(f"{base.name}-{part}"))
            if not is_silent(wav):
                return wav, part
            if time.time() - start >= SPEECH_WAIT_S:
                return None, part


# --- LLM + TTS of one turn (runs while the filler plays) ---------------------
def llm_reply(messages: list[dict]) -> str:
    return clean_for_speech(agentlib.chat(messages, timeout=LLM_TIMEOUT, max_tokens=LLM_MAX_TOKENS),
                            max_sentences=2)


class ReplyWorker(threading.Thread):
    """Ollama answer + Piper rendering in the background; result in .answer/.error."""

    def __init__(self, messages: list[dict], dst: Path, lang: str):
        super().__init__(daemon=True)
        self.messages, self.dst, self.lang = list(messages), dst, lang
        self.answer, self.error = "", None
        self.t_llm = self.t_tts = 0.0

    def run(self):
        try:
            t = time.time()
            self.answer = llm_reply(self.messages)
            self.t_llm = time.time() - t
            if self.answer:
                t = time.time()
                tts_to(self.answer, self.dst, self.lang)
                self.t_tts = time.time() - t
        except Exception as e:  # noqa: BLE001 - reported by the call thread
            self.error = e


_last_filler = threading.local()


def pick_filler(lang: str) -> Path:
    """A random filler, not the same as the previous one in this call."""
    choices = [i for i in range(len(FILLERS[lang])) if i != getattr(_last_filler, "i", None)]
    _last_filler.i = random.choice(choices)
    return PROMPT_DIR / lang / f"filler-{_last_filler.i}.wav"


# --- One call ----------------------------------------------------------------
def conversation(agi: AGI) -> None:
    caller = agi.env.get("agi_callerid", "?")
    uid = re.sub(r"[^0-9A-Za-z._-]", "_", agi.env.get("agi_uniqueid", str(time.time())))
    lang = agi.env.get("agi_arg_1", "es")
    lang = lang if lang in LANGS else "es"
    tag = f"[call {uid} from {caller}, {lang}]"
    prompts = PROMPT_DIR / lang
    workdir = CONV_DIR / uid
    workdir.mkdir(parents=True, exist_ok=True)
    give_to_asterisk(workdir)
    log(f"{tag} started")

    messages = [{"role": "system", "content": conversation_system_prompt(lang)},
                {"role": "assistant", "content": PROMPTS[lang]["greeting"]}]
    silent_turns, call_start, worker = 0, time.time(), None
    try:
        agi.cmd("ANSWER")
        # g722 = wideband (good for Whisper); ulaw/alaw = 8 kHz phone audio
        log(f"{tag} codec {agi.get_variable('CHANNEL(audionativeformat)') or '?'}")
        agi.play(prompts / "greeting.wav")
        for turn in range(1, MAX_TURNS + 1):
            t0 = time.time()
            rec, parts = agi.listen(workdir / f"user-{turn}")
            t_rec = time.time() - t0

            text, t_stt = "", 0.0
            if rec is not None:
                t1 = time.time()
                text = transcribe(rec, lang)
                t_stt = time.time() - t1
            if not text:
                silent_turns += 1
                log(f"{tag}[turn {turn}] silence ({silent_turns}/{MAX_SILENT_TURNS}) "
                    f"record {t_rec:.1f}s in {parts} part(s), stt {t_stt:.1f}s")
                if silent_turns >= MAX_SILENT_TURNS:
                    agi.play(prompts / "goodbye.wav")
                    log(f"{tag} two silent turns: goodbye")
                    break
                agi.play(prompts / "still_there.wav")
                continue
            silent_turns = 0
            log(f"{tag}[turn {turn}] heard: \"{text}\" (record {t_rec:.1f}s in {parts} part(s), stt {t_stt:.1f}s)")

            if is_goodbye(text, lang):
                agi.play(prompts / "goodbye.wav")
                log(f"{tag} caller said goodbye")
                break

            # LLM + TTS in the background; meanwhile a filler phrase covers the wait
            t2 = time.time()
            messages.append({"role": "user", "content": text})
            reply = workdir / f"agent-{turn}.wav"
            worker = ReplyWorker(messages, reply, lang)
            worker.start()
            t_filler = 0.0
            worker.join(FILLER_DELAY_S)
            if worker.is_alive():
                t = time.time()
                agi.play(pick_filler(lang))
                t_filler = time.time() - t
            t = time.time()
            worker.join()
            t_wait = time.time() - t
            t_ready = time.time() - t2
            if worker.error:
                raise worker.error
            answer = worker.answer
            if not answer:
                agi.play(prompts / "repeat.wav")
                messages.pop()
                log(f"{tag}[turn {turn}] empty LLM answer ({worker.t_llm:.1f}s): asked to repeat")
                continue
            if asks_to_repeat(answer, lang):
                messages.pop()    # forget this exchange: see REPEAT_RE
                log(f"{tag}[turn {turn}] (the LLM asked to repeat: not kept in the history)")
            else:
                messages.append({"role": "assistant", "content": answer})
                trim_history(messages)
            log(f"{tag}[turn {turn}] reply: \"{answer}\" (llm {worker.t_llm:.1f}s, "
                f"tts {worker.t_tts:.1f}s, {check_asterisk_wav(reply):.1f}s audio; "
                f"filler {t_filler:.1f}s + wait {t_wait:.1f}s; "
                f"silence->filler {t_stt:.1f}s, silence->reply {t_stt + t_ready:.1f}s)")
            agi.play(reply)
        else:
            agi.play(prompts / "goodbye.wav")
            log(f"{tag} max turns reached: goodbye")
        agi.cmd("HANGUP")
    except Hangup:
        log(f"{tag} caller hung up")
    except AgentError as e:
        log(f"{tag} ERROR: {e}")
        try:
            agi.play(prompts / "error.wav")
            agi.cmd("HANGUP")
        except (Hangup, AgentError):
            pass
    finally:
        if worker is not None and worker.is_alive():   # hung up during the filler
            worker.join(LLM_TIMEOUT + 10)
        shutil.rmtree(workdir, ignore_errors=True)
        log(f"{tag} ended after {time.time() - call_start:.0f}s")


# --- Follow-up pilot by voice (extension 802) ---------------------------------
_followup_prompts: dict = {"owner": None, "files": {}}
_followup_lock = threading.Lock()


def followup_prompts() -> dict[str, Path]:
    """Every fixed line of the follow-up script, rendered once with Piper:
    {text of the line: WAV}. The lines never change during a call (only the
    distributor's name goes in them), so no Piper runs while the client waits.
    Raises AgentError if FOLLOWUP_OWNER_NAME is missing or the placeholder."""
    import followup

    full, first = followup.owner_names()
    with _followup_lock:
        if _followup_prompts["owner"] != full:
            d = PROMPT_DIR / "followup"
            d.mkdir(parents=True, exist_ok=True)
            give_to_asterisk(d)
            files = {}
            for key, template in followup.SCRIPT.items():
                wav = d / f"{key}.wav"
                tts_to(template.format(full=full, first=first), wav, FOLLOWUP_LANG)
                files[template.format(full=full, first=first)] = wav
            _followup_prompts.update(owner=full, files=files)
        return dict(_followup_prompts["files"])


def followup_call(agi: AGI) -> None:
    """Extension 802: the follow-up script (followup.FollowUp) driven by voice.
    The client is identified by the caller ID (1001/1002 in the lab). Whatever
    happens (completed, declined, silence, hang-up, error), the summary of what
    was said is saved in followup.FOLLOWUP_DIR when the call ends."""
    import followup

    caller = re.sub(r"[^0-9A-Za-z._+-]", "", agi.env.get("agi_callerid", "")) or "unknown"
    uid = re.sub(r"[^0-9A-Za-z._-]", "_", agi.env.get("agi_uniqueid", str(time.time())))
    tag = f"[followup {uid} from {caller}]"
    workdir = CONV_DIR / uid
    call, call_start = None, time.time()
    log(f"{tag} started")
    try:
        try:
            prompts = followup_prompts()      # checks FOLLOWUP_OWNER_NAME first
            call = followup.FollowUp(caller)
        except AgentError as e:
            # Missing/placeholder name: nothing is said with a wrong name, the
            # caller hears the generic error and the call ends. 800/801 go on.
            log(f"{tag} ERROR: extension 802 cannot run: {e}")
            call = None
            agi.play(PROMPT_DIR / FOLLOWUP_LANG / "error.wav")
            agi.cmd("HANGUP")
            return
        workdir.mkdir(parents=True, exist_ok=True)
        give_to_asterisk(workdir)

        def say(lines: list[str]) -> None:
            for line in lines:
                wav = prompts.get(line)
                if wav is None:       # not expected: every line is a SCRIPT phrase
                    wav = workdir / f"line-{len(list(workdir.glob('line-*')))}.wav"
                    tts_to(line, wav, FOLLOWUP_LANG)
                log(f"{tag} agent: {line}")
                agi.play(wav)

        agi.cmd("ANSWER")
        log(f"{tag} codec {agi.get_variable('CHANNEL(audionativeformat)') or '?'}")
        say(call.start())
        for turn in range(1, FOLLOWUP_MAX_TURNS + 1):
            if call.done:
                break
            t0 = time.time()
            rec, parts = agi.listen(workdir / f"client-{turn}")
            t_rec = time.time() - t0
            text, t_stt = "", 0.0
            if rec is not None:
                t1 = time.time()
                text = transcribe(rec, FOLLOWUP_LANG)
                t_stt = time.time() - t1
            log(f"{tag}[turn {turn}] heard: \"{text}\" (record {t_rec:.1f}s in {parts} part(s), "
                f"stt {t_stt:.1f}s)" if text else
                f"{tag}[turn {turn}] silence (record {t_rec:.1f}s in {parts} part(s), stt {t_stt:.1f}s)")
            say(call.hear(text))
        if not call.done:
            log(f"{tag} too many turns: ending the call")
            call.hang_up()
        agi.cmd("HANGUP")
    except Hangup:
        log(f"{tag} caller hung up")
    except Exception as e:  # noqa: BLE001 - keep the server up, save what was said
        log(f"{tag} ERROR: {type(e).__name__}: {e}")
        try:
            agi.play(PROMPT_DIR / FOLLOWUP_LANG / "error.wav")
            agi.cmd("HANGUP")
        except (Hangup, AgentError, OSError):
            pass
    finally:
        shutil.rmtree(workdir, ignore_errors=True)
        if call is not None:
            if not call.done:
                call.hang_up()          # outcome "hung_up": partial summary
            try:
                res = followup.summarize(call)
                path = followup.save(res)
                log(f"{tag} outcome {res['outcome']}, summary ({res['summary_source']}) saved to {path}")
            except Exception as e:  # noqa: BLE001
                log(f"{tag} ERROR: could not save the summary: {type(e).__name__}: {e}")
        log(f"{tag} ended after {time.time() - call_start:.0f}s")


class Handler(socketserver.StreamRequestHandler):
    def handle(self):
        try:
            agi = AGI(self.rfile, self.wfile)
        except Hangup:
            return
        script = agi.env.get("agi_network_script", "")
        if script.startswith("conversation"):
            conversation(agi)
        elif script.startswith("followup"):
            followup_call(agi)
        else:
            log(f"unknown AGI script {script!r}")


class Server(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


def render_prompts() -> None:
    PROMPT_DIR.mkdir(parents=True, exist_ok=True)
    CONV_DIR.mkdir(parents=True, exist_ok=True)
    for d in (WORK, PROMPT_DIR, CONV_DIR):
        give_to_asterisk(d)
    for lang in LANGS:
        d = PROMPT_DIR / lang
        d.mkdir(exist_ok=True)
        give_to_asterisk(d)
        for name, text in PROMPTS[lang].items():
            tts_to(text, d / f"{name}.wav", lang)
        for i, text in enumerate(FILLERS[lang]):
            tts_to(text, d / f"filler-{i}.wav", lang)


def warm_up() -> None:
    """Before the first call: load Whisper (+ its VAD), download the LLM if needed
    and load it into Ollama's RAM, where keep_alive keeps it. Without this the
    first turn of the first call pays ~10 s of model loading."""
    for lang in LANGS:
        t = time.time()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                wav = Path(tmp, "warm.wav")
                phone_audio(PROMPTS[lang]["still_there"], wav, lang)
                transcribe(wav, lang)
            log(f"[agent-server] Whisper '{WHISPER_MODELS[lang]}' ({lang}) loaded and warmed up "
                f"in {time.time() - t:.1f}s")
        except Exception as e:  # noqa: BLE001
            log(f"[agent-server] WARNING: Whisper '{WHISPER_MODELS[lang]}' ({lang}) failed to load "
                f"({e}). If you changed WHISPER_MODEL or WHISPER_MODEL_RO, rebuild the image: "
                "docker compose build agent-server")
    try:
        ensure_model()
        t = time.time()
        # Same system prompt as a real call: Ollama also caches its tokens
        agentlib.chat([{"role": "system", "content": conversation_system_prompt("es")},
                       {"role": "assistant", "content": PROMPTS["es"]["greeting"]},
                       {"role": "user", "content": "Hola"}],
                      timeout=max(LLM_TIMEOUT, 300), max_tokens=1)
        log(f"[agent-server] Ollama model {OLLAMA_MODEL} loaded in {time.time() - t:.1f}s "
            f"(keep_alive {OLLAMA_KEEP_ALIVE}: it stays in RAM)")
    except AgentError as e:
        log(f"[agent-server] WARNING: {e} (calls will fail until Ollama is ready)")


def serve() -> int:
    host, port = AGI_LISTEN.rsplit(":", 1)
    t = time.time()
    render_prompts()
    log(f"[agent-server] {AGENT_NAME}: phrases rendered with Piper in {time.time() - t:.1f}s "
        f"(Whisper es={WHISPER_MODEL} ro={WHISPER_MODEL_RO}, LLM {OLLAMA_MODEL}, end of turn after "
        f"{RECORD_SILENCE_S}s of silence, waits up to {SPEECH_WAIT_S:.0f}s for the caller to start)")
    try:
        t = time.time()
        followup_prompts()
        log(f"[agent-server] follow-up pilot (802): script rendered with Piper in {time.time() - t:.1f}s")
    except Exception as e:  # noqa: BLE001 - never stop 800/801 because of the pilot
        log(f"[agent-server] WARNING: extension 802 (follow-up pilot) will refuse calls: {e}")
    server = Server((host, int(port)), Handler)
    threading.Thread(target=warm_up, daemon=True).start()
    log(f"[agent-server] FastAGI listening on {AGI_LISTEN} (call 800 Spanish, 801 Romanian, "
        "802 follow-up pilot)")
    server.serve_forever()
    return 0


# --- Offline tools -----------------------------------------------------------
def phone_audio(text: str, dst: Path, lang: str = "es") -> None:
    """Simulate the caller: Piper voice resampled to 8 kHz like a phone line."""
    with tempfile.TemporaryDirectory() as tmp:
        raw = Path(tmp, "raw.wav")
        agentlib.synthesize(text, raw, lang)
        to_asterisk_wav(raw, dst)


SELFTEST_PHRASES = {
    "es": "Hola, quiero saber qué tiempo va a hacer mañana en Madrid.",
    "ro": "Bună ziua, ce vreme va fi mâine la București?",
}


def selftest() -> int:
    """Build-time check: Piper speech at 8 kHz is understood by Whisper, per language."""
    words = lambda s: set(re.findall(r"\w+", s.lower()))
    ok = True
    for lang in LANGS:
        phrase = SELFTEST_PHRASES[lang]
        with tempfile.TemporaryDirectory() as tmp:
            wav = Path(tmp, "user.wav")
            phone_audio(phrase, wav, lang)
            t = time.time()
            heard = transcribe(wav, lang)
        overlap = len(words(phrase) & words(heard)) / len(words(phrase))
        print(f"selftest {lang}: Whisper '{WHISPER_MODELS[lang]}' heard \"{heard}\" in "
              f"{time.time() - t:.1f}s ({overlap:.0%} of the words)")
        ok = ok and overlap >= 0.6
    return 0 if ok else 1


def simulate(phrases: list[str], lang: str = "es") -> int:
    """Full turns without a phone: Piper(user) -> 8 kHz -> Whisper -> Ollama -> Piper."""
    try:
        ensure_model()
        messages = [{"role": "system", "content": conversation_system_prompt(lang)},
                    {"role": "assistant", "content": PROMPTS[lang]["greeting"]}]
        log(f"agent: {PROMPTS[lang]['greeting']}")
        with tempfile.TemporaryDirectory() as tmp:
            for i, phrase in enumerate(phrases, 1):
                wav = Path(tmp, f"user-{i}.wav")
                phone_audio(phrase, wav, lang)
                t1 = time.time(); text = transcribe(wav, lang); t_stt = time.time() - t1
                log(f"[turn {i}] user said \"{phrase}\" -> Whisper heard \"{text}\" (stt {t_stt:.1f}s)")
                if is_goodbye(text, lang):
                    log(f"agent: {PROMPTS[lang]['goodbye']}  (goodbye detected)")
                    break
                messages.append({"role": "user", "content": text})
                t2 = time.time()
                answer = llm_reply(messages)
                t_llm = time.time() - t2
                if asks_to_repeat(answer, lang):
                    messages.pop()
                else:
                    messages.append({"role": "assistant", "content": answer})
                    trim_history(messages)
                t3 = time.time()
                phone_audio(answer, Path(tmp, f"agent-{i}.wav"), lang)
                t_tts = time.time() - t3
                log(f"agent: {answer}  (llm {t_llm:.1f}s, tts {t_tts:.1f}s; "
                    f"silence->reply {t_stt + t_llm + t_tts:.1f}s)")
    except AgentError as e:
        return agentlib.fail(str(e))
    return 0


def simulate_followup(client: str, answers: list[str] | None, owner: str | None,
                      use_llm: bool) -> int:
    """Follow-up pilot by text (no phone, no audio): the agent's lines are printed,
    the client's answers are typed (or given with --answers). At the end the
    summary is printed and saved in the private folder (followup.FOLLOWUP_DIR)."""
    import followup  # imports this module: keep it out of the FastAGI server's start-up

    try:
        call = followup.FollowUp(client, owner)
        if use_llm:
            try:
                ensure_model()
            except AgentError as e:
                log(f"[followup] LLM not available ({e}): rule-based summary only")
                use_llm = False
        pending = list(answers) if answers is not None else None
        for line in call.start():
            print(f"agent: {line}", flush=True)
        while not call.done:
            if pending is not None:
                if not pending:
                    call.hang_up()
                    break
                text = pending.pop(0)
                print(f"client> {text}", flush=True)
            else:
                try:
                    text = input("client> ")
                except EOFError:          # Ctrl-D = the client hangs up
                    print()
                    call.hang_up()
                    break
                if not sys.stdin.isatty():     # answers piped in: show them
                    print(text, flush=True)
            for line in call.hear(text):
                print(f"agent: {line}", flush=True)
        res = followup.summarize(call, use_llm=use_llm)
        path = followup.save(res)
    except AgentError as e:
        return agentlib.fail(str(e))
    print("\n" + followup.render(res))
    print(f"[followup] summary saved to {path} (and {path.with_suffix('.json').name})")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Voice agent v3: FastAGI conversation server")
    parser.add_argument("--selftest", action="store_true", help="check Piper + Whisper and exit")
    parser.add_argument("--simulate", nargs="+", metavar="PHRASE",
                        help="simulate a conversation with these caller phrases (no phone)")
    parser.add_argument("--lang", choices=LANGS, default="es",
                        help="language of --simulate: es (extension 800) or ro (801)")
    parser.add_argument("--followup", metavar="CLIENT",
                        help="follow-up pilot by text (Romanian script): CLIENT is a name or an id "
                             "for the summary; type the client's answers")
    parser.add_argument("--answers", nargs="+", metavar="ANSWER",
                        help="with --followup: the client's answers instead of typing them")
    parser.add_argument("--owner", help="with --followup: the distributor's name "
                                        "(default: FOLLOWUP_OWNER_NAME)")
    parser.add_argument("--no-llm", action="store_true",
                        help="with --followup: rule-based summary only (no Ollama)")
    args = parser.parse_args()
    if args.followup is not None:
        return simulate_followup(args.followup, args.answers, args.owner, not args.no_llm)
    if args.selftest:
        return selftest()
    if args.simulate:
        return simulate(args.simulate, args.lang)
    return serve()


if __name__ == "__main__":
    sys.exit(main())
