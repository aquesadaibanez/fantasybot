import os
import unittest
from datetime import datetime, timedelta
from unittest import mock

from fantasybot import orders, telegram_bot
from tests.test_telegram_bot import FakeIO, buttons, fake_review, press, update

NOW = datetime.fromisoformat("2026-11-29T18:00:00+01:00")


class FakeClient:
    def __init__(self, clause=2_000_000, value=1_000_000, fail=None):
        self.clause, self.value, self.fail, self.writes = clause, value, fail, []

    def market(self, lid):
        return [{"id": "m1", "salePrice": self.value,
                 "playerMaster": {"marketValue": self.value}}]

    def league_teams(self, lid):
        return [{"players": [{"playerTeamId": "pt50", "buyoutClause": self.clause,
                              "buyoutClauseLockedEndTime": None}]}]

    def current_week(self):
        return {"weekNumber": 14, "nextWeek": 15, "isLive": True}

    def calendar(self, n):
        return [{"matchDate": "2026-12-04T21:00:00+01:00", "localId": 1, "visitorId": 2}]

    def make_bid(self, lid, market_id, amount):
        if self.fail:
            raise self.fail
        self.writes.append(("bid", market_id, amount))

    def pay_buyout_clause(self, lid, ptid, amount):
        self.writes.append(("clause", ptid, amount))


def writes(value):
    return mock.patch.dict(os.environ, {"FANTASYBOT_ALLOW_WRITES": value})


def review():
    r = fake_review()
    r.update(league_id="L", start="2026-12-04T21:00:00+01:00")
    r["market"][0].update(market_id="m1", closes="2026-11-30T11:00:00+01:00",
                          price=1_000_000, ideal=1_200_000)
    r["clauses_free"][0].update(player_team_id="pt50", ideal=2_000_000)
    return r


def order(**extra):
    base = {"id": "a", "league_id": "L", "kind": "auction", "name": "X",
            "player_id": "1", "market_id": "m1", "player_team_id": "pt50",
            "ideal": 1_000_000, "amount": 2_000_000, "run_at": NOW.isoformat(),
            "deadline": None, "status": "scheduled", "note": "", "live": True}
    return {**base, **extra}


class OrderTest(unittest.TestCase):
    def test_amounts(self):
        for text, want in (("21,5M", 21_500_000), ("800k", 800_000),
                           ("21.500.000", 21_500_000), ("1500000", 1_500_000),
                           ("21,5", None), ("50", None), ("mucho", None)):
            self.assertEqual(orders.parse_amount(text), want, text)

    def test_auction_is_scheduled_just_before_close(self):
        r = review()
        o, why = orders.build_order("mer", r["market"][0], 1_100_000, r, NOW, "L")
        self.assertIsNone(why)
        self.assertEqual(o["run_at"], "2026-11-30T10:58:00+01:00")
        self.assertIsNone(orders.build_order("mer", r["market"][0], 900_000, r, NOW, "L")[0])

    def test_clause_inside_the_lockout_is_rejected(self):
        r = review()
        item = {**r["clauses_free"][0], "unlock": "2026-12-04T10:00:00+01:00"}
        self.assertIn("bloqueo", orders.build_order("48h", item, 1, r, NOW, "L")[1])

    def test_changes_in_the_game_stop_the_write(self):
        with writes("1"):
            for o, client in ((order(), FakeClient(value=3_000_000)),
                              (order(kind="clause"), FakeClient(clause=2_500_000)),
                              (order(market_id="otro"), FakeClient())):
                self.assertEqual(orders.execute(o, client, NOW)[0], "failed")
                self.assertEqual(client.writes, [])

    def test_dry_run_unless_enabled_at_confirmation_and_now(self):
        for flag, live in (("0", True), ("1", False)):
            client = FakeClient()
            with writes(flag):
                self.assertEqual(orders.execute(order(live=live), client, NOW)[0], "simulated")
            self.assertEqual(client.writes, [])

    def test_timeout_is_unknown_and_never_retried(self):
        store = [order()]
        with writes("1"):
            for _ in range(3):
                orders.run_due(lambda: FakeClient(fail=TimeoutError()), NOW,
                               lambda: store, lambda o: None, lambda t: None)
        self.assertEqual(store[0]["status"], "unknown")

    def test_late_order_expires_and_crashed_one_is_not_rerun(self):
        store = [order(deadline=(NOW - timedelta(minutes=1)).isoformat()),
                 order(id="b", status="running")]
        client = FakeClient()
        with writes("1"):
            orders.recover(lambda: store, lambda o: None, lambda t: None)
            orders.run_due(lambda: client, NOW, lambda: store, lambda o: None, lambda t: None)
        self.assertEqual([o["status"] for o in store], ["expired", "unknown"])
        self.assertEqual(client.writes, [])


