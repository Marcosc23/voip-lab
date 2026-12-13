"""Tests of the follow-up pilot (script, limits, summary). No Ollama, no audio.

    cd agent && python -m unittest test_followup -v
"""
import json
import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import agentlib
import followup
from followup import FollowUp

OWNER = "Ana Pop"     # fictitious name: tests never use real people or clients


def run(answers: list[str], client: str = "Test-01") -> tuple[FollowUp, list[str]]:
    """Drive a call with these answers; return it and everything the agent said."""
    call = FollowUp(client, OWNER)
    said = call.start()
    for text in answers:
        if call.done:
            break
        said += call.hear(text)
    return call, said


class Script(unittest.TestCase):
    def test_full_call_asks_the_four_questions_in_order(self):
        call, said = run(["Da", "Bine", "Mai am", "Nu, mulțumesc"])
        self.assertTrue(call.done)
        self.assertEqual(call.outcome, "completed")
        s = followup.SCRIPT
        self.assertEqual(said, [s["intro"].format(full=OWNER, first="Ana"), s["plan"], s["stock"],
                                s["call"].format(first="Ana"), s["closing"].format(first="Ana")])
        self.assertIn("Ana Pop", said[0])
        self.assertIn("două minute", said[0])

    def test_no_time_says_goodbye_and_ends(self):
        for answer in ("Nu", "Nu am timp acum", "Da, dar nu acum", "Sunt ocupată"):
            call, said = run([answer, "Bine"])
            self.assertEqual(call.outcome, "declined", answer)
            self.assertEqual(said[-1], followup.SCRIPT["declined"])
            self.assertEqual(len(said), 2, answer)       # intro + goodbye, nothing else
            self.assertFalse(call.result()["call_back"])

    def test_unclear_consent_is_asked_again_once(self):
        call, said = run(["Poftim?", "Da"])
        self.assertEqual(said[1], followup.SCRIPT["intro_again"])
        self.assertEqual(said[2], followup.SCRIPT["plan"])
        call, said = run(["Poftim?", "Hmm"])
        self.assertEqual(call.outcome, "declined")

    def test_silence(self):
        call, said = run(["", ""])
        self.assertEqual(call.outcome, "no_answer")
        self.assertEqual(said[1], followup.SCRIPT["still_there"])

    def test_goodbye_mid_call_keeps_the_answers(self):
        call, _ = run(["Da", "Bine, mulțumesc", "La revedere"])
        self.assertEqual(call.outcome, "goodbye")
        self.assertEqual(call.answers["plan"], "Bine, mulțumesc")

    def test_no_as_last_answer_is_not_a_goodbye(self):
        call, _ = run(["Da", "Bine", "Mai am", "Nu, asta e tot"])
        self.assertEqual(call.outcome, "completed")
        self.assertEqual(call.result()["wants_call"], "no")

    def test_owner_name_is_required(self):
        for value in ("", "   ", '""'):
            with mock.patch.dict(os.environ, {"FOLLOWUP_OWNER_NAME": value}):
                with self.assertRaisesRegex(agentlib.AgentError, "FOLLOWUP_OWNER_NAME is not set"):
                    FollowUp("x")

    def test_placeholder_name_is_refused(self):
        for value in ("First Last", "first last", "FIRST  LAST", ' "First Last" ', "First_Last", "first-last"):
            with mock.patch.dict(os.environ, {"FOLLOWUP_OWNER_NAME": value}):
                with self.assertRaisesRegex(agentlib.AgentError, "FOLLOWUP_OWNER_NAME is still the "
                                                                 ".env.example placeholder"):
                    FollowUp("x")
            with self.assertRaises(agentlib.AgentError):     # --owner too
                FollowUp("x", value)

    def test_real_name_is_accepted(self):
        with mock.patch.dict(os.environ, {"FOLLOWUP_OWNER_NAME": "Ana Pop"}):
            call = FollowUp("x")
        self.assertEqual((call.full, call.first), ("Ana Pop", "Ana"))
        self.assertIn("doamnei Ana Pop", call.start()[0])
        self.assertEqual(followup.owner_names(' "Ioana Ștefănescu" '), ("Ioana Ștefănescu", "Ioana"))
        self.assertEqual(followup.owner_names("Firstly Lastman"), ("Firstly Lastman", "Firstly"))


