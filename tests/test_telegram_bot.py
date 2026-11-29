import unittest

from fantasybot import auth, telegram_bot


def update(text, user=7, chat_type="private"):
    return {"update_id": 1, "message": {"text": text, "from": {"id": user},
                                        "chat": {"id": user, "type": chat_type}}}


class BotTest(unittest.TestCase):
    def run_update(self, upd, allowed="7"):
        sent, logged = [], []
        telegram_bot.handle(upd, allowed, lambda c, t: sent.append(t), log=logged.append,
                            status=lambda: "ESTADO", review=lambda: "REVISION")
        return sent, logged

    def test_commands(self):
        self.assertEqual(self.run_update(update("/estado"))[0], ["ESTADO"])
        self.assertEqual(self.run_update(update("/revisar@mi_bot"))[0][-1], "REVISION")
        self.assertIn("No entiendo", self.run_update(update("rm -rf /"))[0][0])

    def test_strangers_and_groups_are_ignored(self):
        self.assertEqual(self.run_update(update("/revisar", user=8))[0], [])
        self.assertEqual(self.run_update(update("/revisar", chat_type="group"))[0], [])

    def test_without_configured_user_nothing_is_answered(self):
        sent, logged = self.run_update(update("/revisar"), allowed=None)
        self.assertEqual(sent, [])
        self.assertIn("TELEGRAM_USER_ID=7", logged[0])

    def test_chunks_respect_the_limit(self):
        parts = telegram_bot.chunks("a" * 25 + "\n" + "b" * 5, size=10)
        self.assertTrue(all(len(p) <= 10 for p in parts))
        self.assertEqual("".join(parts).replace("\n", ""), "a" * 25 + "b" * 5)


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
