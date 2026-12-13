"""Follow-up call pilot: a fixed 4-question script in Romanian, then a summary.

A distributor's assistant calls a client, asks four short questions and writes a
structured summary, so the distributor only calls in person the clients who
need it. Text simulation only for now (agent_server.py --followup): no real
calls, nothing paid, everything local.

Hard limits, by construction:
- Everything the agent SAYS is a fixed phrase from SCRIPT. The LLM never talks
  to the client, so it cannot give health advice, diets or promises.
- The LLM is only used (optionally) to condense the client's answers for the
  summary, with a system prompt that repeats the limits; its output is checked
  (FORBIDDEN_RE) and the rule-based summary is used if anything looks wrong.
- Health questions or remarks are detected (HEALTH_RE): the agent says it will
  pass them to the distributor, goes on with the script, and the summary flags
  the client for a personal call.

The engine (FollowUp) is turn-based: start() and hear(text) return the lines to
say, so the same object can later be driven by the phone (FastAGI) instead of
the keyboard.
"""
import json
import os
import re
from pathlib import Path

import agentlib
from agent_server import is_goodbye, plain_text

LANG = "ro"     # the only language of the script for now
# Private, git-ignored folder for the summaries (real client data never goes in the repo)
FOLLOWUP_DIR = Path(os.environ.get("FOLLOWUP_DIR", "").strip()
                    or Path(__file__).resolve().parent.parent / "private" / "followups")
MAX_SILENT = 2              # this many empty answers in a row -> goodbye
SUMMARY_LLM_TIMEOUT = int(os.environ.get("FOLLOWUP_LLM_TIMEOUT", "120"))

# Steps of the call, in order. "intro" asks for consent ("two minutes?").
STEPS = ("intro", "plan", "stock", "call")

# Formal register (dumneavoastră). {full} = distributor's full name, {first} = first name.
SCRIPT = {
    "intro": ("Bună ziua! Sunt asistentul virtual al doamnei {full}. "
              "Vă sun pentru apelul săptămânal de urmărire. Aveți două minute?"),
    "intro_again": "Scuzați, aveți două minute acum? Îmi puteți spune da sau nu.",
    "declined": "Nicio problemă, vă mulțumesc! O zi bună și la revedere.",
    "plan": "Cum v-a mers săptămâna aceasta cu planul?",
    "stock": "Vă mai ajunge produsul sau aveți nevoie să comandați ceva?",
    "call": "Doriți să vă sune {first} ca să discutați?",
    "call_again": "Scuzați, doriți să vă sune {first}? Da sau nu?",
    "health": ("Pentru întrebări de sănătate nu vă pot da sfaturi. "
               "Este o întrebare pentru {first}, i-o transmit eu."),
    "still_there": "Mai sunteți acolo?",
    "closing": "Vă mulțumesc mult! {first} va primi un rezumat al discuției. O zi bună, la revedere!",
    "early_goodbye": "Vă mulțumesc! {first} va primi un rezumat. La revedere!",
}

# --- Rule-based understanding (lowercase, no diacritics: see plain_text) ------
# Health topics: advice, diagnoses, medicines, concrete diets. Never answered by the agent.
# Weight progress ("am slăbit un kilogram") is plan follow-up, not a health topic.
HEALTH_RE = re.compile(
    r"\b(doctor\w*|medic\w*|boal\w*|diabet\w*|tensiun\w*|colesterol\w*|tiroid\w*|"
    r"insarcinat\w*|sarcin\w*|alapt\w*|pastil\w*|tratament\w*|alergi\w*|"
    r"dur(?:ere|eri)\w*|ma doare|efect\w* (?:secundar|advers)\w*|"
    r"e sanatos|este sanatos|e periculos|e bine pentru sanatate|"
    r"(?:cat|cate|cand) (?:sa|pot sa) (?:mananc|iau|beau)|ce sa mananc|dieta|regim|"
    r"greata|ameteli|stomac\w*|ficat\w*|rinichi|inim\w*|"
    r"sanatat\w*|simptom\w*|analize)\b")