class Limits(unittest.TestCase):
    def test_health_question_is_passed_on_and_the_script_goes_on(self):
        call, said = run(["Da", "Bine. Pot să iau shake-ul dacă am diabet?", "Mai am", "Nu"])
        health = followup.SCRIPT["health"].format(first="Ana")
        self.assertIn(health, said)
        self.assertEqual(said[said.index(health) + 1], followup.SCRIPT["stock"])
        res = call.result()
        self.assertEqual(call.outcome, "completed")
        self.assertTrue(res["call_back"])                # health -> personal call
        self.assertEqual(len(res["health_questions"]), 1)

    def test_health_detection(self):
        for text in ("Am dureri de stomac", "E sănătos să beau trei shake-uri?", "Iau pastile de tensiune",
                     "Ce să mănânc seara?", "Pot să țin o dietă mai strictă?", "Sunt însărcinată"):
            self.assertTrue(followup.is_health(text), text)
        for text in ("Bine, am slăbit un kilogram", "Mai am produs", "Da", "Nu prea bine, am uitat"):
            self.assertFalse(followup.is_health(text), text)

    def test_the_agent_only_says_fixed_phrases(self):
        _, said = run(["Da", "Ce dietă îmi recomandați ca să slăbesc 10 kilograme?", "Nu știu", "Da"])
        fixed = {v.format(full=OWNER, first="Ana") for v in followup.SCRIPT.values()}
        self.assertTrue(set(said) <= fixed)

    def test_system_prompt_states_the_limits(self):
        p = followup.summary_system_prompt("Ana")
        for words in ("sfaturi de sănătate", "diagnostice", "diete concrete", "promisiuni de rezultate",
                      "Nu inventa", "reaprovizionare"):
            self.assertIn(words, p)

    def test_llm_advice_or_promises_are_rejected(self):
        call, _ = run(["Da", "Bine", "Nu mai am ceai", "Da"])
        res = call.result()
        bad = [{"cum_merge": "Merge bine, vă recomand să beți mai multă apă", "produse": "ceai"},
               {"cum_merge": "Bine, sigur veți slăbi", "produse": "ceai"},
               {"cum_merge": "Bine", "produse": "ceai, plus o dietă cu 1200 de calorii"}]
        for answer in bad:
            with mock.patch.object(agentlib, "chat", return_value=json.dumps(answer)):
                self.assertEqual(followup.llm_condense(res, "Ana"), {}, answer)
        for raw in ("not json", "[]", '{"cum_merge": 3}'):
            with mock.patch.object(agentlib, "chat", return_value=raw):
                self.assertEqual(followup.llm_condense(res, "Ana"), {}, raw)
        with mock.patch.object(agentlib, "chat", side_effect=agentlib.AgentError("down")):
            self.assertEqual(followup.summarize(call)["summary_source"], "rules")

    def test_llm_text_is_used_but_does_not_decide_the_flags(self):
        call, _ = run(["Da", "Bine", "Mai am destul", "Nu"])
        good = {"cum_merge": "Îi merge bine", "produse": "ceai de plante"}
        with mock.patch.object(agentlib, "chat", return_value=json.dumps(good)):
            res = followup.summarize(call)
        self.assertEqual(res["how_it_goes_text"], "Îi merge bine")
        self.assertEqual(res["needs_restock"], "no")
        self.assertEqual(res["restock_items"], "")     # the LLM cannot add an order


class Understanding(unittest.TestCase):
    def test_yes_no(self):
        for text, want in (("Da", "yes"), ("Sigur, spuneți", "yes"), ("Da, vă rog", "yes"),
                           ("Nu", "no"), ("Nu, mulțumesc", "no"), ("Mai târziu", "no"),
                           ("Da, dar nu acum", "no"), ("Poftim?", "unclear"), ("Nu știu", "unclear")):
            self.assertEqual(followup.yes_no(text), want, text)

    def test_restock(self):
        for text, want in (("Nu mai am shake de vanilie", "yes"), ("Mai am", "no"),
                           ("Nu am nevoie de nimic", "no"), ("Aș vrea să comand aloe", "yes"),
                           ("S-a terminat ceaiul", "yes"), ("Nu, îmi ajunge", "no"),
                           ("Da", "yes"), ("Nu", "no"), ("Nu știu încă", "unclear")):
            self.assertEqual(followup.restock(text), want, text)

    def test_mood(self):
        for text, want in (("Foarte bine!", "good"), ("Nu prea bine", "bad"),
                           ("Bine, dar am sărit câteva mese", "bad"), ("Așa și așa", "bad"), ("Nu știu", "unclear"),
                           ("Normal", "unclear")):
            self.assertEqual(followup.mood(text), want, text)


class Summary(unittest.TestCase):
    def test_summary_fields_and_private_files(self):
        call, _ = run(["Da", "Foarte bine", "Nu mai am shake de ciocolată", "Da, vă rog"], client="Client Ă-7")
        res = call.result()
        self.assertEqual(res["client"], "Client Ă-7")
        self.assertEqual(res["how_it_goes"], "good")
        self.assertEqual(res["needs_restock"], "yes")
        self.assertEqual(res["restock_items"], "Nu mai am shake de ciocolată")
        self.assertEqual(res["wants_call"], "yes")
        self.assertTrue(res["call_back"])
        self.assertIsInstance(res["duration_s"], int)
        self.assertRegex(res["started"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d")
        text = followup.render(res)
        for words in ("Client Ă-7", "Data și ora", "Durată", "Cum merge:** bine",
                      "Are nevoie de produs:** da: Nu mai am shake de ciocolată",
                      "Vrea să fie sunat(ă):** da", "DE SUNAT"):
            self.assertIn(words, text)
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp, "followups")
            md = followup.save(res, folder)
            md2 = followup.save(res, folder)             # same minute: no overwrite
            self.assertNotEqual(md, md2)
            self.assertEqual(stat.S_IMODE(folder.stat().st_mode), 0o700)
            self.assertEqual(stat.S_IMODE(md.stat().st_mode), 0o600)
            self.assertEqual(json.loads(md.with_suffix(".json").read_text())["client"], "Client Ă-7")
            self.assertIn("client_a-7", md.name)

    def test_nothing_to_do(self):
        call, _ = run(["Da", "Bine", "Mai am destul", "Nu, mulțumesc"])
        res = call.result()
        self.assertFalse(res["call_back"])
        self.assertIn("nu e nevoie de apel", followup.render(res))

    def test_default_folder_is_git_ignored(self):
        repo = Path(__file__).resolve().parent.parent
        if "FOLLOWUP_DIR" not in os.environ:
            self.assertEqual(followup.FOLLOWUP_DIR, repo / "private" / "followups")
        self.assertIn("private/", (repo / ".gitignore").read_text().splitlines())


if __name__ == "__main__":
    unittest.main()
