"""Tests of the pure helpers of the conversational agent (800 Spanish / 801 Romanian).

No network, no Ollama, no Piper, no Whisper: standard library only.

    cd agent && python -m unittest test_agent -v
"""
import math
import struct
import tempfile
import unittest
import wave
from pathlib import Path

import agent_server
from agent_server import asks_to_repeat, is_goodbye, is_silent, plain_text, trim_history
from agentlib import clean_for_speech, drop_unfinished_sentence


class CleanForSpeechTest(unittest.TestCase):
    def test_removes_markdown(self):
        self.assertEqual(clean_for_speech("**Hola**, soy `Nora` y esto es _importante_."),
                         "Hola, soy Nora y esto es importante.")
        self.assertEqual(clean_for_speech("# Título\nTexto [enlace]."), "Título Texto enlace.")

    def test_removes_emojis(self):
        self.assertEqual(clean_for_speech("Hace sol ☀️ hoy 😀"), "Hace sol hoy")
        self.assertEqual(clean_for_speech("Vale 👍"), "Vale")

    def test_removes_quotes(self):
        self.assertEqual(clean_for_speech('Dijo "hola" y «adiós» y “vale”.'),
                         "Dijo hola y adiós y vale.")

    def test_removes_list_markers(self):
        text = "Opciones:\n- uno.\n* dos.\n1. tres.\n2) cuatro."
        self.assertEqual(clean_for_speech(text, max_sentences=10),
                         "Opciones: uno. dos. tres. cuatro.")

    def test_limits_sentences(self):
        text = "Uno. Dos! Tres? Cuatro. Cinco."
        self.assertEqual(clean_for_speech(text), "Uno. Dos! Tres?")
        self.assertEqual(clean_for_speech(text, max_sentences=1), "Uno.")

    def test_collapses_whitespace(self):
        self.assertEqual(clean_for_speech("  Hola\n\n  qué   tal.  "), "Hola qué tal.")

    def test_plain_text_unchanged(self):
        self.assertEqual(clean_for_speech("Bună, ce faci?"), "Bună, ce faci?")


class DropUnfinishedSentenceTest(unittest.TestCase):
    def test_cuts_unfinished_last_sentence(self):
        self.assertEqual(drop_unfinished_sentence("Hola. Mañana hará sol y"), "Hola.")
        self.assertEqual(drop_unfinished_sentence("¿Qué tal? Bien! Y luego"), "¿Qué tal? Bien!")

    def test_keeps_finished_text(self):
        self.assertEqual(drop_unfinished_sentence("Hola. Adiós."), "Hola. Adiós.")
        self.assertEqual(drop_unfinished_sentence("  Hola.  "), "Hola.")

    def test_keeps_text_without_any_finished_sentence(self):
        self.assertEqual(drop_unfinished_sentence("Mañana hará sol y"), "Mañana hará sol y")

    def test_dot_inside_word_is_not_an_end(self):
        self.assertEqual(drop_unfinished_sentence("Son 3.5 grados y"), "Son 3.5 grados y")


class PlainTextTest(unittest.TestCase):
    def test_spanish_accents(self):
        self.assertEqual(plain_text("Adiós, HASTA MAÑANA, ¿Podrías?"), "adios, hasta manana, ¿podrias?")

    def test_romanian_diacritics(self):
        # Comma below (ș ț) and the older cedilla forms (ş ţ)
        self.assertEqual(plain_text("Înțeleg, mulțumesc, Și ăsta"), "inteleg, multumesc, si asta")
        self.assertEqual(plain_text("înţeleg şi"), "inteleg si")


class GoodbyeTest(unittest.TestCase):
    def test_spanish(self):
        for text in ("Adiós.", "Adios", "Vale, hasta mañana", "hasta manana", "Ya puedes colgar."):
            with self.subTest(text=text):
                self.assertTrue(is_goodbye(text, "es"))

    def test_romanian(self):
        for text in ("La revedere!", "Pa pa", "Noapte bună.", "noapte buna", "Poți să închizi.",
                     "poti sa inchizi"):
            with self.subTest(text=text):
                self.assertTrue(is_goodbye(text, "ro"))

    def test_normal_sentences_do_not_end_the_call(self):
        self.assertFalse(is_goodbye("¿Qué tiempo hará mañana en Madrid?", "es"))
        self.assertFalse(is_goodbye("Quiero saber la hora, por favor.", "es"))
        # "pa" only as a whole word: "pâine", "papagal" are not goodbyes
        self.assertFalse(is_goodbye("Vreau pâine și un papagal.", "ro"))
        self.assertFalse(is_goodbye("Ce vreme e mâine la București?", "ro"))

    def test_default_language_is_spanish(self):
        self.assertTrue(is_goodbye("Hasta luego"))