class BotOrderTest(unittest.TestCase):
    def setUp(self):
        self.io, self.selection, self.store = FakeIO(), {}, []
        self.client, self.now = FakeClient(), NOW

        def save(s):
            self.selection = dict(s)

        def save_orders(o):
            self.store = [dict(x) for x in o]

        self.bot = telegram_bot.Bot(
            "7", self.io, log=lambda m: None, review=review,
            load=lambda: dict(self.selection), save=save,
            load_orders=lambda: [dict(x) for x in self.store], save_orders=save_orders,
            client=lambda: self.client, clock=lambda: self.now)
        self.bot.handle(update("/revisar"))

    def plan(self):
        self.bot.handle(press("p"))
        return buttons(self.io.edited[-1][1])

    def test_confirming_runs_once(self):
        with writes("1"):
            self.bot.handle(press("t:lib:TODOS:0:50"))
            confirm = next(d for d in self.plan() if d.startswith("ok:"))
            self.assertEqual(self.client.writes, [])  # showing a plan sends nothing
            self.bot.handle(press(confirm))
            self.bot.handle(press(confirm))
        self.assertEqual(self.client.writes, [("clause", "pt50", 2_000_000)])
        self.assertEqual(self.selection, {})

    def test_plan_expires(self):
        with writes("1"):
            self.bot.handle(press("t:lib:TODOS:0:50"))
            confirm = next(d for d in self.plan() if d.startswith("ok:"))
            self.now = NOW + timedelta(minutes=6)
            self.bot.handle(press(confirm))
        self.assertEqual(self.client.writes, [])

    def test_overpriced_needs_a_second_yes_and_waits_for_close(self):
        with writes("1"):
            self.bot.handle(press("t:mer:TODOS:0:1"))
            self.bot.handle(press("e:mer:1"))
            self.bot.handle(update("3M"))
            confirm = next(d for d in self.plan() if d.startswith("ok:"))
            self.bot.handle(press(confirm))
            self.assertEqual(self.store, [])
            second = next(d for d in buttons(self.io.edited[-1][1]) if d.startswith("ok2:"))
            self.bot.handle(press(second))
            self.assertEqual(self.client.writes, [])
            self.now = datetime.fromisoformat("2026-11-30T10:58:00+01:00")
            self.bot.tick()
        self.assertEqual(self.client.writes, [("bid", "m1", 3_000_000)])

    def test_rehearsal_sends_nothing_and_keeps_the_selection(self):
        with writes("0"):
            self.bot.handle(press("t:lib:TODOS:0:50"))
            self.bot.handle(press(next(d for d in self.plan() if d.startswith("ok:"))))
        self.assertEqual(self.client.writes, [])
        self.assertEqual(self.store[0]["status"], "simulated")
        self.assertIn("lib:50", self.selection)

    def test_over_budget_cannot_be_confirmed(self):
        self.bot.handle(press("t:mer:TODOS:0:1"))
        self.bot.handle(press("e:mer:1"))
        self.bot.handle(update("25M"))
        self.assertFalse([d for d in self.plan() if d.startswith("ok")])

    def test_a_scheduled_order_can_be_cancelled(self):
        with writes("1"):
            self.bot.handle(press("t:mer:TODOS:0:1"))
            self.bot.handle(press(next(d for d in self.plan() if d.startswith("ok:"))))
            self.bot.handle(press("c:" + self.store[0]["id"]))
            self.now = datetime.fromisoformat("2026-11-30T10:58:00+01:00")
            self.bot.tick()
        self.assertEqual(self.store[0]["status"], "cancelled")
        self.assertEqual(self.client.writes, [])
