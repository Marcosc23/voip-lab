"""Shared code of the voip-lab voice agent (call_me.py v1/v2, agent_server.py v3).

Everything is local and free: Piper (TTS), Ollama (LLM), faster-whisper (STT).
"""
import datetime
import functools
import json
import os
import re
import socket
import subprocess
import sys
import urllib.error
import urllib.request
import wave
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

# --- Asterisk spool shared with the asterisk container -----------------------
SPOOL = Path(os.environ.get("ASTERISK_SPOOL", "/var/spool/asterisk"))
OUTGOING = SPOOL / "outgoing"          # Asterisk picks up call files here
DONE = SPOOL / "outgoing_done"         # ...and archives them here with "Status:"
WORK = SPOOL / "agent"                 # our sounds, recordings and staging area

# --- Piper TTS ---------------------------------------------------------------
VOICE_DIR = Path(os.environ.get("PIPER_DATA_DIR", "/opt/piper-voices"))
VOICE = os.environ.get("PIPER_VOICE", "es_ES-davefx-medium")            # Spanish
VOICE_RO = os.environ.get("PIPER_VOICE_RO", "ro_RO-mihai-medium")       # Romanian (v3, 801)
VOICES = {"es": VOICE, "ro": VOICE_RO}

# --- Ollama LLM --------------------------------------------------------------
OLLAMA_URL = os.environ.get("OLLAMA_URL", "http://ollama:11434").rstrip("/")
OLLAMA_MODEL = os.environ.get("OLLAMA_MODEL", "gemma3:4b")
OLLAMA_TIMEOUT = int(os.environ.get("OLLAMA_TIMEOUT", "120"))  # seconds per answer
# How long Ollama keeps the model in RAM after a request: -1 = forever (no reload
# on the next call), or a duration such as "30m". Loading gemma3:4b costs ~10 s.
_keep_alive = os.environ.get("OLLAMA_KEEP_ALIVE", "-1").strip()
OLLAMA_KEEP_ALIVE = int(_keep_alive) if re.fullmatch(r"-?\d+", _keep_alive) else _keep_alive

# --- Voice agent persona (v3) -------------------------------------------------
AGENT_NAME = os.environ.get("AGENT_NAME", "").strip() or "Nora"

DAYS = ["lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo"]
MONTHS = ["enero", "febrero", "marzo", "abril", "mayo", "junio", "julio", "agosto",
          "septiembre", "octubre", "noviembre", "diciembre"]
DAYS_RO = ["luni", "marți", "miercuri", "joi", "vineri", "sâmbătă", "duminică"]
MONTHS_RO = ["ianuarie", "februarie", "martie", "aprilie", "mai", "iunie", "iulie", "august",
             "septembrie", "octombrie", "noiembrie", "decembrie"]


class AgentError(Exception):
    """An error with a message meant for the user."""


def log(msg: str) -> None:
    """One write per line, so lines from concurrent calls do not mix."""
    sys.stdout.write(msg + "\n")
    sys.stdout.flush()


# --- Date and time (TZ from .env) -------------------------------------------
def now() -> datetime.datetime:
    try:
        return datetime.datetime.now(ZoneInfo(os.environ.get("TZ") or "UTC"))
    except ZoneInfoNotFoundError:
        return datetime.datetime.now(datetime.timezone.utc)


def date_context(lang: str = "es") -> str:
    """'Ahora es viernes, 11 de diciembre de 2026, y son las 15:42 (zona horaria Europe/Madrid).'"""
    t, tz = now(), os.environ.get("TZ") or "UTC"
    if lang == "ro":
        return (f"Acum este {DAYS_RO[t.weekday()]}, {t.day} {MONTHS_RO[t.month - 1]} {t.year}, "
                f"iar ora este {t:%H:%M} (fusul orar {tz}).")
    return (f"Ahora es {DAYS[t.weekday()]}, {t.day} de {MONTHS[t.month - 1]} de {t.year}, "
            f"y son las {t:%H:%M} (zona horaria {tz}).")


