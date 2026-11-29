import os
import tempfile
import unittest

from fantasybot import auth, telegram_bot


def update(text, user=7, chat_type="private"):
    return {"update_id": 1, "message": {"text": text, "from": {"id": user},
                                        "chat": {"id": user, "type": chat_type}}}


def press(data, user=7):
    return {"callback_query": {"id": "c", "data": data, "from": {"id": user},
                               "message": {"message_id": 5,
                                           "chat": {"id": user, "type": "private"}}}}


def player(pid, name, pos="DEF"):
    return {"id": pid, "name": name, "pos": pos, "status": "ok", "prob": 90,
            "trend": 5.0, "value": 1_000_000, "price": 2_000_000, "ideal": 1_500_000,
            "match": None, "free_points": [], "in_lockout": False, "unlock": None,
            "clause": 2_000_000, "signals": [], "closes": None, "seller": "LaLiga",
            "change": 200_000, "team_id": "1"}


def fake_review():
    return {"league": "Liga", "now": "2026-11-29T18:00:00+01:00", "start": None,
            "money": 30_000_000, "budget": 20_000_000, "gameweek": 15,
            "market": [player(str(i), f"J{i}", "MED" if i == 3 else "DEF")
                       for i in range(1, 13)],
            "clauses_soon": [], "clauses_free": [player("50", "Libre")], "squad": [],
            "market_discarded": [], "clauses_soon_discarded": [], "warnings": [],
            "advanced": [], "shield": None}


class FakeIO:
    def __init__(self):
        self.sent, self.edited, self.answers = [], [], []

    def send(self, chat, text, keyboard=None):
        self.sent.append((text, keyboard))

    def edit(self, chat, message, text, keyboard=None):
        self.edited.append((text, keyboard))

    def answer(self, callback, text=None):
        self.answers.append(text)


def buttons(keyboard):
    return [b["callback_data"] for row in keyboard for b in row]


class BotTest(unittest.TestCase):
    def make(self, allowed="7"):
        self.io, self.logged, self.saved = FakeIO(), [], {}

        def save(selection):
            self.saved = dict(selection)

        return telegram_bot.Bot(allowed, self.io, log=self.logged.append,
                                status=lambda: "ESTADO", review=fake_review,
                                load=lambda: dict(self.saved), save=save)

    def test_commands(self):
        bot = self.make()
        bot.handle(update("/estado"))
        self.assertEqual(self.io.sent[-1][0], "ESTADO")
        bot.handle(update("/revisar@mi_bot"))
        self.assertIn("v:mer:TODOS:0", buttons(self.io.sent[-1][1]))
        bot.handle(update("rm -rf /"))
        self.assertIn("No entiendo", self.io.sent[-1][0])

    def test_sections_page_and_filter(self):
        bot = self.make()
        bot.handle(update("/revisar"))
        bot.handle(press("v:mer:TODOS:0"))
        text, keyboard = self.io.edited[-1]
        self.assertIn("J10 (DEF)", text)
        self.assertNotIn("J11", text)
        self.assertIn("v:mer:TODOS:1", buttons(keyboard))
        bot.handle(update("/mercado med"))
        self.assertIn("1 jugadores", self.io.sent[-1][0])

    def test_selecting_players_and_their_joint_cost(self):
        bot = self.make()
        bot.handle(update("/revisar"))
        bot.handle(press("t:mer:TODOS:0:1"))
        bot.handle(press("t:lib:TODOS:0:50"))
        self.assertEqual(sorted(self.saved), ["lib:50", "mer:1"])
        bot.handle(press("v:sel:TODOS:0"))
        self.assertIn("3,5 M", self.io.edited[-1][0])  # ideal bid + clause
        bot.handle(press("t:mer:TODOS:0:1"))
        bot.handle(press("x:lib:50"))
        self.assertEqual(self.saved, {})

    def test_buttons_after_a_restart_ask_for_a_new_review(self):
        self.make().handle(press("v:mer:TODOS:0"))
        self.assertIn("/revisar", self.io.answers[-1])
        self.assertEqual(self.io.edited, [])

    def test_strangers_and_groups_are_ignored(self):
        bot = self.make()
        bot.handle(update("/revisar", user=8))
        bot.handle(update("/revisar", chat_type="group"))
        bot.handle(press("t:mer:TODOS:0:1", user=8))
        self.assertEqual((self.io.sent, self.io.answers, self.saved), ([], [], {}))

    def test_without_configured_user_nothing_is_answered(self):
        self.make(allowed=None).handle(update("/revisar"))
        self.assertEqual(self.io.sent, [])
        self.assertIn("TELEGRAM_USER_ID=7", self.logged[0])

    def test_callback_data_fits_telegram_limit(self):
        bot = self.make()
        bot.handle(update("/revisar"))
        bot.handle(press("v:mer:TODOS:0"))
        for _, keyboard in self.io.sent[-1:] + self.io.edited:
            self.assertTrue(all(len(d.encode()) <= 64 for d in buttons(keyboard)))

    def test_chunks_respect_the_limit(self):
        parts = telegram_bot.chunks("a" * 25 + "\n" + "b" * 5, size=10)
        self.assertTrue(all(len(p) <= 10 for p in parts))
        self.assertEqual("".join(parts).replace("\n", ""), "a" * 25 + "b" * 5)


class SingleInstanceTest(unittest.TestCase):
    def test_second_bot_is_refused(self):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "bot.lock")
            first = telegram_bot.single_instance(path)
            with self.assertRaises(telegram_bot.TelegramError):
                telegram_bot.single_instance(path)
            first.close()


class ClipboardLoginTest(unittest.TestCase):
    URL = "authredirect://com.lfp.laligafantasy/?state=s1&code=a.b.c.d.e"

    def test_extracts_the_url_from_the_console_line(self):
        line = f"Failed to launch '{self.URL}' because the scheme does not"
        self.assertEqual(auth.redirect_from_text(line, "s1"), self.URL)

    def test_rejects_truncated_incomplete_or_stale(self):
        for text, state in (("nada", "s1"), (self.URL.replace("b.c", "b…c"), "s1"),
                            (self.URL.replace(".c.d.e", ""), "s1"), (self.URL, "otro")):
            with self.assertRaises(auth.AuthError):
                auth.redirect_from_text(text, state)