# "Nu știu" (I don't know) is not a "no".
UNSURE_RE = re.compile(r"\b(nu stiu|nu sunt sigur\w*|n-am idee|nu am idee|habar n-am|poate)\b")
# Refusals first: "da, dar nu acum" is a no.
REFUSE_RE = re.compile(r"\b(nu am timp|n-am timp|nu acum|nu pot|sunt ocupat\w*|"
                       r"mai tarziu|alta data|alta zi|nu e momentul|nu este momentul)\b")
NO_RE = re.compile(r"^\W*(nu|nu,|nici|deloc)\b|\b(nu multumesc|nu e nevoie|nu este nevoie|"
                   r"nu trebuie|nu vreau|nu doresc|nu, multumesc)\b")
YES_RE = re.compile(r"\b(da|sigur|desigur|bineinteles|normal|ok|okay|okei|putem|"
                    r"am timp|cum nu|spuneti|va rog|as vrea|doresc|vreau|ar fi bine|"
                    r"bine)\b")
# Stock, checked in this order: "nu am nevoie" (no) contains "am nevoie" (yes);
# "nu mai am" = ran out (yes) contains "mai am" = still has some (no).
NOT_NEEDED_RE = re.compile(r"\b(nu am nevoie|n-am nevoie|nu e nevoie|nu este nevoie|nu trebuie|"
                           r"nu-mi trebuie|nu imi trebuie|nu vreau|nu doresc|nimic)\b")
RESTOCK_RE = re.compile(r"\b(nu mai am|nu-mi mai ajunge|nu imi mai ajunge|nu mai ajunge|"
                        r"s-a terminat|s-au terminat|am terminat|aproape gata|pe terminate|"
                        r"se termina|am nevoie|as avea nevoie|comand\w*|mai vreau|as mai vrea|"
                        r"as vrea|imi trebuie|mi-ar trebui|imi lipseste|imi lipsesc)\b")
ENOUGH_RE = re.compile(r"\b(mai am|imi ajunge|ajunge|destul|suficient|sunt bine|sunt ok)\b")
GOOD_RE = re.compile(r"\b(bine|foarte bine|super|excelent|perfect|grozav|minunat|ok|"
                     r"am slabit|ma simt bine|merge bine|a mers bine|multumit\w*|"
                     r"m-am tinut|am respectat)\b")
BAD_RE = re.compile(r"\b(rau|greu|nu prea|nu foarte|nu (?:a )?mers|n-a mers|nu merge|"
                    r"probleme|m-am lasat|nu am respectat|n-am respectat|nu m-am tinut|"
                    r"am sarit|am uitat|nu am avut timp|dificil|asa si asa)\b")
# What a summary text written by the LLM must never contain (advice, promises).
FORBIDDEN_RE = re.compile(r"\b(recomand\w*|ar trebui|trebuie sa (?:luati|mancati|beti|tineti)|"
                          r"sfat\w*|diagnostic\w*|garant\w*|sigur (?:veti|o sa) slabi\w*|"
                          r"veti slabi|o sa slabiti|dieta|regim)\b")


def yes_no(text: str) -> str:
    """'yes', 'no' or 'unclear' for a yes/no answer."""
    t = plain_text(text)
    if REFUSE_RE.search(t):
        return "no"
    if UNSURE_RE.search(t):
        return "unclear"
    if NO_RE.search(t):
        return "no"
    if YES_RE.search(t):
        return "yes"
    return "unclear"


def restock(text: str) -> str:
    """'yes' (needs product), 'no' (has enough) or 'unclear'."""
    t = plain_text(text)
    if NOT_NEEDED_RE.search(t):
        return "no"
    if RESTOCK_RE.search(t):
        return "yes"
    if UNSURE_RE.search(t):
        return "unclear"
    if ENOUGH_RE.search(t) or re.match(r"^\W*nu\b", t):
        return "no"
    if re.match(r"^\W*da\b", t):
        return "yes"
    return "unclear"


def mood(text: str) -> str:
    """How the week went: 'good', 'bad' or 'unclear'."""
    t = plain_text(text)
    if BAD_RE.search(t):
        return "bad"
    if GOOD_RE.search(t):
        return "good"
    return "unclear"