COMMON_RULES = """- Responde siempre en español de España, aunque te hablen en otro idioma.
- Tono natural y cercano, como una persona que habla por teléfono.
- Solo texto plano: sin emojis, sin markdown, sin listas, sin asteriscos, sin comillas y sin títulos.
- Escribe números y horas como se dicen en voz alta, por ejemplo las cinco y cuarto en lugar de 17:15.
- Usa la fecha y la hora actuales (te las doy aquí) cuando importen: no digas que empieza la semana si no es lunes, ni buenos días si es de noche."""


def message_system_prompt() -> str:
    """v2: write one message to be read in a call."""
    return f"""Eres un asistente que escribe mensajes que se leerán en voz alta en una llamada telefónica.
{date_context()}
Reglas obligatorias:
{COMMON_RULES}
- Como máximo tres frases cortas, en total menos de 60 palabras.
- Devuelve solo el mensaje que se va a leer, sin explicaciones ni comentarios."""


def conversation_system_prompt(lang: str = "es") -> str:
    """v3: phone conversation, turn by turn, in Spanish (800) or Romanian (801).
    Each language has its own prompt: a Spanish prompt makes the model drift into
    Spanish even when asked to answer in Romanian."""
    if lang == "ro":
        return f"""Te numești {AGENT_NAME} și ești asistentul vocal al laboratorului; vorbești la telefon cu o persoană.
Ce spune persoana ajunge transcris automat și poate conține greșeli de transcriere: ghicește ce a vrut să spună și răspunde. Cere-i să repete doar dacă nu se înțelege absolut nimic.
Reguli obligatorii:
- Răspunde mereu în limba română, cu diacritice, chiar dacă ți se vorbește în altă limbă.
- Ton natural și apropiat, ca o persoană care vorbește la telefon.
- Doar text simplu: fără emoji, fără markdown, fără liste, fără asteriscuri, fără ghilimele și fără titluri.
- Scrie numerele și orele așa cum se spun cu voce tare, de exemplu cinci și un sfert în loc de 17:15.
- Folosește data și ora curentă (ți le dau aici) când contează: nu spune bună dimineața dacă e seară.
- Răspunsuri foarte scurte: una sau două propoziții, ca într-o conversație reală.
- Dacă te întreabă cine ești, spune că ești {AGENT_NAME}, asistentul vocal al laboratorului; nu spune că ești un model de limbaj.
- Dacă persoana îți spune ceva nou (de exemplu cine este cineva), acceptă informația, ține minte și confirmă scurt.
- Nu inventa fapte despre persoane, locuri sau proiecte pe care nu le cunoști: spune simplu că nu știi și întreabă.
{date_context("ro")}"""
    # The date goes last: the rest of the prompt never changes, so Ollama can reuse
    # it from its cache (filled by the warm-up at start) instead of re-reading it.
    return f"""Te llamas {AGENT_NAME} y eres el asistente de voz del laboratorio; hablas con una persona por teléfono.
Lo que dice la persona llega transcrito automáticamente y puede tener errores de transcripción: adivina qué quería decir y responde. Pide que lo repita solo si no se entiende nada en absoluto.
Reglas obligatorias:
{COMMON_RULES}
- Respuestas muy cortas: una o dos frases, como en una conversación real.
- Si te preguntan quién eres, di que eres {AGENT_NAME}, el asistente de voz del laboratorio; no digas que eres un modelo de lenguaje.
- Si la persona te cuenta algo nuevo (por ejemplo quién es alguien), acéptalo, recuérdalo y confírmalo en pocas palabras.
- No inventes datos sobre personas, lugares o proyectos que no conoces: di simplemente que no lo sabes y pregunta.
{date_context()}"""


# --- Ollama ------------------------------------------------------------------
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
    log(f"[agent] First use: downloading model {OLLAMA_MODEL} into Ollama (only once)...")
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
                        log(f"[agent]   {msg.get('status', 'downloading')}: {pct}% of {total / 1e9:.1f} GB")
                        last_pct = pct
                if msg.get("status") == "success":
                    log("[agent] Model downloaded.")
                    return
    except (TimeoutError, socket.timeout):
        raise AgentError(f"download of {OLLAMA_MODEL} stalled for 5 minutes") from None
    raise AgentError(f"download of {OLLAMA_MODEL} ended without success")


