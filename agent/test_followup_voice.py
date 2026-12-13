"""Tests of the follow-up pilot by voice (extension 802) through the real FastAGI
server, with a fake Asterisk on the other end of the socket. No Piper, no
Whisper, no Ollama: Piper writes a tiny WAV, Whisper returns the text the fake
caller "said" in each recording, and the LLM is down (rule-based summary).

    cd agent && python -m unittest test_followup_voice -v
"""
import array
import json
import os
import random
import socket
import tempfile
import threading
import time
import unittest
import wave
from pathlib import Path
from unittest import mock

import agent_server
import agentlib
import followup

OWNER = "Ana Pop"     # fictitious name: tests never use real people or clients


def write_wav(path: Path, speech: bool, rate: int = 16000) -> None:
    """0.5 s of noise (the caller talks) or of digital silence."""
    rnd = random.Random(1)
    n = rate // 2
    samples = array.array("h", (rnd.randint(-4000, 4000) if speech else 0 for _ in range(n)))
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(samples.tobytes())


class FakeAsterisk:
    """Connects to the FastAGI server like Asterisk's AGI() would and answers
    its commands. answers: what the caller says at each RECORD FILE ("" = silence).
    hangup_after: hang up (close the socket) at that RECORD FILE (1-based)."""

    def __init__(self, port: int, heard: dict, script: str = "followup", callerid: str = "1001",
                 answers=(), hangup_after: int | None = None, args: tuple = ()):
        self.port, self.heard, self.script, self.callerid = port, heard, script, callerid
        self.answers, self.hangup_after, self.args = list(answers), hangup_after, args
        self.commands: list[str] = []
        self.played: list[str] = []

    def run(self) -> "FakeAsterisk":
        with socket.create_connection(("127.0.0.1", self.port), timeout=20) as s:
            f = s.makefile("rwb")
            env = {"agi_network": "yes", "agi_network_script": self.script,
                   "agi_callerid": self.callerid, "agi_uniqueid": f"{time.time():.6f}",
                   "agi_channel": "PJSIP/kamailio-00000001"}
            env.update({f"agi_arg_{i}": a for i, a in enumerate(self.args, 1)})
            f.write("".join(f"{k}: {v}\n" for k, v in env.items()).encode() + b"\n")
            f.flush()
            records = 0
            while True:
                line = f.readline()
                if not line:
                    break
                cmd = line.decode().strip()
                self.commands.append(cmd)
                if cmd.startswith("GET VARIABLE"):
                    reply = "200 result=1 (g722)"
                elif cmd.startswith("STREAM FILE"):
                    self.played.append(cmd.split()[2])
                    reply = "200 result=0 endpos=8000"
                elif cmd.startswith("RECORD FILE"):
                    records += 1
                    if records == self.hangup_after or not self.answers:
                        break            # the caller hangs up while the agent listens
                    base, fmt = cmd.split()[2:4]
                    text = self.answers.pop(0)
                    path = Path(f"{base}.{fmt}")
                    write_wav(path, speech=bool(text))
                    self.heard[str(path)] = text
                    reply = "200 result=0 (timeout) endpos=8000"
                else:                    # ANSWER, HANGUP
                    reply = "200 result=1" if cmd == "HANGUP" else "200 result=0"
                f.write((reply + "\n").encode())
                f.flush()
        return self

    def keys(self) -> list[str]:
        """What the agent played, as prompt names ('intro', 'plan'... or 'ro/error')."""
        return [("ro/" if "/ro/" in p else "") + Path(p).name for p in self.played]


def fake_tts(text: str, dst: Path, lang: str = "es") -> None:
    write_wav(dst, speech=True, rate=8000)


