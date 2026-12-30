"""Linking the bot in a real terminal, with a made-up Telegram."""

import sys

from tests.terminal import TerminalCase, folder

PROGRAM = """
import pathlib, sys, time
import tests
from app.setup import owner
sent = []
def request(api, method, fields):
    sent.append(fields)
place = pathlib.Path(sys.argv[1]) / "owner.local.json"
steps = lambda language: ["Next", "1. go on"]
registration = owner.OwnerRegistration("", request, place, next_steps=steps)
registration.open("test_bot")
def say(text):
    chat = {"id": 7, "type": "private"}
    user = {"id": 7, "language_code": "zh-hant"}
    registration.handle_update({"message": {"chat": chat, "from": user, "text": text}})
time.sleep(1)
first = registration.code
for _ in range(owner.MAX_FAILURES):
    say("/start wrong")
time.sleep(1)
print("CODES", first, registration.code)
say("/start " + first)
say("/start " + registration.code)
print("ANSWERS", len(sent), registration.owner)
time.sleep(3)
print("works")
"""


class OwnerScreenTest(TerminalCase):
    def test_linking_replaces_the_code_with_the_next_steps(self):
        for size in ((80, 24), (140, 34)):
            with self.subTest(size=size):
                self.start(
                    *(sys.executable, "-c", PROGRAM, str(folder(self))),
                    columns=size[0],
                    lines=size[1],
                    environment={"COLORTERM": "truecolor"},
                )
                self.assertEqual(self.ended(), 0)
                first, second = self.plain.split("CODES ", 1)[1].split()[:2]
                self.assertNotEqual(first, second)
                self.assertIn("ANSWERS 7 7", self.plain)
                end = self.output[self.output.rfind("ANSWERS") :]
                self.assertNotIn(second, end)
                for text in ("綁定完成", "@test_bot", "1. go on", "works"):
                    self.assertIn(text, end)