def is_health(text: str) -> bool:
    return bool(HEALTH_RE.search(plain_text(text)))


# The example name in .env.example: the agent must never introduce itself with it.
PLACEHOLDER_NAME = "First Last"


def owner_names(full: str | None = None) -> tuple[str, str]:
    """(full name, first name) of the distributor, from FOLLOWUP_OWNER_NAME.
    Stops with a clear error if it is empty or still the .env.example placeholder."""
    full = (full if full is not None else os.environ.get("FOLLOWUP_OWNER_NAME", "")).strip().strip("\"'").strip()
    if not full:
        raise agentlib.AgentError("FOLLOWUP_OWNER_NAME is not set: put the distributor's real "
                                  "name in .env or export it (or pass --owner)")
    if re.sub(r"[^a-z]", "", full.lower()) == re.sub(r"[^a-z]", "", PLACEHOLDER_NAME.lower()):
        raise agentlib.AgentError(f"FOLLOWUP_OWNER_NAME is still the .env.example placeholder "
                                  f"\"{PLACEHOLDER_NAME}\": change it to the distributor's real name "
                                  "(or pass --owner)")
    return full, full.split()[0]


# --- The call ----------------------------------------------------------------
class FollowUp:
    """Turn-based script. start() -> lines to say; hear(text) -> lines to say.
    .done is True when the call is over; .result() has the collected data."""

    def __init__(self, client: str, owner: str | None = None):
        self.client = client.strip() or "?"
        self.full, self.first = owner_names(owner)
        self.started = agentlib.now()
        self.ended = None
        self.step = "intro"
        self.retried = False          # one re-ask per yes/no question
        self.silent = 0
        self.done = False
        self.outcome = "in_progress"  # completed | declined | hung_up | no_answer | goodbye
        self.consent = "unclear"
        self.answers: dict[str, str] = {}        # step -> what the client said
        self.health: list[str] = []              # health questions/remarks to pass on
        self.transcript: list[tuple[str, str]] = []   # ("agent"|"client", text)

    def say(self, key: str) -> str:
        return SCRIPT[key].format(full=self.full, first=self.first)

    def _out(self, *keys: str) -> list[str]:
        lines = [self.say(k) for k in keys]
        self.transcript += [("agent", line) for line in lines]
        return lines

    def _finish(self, outcome: str, *keys: str) -> list[str]:
        self.done, self.outcome, self.ended = True, outcome, agentlib.now()
        return self._out(*keys)

    def start(self) -> list[str]:
        return self._out("intro")

    def hang_up(self) -> None:
        """The client hung up (or the simulation ended) before the end."""
        if not self.done:
            self.done, self.ended = True, agentlib.now()
            self.outcome = "hung_up"

    def hear(self, text: str) -> list[str]:
        if self.done:
            return []
        text = text.strip()
        if not text:
            self.silent += 1
            if self.silent >= MAX_SILENT:
                return self._finish("no_answer", "early_goodbye")
            return self._out("still_there", self.step if self.step != "intro" else "intro_again")
        self.silent = 0
        self.transcript.append(("client", text))
        # A goodbye ends the call, but "Nu, asta e tot" is still an answer: answers
        # are recorded first, and a goodbye with no yes/no in it ends the call.
        goodbye = is_goodbye(text, LANG)

        pre = []
        if is_health(text):
            self.health.append(text)
            pre = ["health"]

        if self.step == "intro":
            answer = yes_no(text)
            if goodbye and answer == "unclear":
                return self._finish("goodbye", *pre, "early_goodbye")
            if answer == "unclear" and not self.retried:
                self.retried = True
                return self._out(*pre, "intro_again")
            self.consent = answer
            if answer != "yes":
                return self._finish("declined", *pre, "declined")
            return self._next("plan", pre)
        if self.step in ("plan", "stock"):
            self.answers[self.step] = text
            if goodbye:
                return self._finish("goodbye", *pre, "early_goodbye")
            return self._next("stock" if self.step == "plan" else "call", pre)
        # step "call"
        self.answers["call"] = (self.answers["call"] + " / " + text) if "call" in self.answers else text
        answer = yes_no(text)
        if goodbye and answer == "unclear":
            return self._finish("goodbye", *pre, "early_goodbye")
        if answer == "unclear" and not self.retried:
            self.retried = True
            return self._out(*pre, "call_again")
        return self._finish("completed", *pre, "closing")

    def _next(self, step: str, pre: list[str]) -> list[str]:
        self.step, self.retried = step, False
        return self._out(*pre, step)

    # --- Summary -------------------------------------------------------------
    def result(self) -> dict:
        """Rule-based structured result (no LLM)."""
        if not self.done:
            self.hang_up()
        call_answer = self.answers.get("call", "")
        last_call = call_answer.split(" / ")[-1] if call_answer else ""
        wants_call = yes_no(last_call) if last_call else "unclear"
        stock = self.answers.get("stock", "")
        needs = restock(stock) if stock else "unclear"
        plan = self.answers.get("plan", "")
        how = mood(plan) if plan else "unclear"
        reasons = []
        if wants_call == "yes":
            reasons.append("clientul a cerut să fie sunat")
        elif wants_call == "unclear" and self.consent == "yes":
            reasons.append("nu a răspuns clar dacă vrea să fie sunat")
        if self.health:
            reasons.append("are întrebări de sănătate")
        if how == "bad":
            reasons.append("săptămâna nu a mers bine")
        if self.outcome in ("hung_up", "no_answer") and self.consent == "yes":
            reasons.append("apelul s-a întrerupt")
        return {
            "client": self.client,
            "started": self.started.isoformat(timespec="seconds"),
            "duration_s": round((self.ended - self.started).total_seconds()),
            "outcome": self.outcome,
            "consent": self.consent,
            "how_it_goes": how,
            "how_it_goes_text": plan,
            "needs_restock": needs,
            "restock_items": stock if needs == "yes" else "",
            "wants_call": wants_call,
            "health_questions": list(self.health),
            "call_back": bool(reasons),
            "call_back_reasons": reasons,
            "summary_source": "rules",
            "transcript": [{"who": w, "text": t} for w, t in self.transcript],
        }