class VoiceFollowUp(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.out = self.tmp / "followups"
        self.heard: dict[str, str] = {}
        self.tts_calls = []

        def tts(text, dst, lang="es"):
            self.tts_calls.append(text)
            fake_tts(text, dst, lang)

        agent_server._followup_prompts.update(owner=None, files={})
        patches = [
            mock.patch.object(agent_server, "PROMPT_DIR", self.tmp / "prompts"),
            mock.patch.object(agent_server, "CONV_DIR", self.tmp / "conv"),
            mock.patch.object(agent_server, "SPEECH_WAIT_S", 0),
            mock.patch.object(agent_server, "give_to_asterisk", lambda p: None),
            mock.patch.object(agent_server, "tts_to", tts),
            mock.patch.object(agent_server, "transcribe", lambda wav, lang="es": self.heard[str(wav)]),
            mock.patch.object(agentlib, "chat", side_effect=agentlib.AgentError("Ollama down")),
            mock.patch.object(followup, "FOLLOWUP_DIR", self.out),
            mock.patch.dict(os.environ, {"FOLLOWUP_OWNER_NAME": OWNER}),
            mock.patch.object(agent_server, "log", lambda msg: self.logs.append(msg)),
        ]
        self.logs: list[str] = []
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.server = agent_server.Server(("127.0.0.1", 0), agent_server.Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.port = self.server.server_address[1]

    def call(self, answers=(), **kw) -> FakeAsterisk:
        return FakeAsterisk(self.port, self.heard, answers=answers, **kw).run()

    def summary(self) -> dict:
        """The one summary saved by the call (waits for the server thread)."""
        for _ in range(100):
            files = sorted(self.out.glob("*.json")) if self.out.exists() else []
            if files and any("ended after" in m for m in self.logs):
                self.assertEqual(len(files), 1)
                self.assertTrue(files[0].with_suffix(".md").exists())
                return json.loads(files[0].read_text())
            time.sleep(0.05)
        self.fail(f"no summary saved; log: {self.logs}")

    def test_complete_call(self):
        fa = self.call(["Da, spuneți", "Foarte bine", "Nu mai am ceai, aș vrea să comand", "Nu, mulțumesc"])
        self.assertEqual(fa.keys(), ["intro", "plan", "stock", "call", "closing"])
        self.assertEqual(fa.commands[0], "ANSWER")
        self.assertEqual(fa.commands[-1], "HANGUP")
        res = self.summary()
        self.assertEqual(res["client"], "1001")                  # the caller ID is the client
        self.assertEqual(res["outcome"], "completed")
        self.assertEqual(res["how_it_goes"], "good")
        self.assertEqual(res["needs_restock"], "yes")
        self.assertEqual(res["wants_call"], "no")
        self.assertEqual(res["summary_source"], "rules")         # LLM down: rules only
        self.assertIn("Ana Pop", res["transcript"][0]["text"])

    def test_records_like_800_801(self):
        fa = self.call(["Da", "Bine", "Mai am", "Nu"])
        recs = [c for c in fa.commands if c.startswith("RECORD FILE")]
        self.assertTrue(recs)
        for c in recs:      # wav16, '#' ends the turn, 1 s of silence: same as 800/801
            self.assertRegex(c, r"^RECORD FILE \S+ wav16 # 15000 0 s=1$")

    def test_no_time(self):
        fa = self.call(["Nu am timp acum"])
        self.assertEqual(fa.keys(), ["intro", "declined"])
        res = self.summary()
        self.assertEqual(res["outcome"], "declined")
        self.assertFalse(res["call_back"])

    def test_silence(self):
        fa = self.call(["", ""])
        self.assertEqual(fa.keys(), ["intro", "still_there", "intro_again", "early_goodbye"])
        self.assertEqual(self.summary()["outcome"], "no_answer")

    def test_hang_up_mid_call_saves_a_partial_summary(self):
        fa = self.call(["Da", "Bine"], hangup_after=3)
        self.assertEqual(fa.keys(), ["intro", "plan", "stock"])
        res = self.summary()
        self.assertEqual(res["outcome"], "hung_up")
        self.assertEqual(res["how_it_goes_text"], "Bine")
        self.assertEqual(res["needs_restock"], "unclear")
        self.assertTrue(res["call_back"])                         # call cut after consent
        self.assertIn("apelul s-a întrerupt", res["call_back_reasons"])
        self.assertTrue(any("caller hung up" in m for m in self.logs))

    def test_health_question_is_passed_on_and_the_script_goes_on(self):
        fa = self.call(["Da", "Bine. Pot să iau shake-ul dacă am diabet?", "Mai am", "Nu"])
        self.assertEqual(fa.keys(), ["intro", "plan", "health", "stock", "call", "closing"])
        res = self.summary()
        self.assertEqual(res["outcome"], "completed")
        self.assertEqual(len(res["health_questions"]), 1)
        self.assertTrue(res["call_back"])

    def test_phrases_are_rendered_once(self):
        self.call(["Da", "Bine", "Mai am", "Nu"])
        self.summary()
        first = len(self.tts_calls)
        self.assertEqual(first, len(followup.SCRIPT))            # every fixed line, once
        self.call(["Nu"])
        self.assertEqual(len(self.tts_calls), first)             # second call: no Piper

    def test_missing_or_placeholder_owner_fails_cleanly_and_800_still_works(self):
        for value in ("", "First Last"):
            self.logs.clear()
            with mock.patch.dict(os.environ, {"FOLLOWUP_OWNER_NAME": value}):
                fa = self.call(["Da"])
            self.assertEqual(fa.keys(), ["ro/error"])             # no script with a wrong name
            self.assertEqual(fa.commands[-1], "HANGUP")
            self.assertTrue(any("ERROR: extension 802 cannot run: FOLLOWUP_OWNER_NAME" in m
                                for m in self.logs), self.logs)
            self.assertFalse(self.out.exists())                   # nothing to summarize
            self.assertEqual(self.tts_calls, [])
        # The server is still up and still routes 800/801 to the conversation
        seen = []
        with mock.patch.object(agent_server, "conversation", lambda agi: seen.append(agi.env["agi_arg_1"])):
            for lang in ("es", "ro"):
                FakeAsterisk(self.port, self.heard, script="conversation", args=(lang,)).run()
        self.assertEqual(seen, ["es", "ro"])

    def test_unknown_script_is_ignored(self):
        fa = FakeAsterisk(self.port, self.heard, script="nothing").run()
        self.assertEqual(fa.commands, [])
        self.assertFalse(self.out.exists())


if __name__ == "__main__":
    unittest.main()