def chat(messages: list[dict], timeout: int = OLLAMA_TIMEOUT, max_tokens: int = 150,
         json_format: bool = False) -> str:
    """One /api/chat request; returns the answer text.

    max_tokens (num_predict) caps the generation time. If the answer is cut by
    that cap, the unfinished last sentence is dropped so the TTS never stops
    mid-sentence. json_format asks Ollama for a JSON answer (not spoken)."""
    payload = {
        "model": OLLAMA_MODEL,
        "messages": messages,
        "stream": False,
        "keep_alive": OLLAMA_KEEP_ALIVE,
        "options": {"temperature": 0.7, "num_predict": max_tokens, "num_ctx": 2048},
    }
    if json_format:
        payload["format"] = "json"
        payload["options"]["temperature"] = 0.0
    try:
        with ollama_request("/api/chat", payload, timeout=timeout) as resp:
            body = json.load(resp)
            text = body.get("message", {}).get("content", "")
            if body.get("done_reason") == "length" and not json_format:
                text = drop_unfinished_sentence(text)
            return text
    except (TimeoutError, socket.timeout):
        raise AgentError(f"Ollama did not answer within {timeout} s. On CPU the first "
                         "request also loads the model into RAM; try again or raise "
                         "OLLAMA_TIMEOUT (e.g. -e OLLAMA_TIMEOUT=300).") from None


def drop_unfinished_sentence(text: str) -> str:
    """'Hola. Mañana hará sol y' -> 'Hola.' (keeps the text if no sentence ended)."""
    ends = [m.end() for m in re.finditer(r"[.!?…](?=\s|$)", text.strip())]
    return text.strip()[:ends[-1]] if ends else text


def clean_for_speech(text: str, max_sentences: int = 3) -> str:
    """Safety net for the TTS: plain text, no emojis/markdown, at most N sentences."""
    text = re.sub(r"[\U0001F000-\U0001FAFF☀-➿️‍]", "", text)  # emojis
    text = re.sub(r"(?m)^\s*(?:[-*+•]|\d+[.)])\s+", "", text)                     # list markers
    text = re.sub(r"[*_#`~>|\[\]]", "", text)                                       # markdown
    text = text.replace('"', "").replace("“", "").replace("”", "").replace("«", "").replace("»", "")
    text = re.sub(r"\s+", " ", text).strip()
    sentences = re.split(r"(?<=[.!?…])\s+", text)
    return " ".join(sentences[:max_sentences]).strip()


# --- Piper TTS + conversion for Asterisk ------------------------------------
@functools.lru_cache(maxsize=4)
def piper_voice(name: str = VOICE):
    """Load each voice once per process (about a second)."""
    from piper import PiperVoice

    model = VOICE_DIR / f"{name}.onnx"
    if not model.exists():
        raise AgentError(f"Piper voice not found: {model}")
    return PiperVoice.load(model)


def synthesize(text: str, out_wav: Path, lang: str = "es") -> None:
    """Text -> WAV with Piper (22.05 kHz for 'medium' voices), voice of the language."""
    with wave.open(str(out_wav), "wb") as wav_file:
        piper_voice(VOICES[lang]).synthesize_wav(text, wav_file)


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
            raise AgentError(f"Unexpected WAV format in {path}")
        return w.getnframes() / 8000


def give_to_asterisk(path: Path) -> None:
    """Make a file/dir ours -> Asterisk's (same owner as the spool dir)."""
    st = os.stat(OUTGOING)
    os.chown(path, st.st_uid, st.st_gid)
    os.chmod(path, 0o664 if path.is_file() else 0o775)


def fail(msg: str, code: int = 1) -> int:
    print(f"[agent] ERROR: {msg}", file=sys.stderr, flush=True)
    return code