# --- Optional LLM condensation -----------------------------------------------
def summary_system_prompt(owner_first: str) -> str:
    return f"""Ești asistentul doamnei {owner_first}, distribuitoare de produse de nutriție. Scrii pentru ea un rezumat scurt al unui apel de urmărire cu un client.
Reguli obligatorii:
- Rolul tău este doar urmărire, reamintiri și reaprovizionare cu produse.
- Nu da niciodată sfaturi de sănătate, diagnostice, diete concrete sau promisiuni de rezultate. Nu recomanda nimic.
- Nu inventa nimic: folosește doar ce a spus clientul. Dacă ceva nu se știe, scrie neclar.
- Scrie în limba română, cu diacritice, foarte scurt.
- Răspunde doar cu un obiect JSON cu cheile:
  cum_merge: cum spune clientul că îi merge, maxim 15 cuvinte;
  produse: ce produse vrea sau îi lipsesc, maxim 10 cuvinte, sau gol dacă nu are nevoie de nimic."""


def llm_condense(res: dict, owner_first: str) -> dict:
    """Ask the LLM for short texts of 'how it goes' and 'what to restock'.
    Returns {} if the LLM fails or writes something not allowed."""
    if res["consent"] != "yes" or not (res["how_it_goes_text"] or res["restock_items"]):
        return {}
    dialog = "\n".join(f"{'Asistent' if t['who'] == 'agent' else 'Client'}: {t['text']}"
                       for t in res["transcript"])
    messages = [{"role": "system", "content": summary_system_prompt(owner_first)},
                {"role": "user", "content": f"Apelul:\n{dialog}"}]
    try:
        raw = agentlib.chat(messages, timeout=SUMMARY_LLM_TIMEOUT, max_tokens=120, json_format=True)
        data = json.loads(raw)
    except (agentlib.AgentError, ValueError):
        return {}
    out = {}
    for key, field, limit in (("cum_merge", "how_it_goes_text", 20), ("produse", "restock_items", 15)):
        value = data.get(key) if isinstance(data, dict) else None
        if not isinstance(value, str):
            continue
        value = agentlib.clean_for_speech(value, max_sentences=2)
        if FORBIDDEN_RE.search(plain_text(value)) or len(value.split()) > limit:
            return {}     # advice/promise or too long: keep the rule-based summary
        if field == "restock_items" and res["needs_restock"] != "yes":
            continue      # the LLM does not decide whether product is needed
        if value and plain_text(value) not in ("neclar", "gol", "nimic"):
            out[field] = value
    return out