class AsksToRepeatTest(unittest.TestCase):
    def test_spanish(self):
        for text in ("Perdona, no te he entendido. ¿Me lo repites?", "No te entiendo.",
                     "¿Podrías repetir?", "¿Podrias repetir?", "No te he oído bien."):
            with self.subTest(text=text):
                self.assertTrue(asks_to_repeat(text, "es"))

    def test_romanian(self):
        for text in ("Scuze, nu te-am înțeles.", "Nu te-am inteles", "Nu înţeleg.",
                     "Poți să repeți?", "Repetă, te rog."):
            with self.subTest(text=text):
                self.assertTrue(asks_to_repeat(text, "ro"))

    def test_normal_answers_are_not_repeat_requests(self):
        self.assertFalse(asks_to_repeat("Hoy en Madrid hace sol y unos veinte grados.", "es"))
        self.assertFalse(asks_to_repeat("Lo he entendido perfectamente.", "es"))
        self.assertFalse(asks_to_repeat("Azi este soare la București.", "ro"))


class TrimHistoryTest(unittest.TestCase):
    @staticmethod
    def history(turns: int) -> list[dict]:
        return [{"role": "system", "content": "prompt"}] + [
            {"role": "user" if i % 2 == 0 else "assistant", "content": f"m{i}"} for i in range(turns)]

    def test_short_history_untouched(self):
        for turns in (0, 1, agent_server.HISTORY_MAX):
            with self.subTest(turns=turns):
                messages = self.history(turns)
                before = list(messages)
                trim_history(messages)
                self.assertEqual(messages, before)

    def test_long_history_trimmed_in_one_go(self):
        turns = agent_server.HISTORY_MAX + 1
        messages = self.history(turns)
        system = messages[0]
        trim_history(messages)
        self.assertIs(messages[0], system)
        self.assertEqual(len(messages), 1 + agent_server.HISTORY_KEEP)
        # The most recent messages are the ones kept, in order
        self.assertEqual([m["content"] for m in messages[1:]],
                         [f"m{i}" for i in range(turns - agent_server.HISTORY_KEEP, turns)])

    def test_trimmed_history_stays_stable_until_it_grows_again(self):
        messages = self.history(agent_server.HISTORY_MAX + 1)
        trim_history(messages)
        trimmed = list(messages)
        messages.append({"role": "user", "content": "new"})
        trim_history(messages)
        self.assertEqual(messages[:-1], trimmed)   # prefix unchanged (Ollama prompt cache)


class IsSilentTest(unittest.TestCase):
    RATE = 16000

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def wav(self, name: str, samples: list[int], rate: int = RATE, width: int = 2) -> Path:
        path = self.tmp / name
        with wave.open(str(path), "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(width)
            w.setframerate(rate)
            if width == 2:
                w.writeframes(struct.pack(f"<{len(samples)}h", *samples))
            else:
                w.writeframes(bytes(samples))
        return path

    def tone(self, seconds: float, amplitude: int = 8000, freq: int = 440) -> list[int]:
        n = int(self.RATE * seconds)
        return [int(amplitude * math.sin(2 * math.pi * freq * i / self.RATE)) for i in range(n)]

    def test_silence_is_silent(self):
        self.assertTrue(is_silent(self.wav("zero.wav", [0] * self.RATE)))

    def test_very_quiet_noise_is_silent(self):
        self.assertTrue(is_silent(self.wav("quiet.wav", self.tone(1, amplitude=50))))

    def test_too_short_is_silent(self):
        self.assertTrue(is_silent(self.wav("short.wav", self.tone(0.1))))
        self.assertTrue(is_silent(self.wav("empty.wav", [])))

    def test_tone_is_not_silent(self):
        self.assertFalse(is_silent(self.wav("tone.wav", self.tone(1))))

    def test_tone_at_8khz_is_not_silent(self):
        n = 8000
        samples = [int(8000 * math.sin(2 * math.pi * 440 * i / n)) for i in range(n)]
        self.assertFalse(is_silent(self.wav("tone8k.wav", samples, rate=n)))

    def test_non_16bit_counts_as_silent(self):
        self.assertTrue(is_silent(self.wav("8bit.wav", [200, 50] * self.RATE, width=1)))

    def test_missing_file_is_silent(self):
        self.assertTrue(is_silent(self.tmp / "missing.wav"))

    def test_corrupt_files_are_silent(self):
        cases = {
            "empty_file.wav": b"",
            "garbage.wav": b"this is not a wav file at all" * 10,
            "truncated.wav": b"RIFF\x24\x00\x00\x00WAVEfm",
        }
        for name, data in cases.items():
            with self.subTest(name=name):
                path = self.tmp / name
                path.write_bytes(data)
                self.assertTrue(is_silent(path))

    def test_wav16_extension_is_read(self):
        # The agent records "wav16": the file name ends in .wav16, the content is a WAV
        self.assertFalse(is_silent(self.wav("turn.wav16", self.tone(1))))


if __name__ == "__main__":
    unittest.main()