def summarize(call: FollowUp, use_llm: bool = True) -> dict:
    res = call.result()
    if use_llm:
        extra = llm_condense(res, call.first)
        if extra:
            res.update(extra)
            res["summary_source"] = "rules+llm"
    return res


# --- Output for the distributor ----------------------------------------------
WORDS = {"yes": "da", "no": "nu", "unclear": "neclar",
         "good": "bine", "bad": "nu prea bine"}
OUTCOMES = {"completed": "complet", "declined": "clientul nu a avut timp",
            "hung_up": "întrerupt", "no_answer": "clientul nu a mai răspuns",
            "goodbye": "clientul a închis politicos", "in_progress": "în curs"}


def render(res: dict) -> str:
    """Markdown summary, in Romanian, for the distributor."""
    started = res["started"].replace("T", " ")[:16]
    mins, secs = divmod(res["duration_s"], 60)
    lines = [f"# Apel de urmărire: {res['client']}", "",
             f"- **Client:** {res['client']}",
             f"- **Data și ora:** {started} ({res['started'][19:] or 'UTC'})",
             f"- **Durată:** {mins} min {secs} s",
             f"- **Apel:** {OUTCOMES.get(res['outcome'], res['outcome'])}"]
    if res["consent"] == "yes":
        how = WORDS.get(res["how_it_goes"], res["how_it_goes"])
        lines.append(f"- **Cum merge:** {how}" + (f" ({res['how_it_goes_text']})" if res["how_it_goes_text"] else ""))
        stock = WORDS[res["needs_restock"]]
        lines.append(f"- **Are nevoie de produs:** {stock}" + (f": {res['restock_items']}" if res["restock_items"] else ""))
        lines.append(f"- **Vrea să fie sunat(ă):** {WORDS[res['wants_call']]}")
    if res["health_questions"]:
        lines.append("- **Întrebări de sănătate (de discutat personal):** "
                     + " | ".join(res["health_questions"]))
    action = ("**DE SUNAT** (" + "; ".join(res["call_back_reasons"]) + ")" if res["call_back"]
              else "nu e nevoie de apel")
    if res["outcome"] == "declined":
        action = "reîncearcă altă dată (nu a avut timp)"
    lines.append(f"- **De făcut:** {action}")
    if res["needs_restock"] == "yes":
        lines.append("- **Comandă:** de pregătit/confirmat")
    lines += ["", f"_Rezumat: {res['summary_source']}_", "", "## Conversația", ""]
    lines += [f"- {'Asistent' if t['who'] == 'agent' else 'Client'}: {t['text']}" for t in res["transcript"]]
    return "\n".join(lines) + "\n"


def save(res: dict, folder: Path = None) -> Path:
    """Write <date>_<time>_<client>.md and .json into the private folder (0700/0600)."""
    folder = Path(folder or FOLLOWUP_DIR)
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(folder, 0o700)
    slug = re.sub(r"[^0-9A-Za-z._-]+", "_", plain_text(res["client"])).strip("_")[:40] or "client"
    stamp = res["started"][:16].replace(":", "").replace("T", "_")
    base = folder / f"{stamp}_{slug}"
    n = 1
    while base.with_suffix(".md").exists():
        n += 1
        base = folder / f"{stamp}_{slug}-{n}"
    for path, text in ((base.with_suffix(".md"), render(res)),
                       (base.with_suffix(".json"), json.dumps(res, ensure_ascii=False, indent=2) + "\n")):
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
    return base.with_suffix(".md")
