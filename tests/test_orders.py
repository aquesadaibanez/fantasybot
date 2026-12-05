import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

from fantasybot import guard, orders, telegram
from fantasybot.api import FantasyClient, FantasyError


def iso(seconds):
    return (datetime.now(timezone.utc) + timedelta(seconds=seconds)).isoformat()


class FakeClient:
    def __init__(self, money=20_000_000, close=40, value=1_000_000, extra=None):
        self.money, self.bids, self.sales = money, [], []
        self.listing = {"id": "m1", "discr": "marketPlayerLeague", "expirationDate": iso(close + 2),
                        "playerMaster": {"marketValue": value}}
        self.extra = extra or []

        # by default the gameweek starts soon after the close: last market
        self.gameweek = [iso(3 * 3600)]

    def current_week(self):
        return {"weekNumber": 15, "nextWeek": 16}

    def calendar(self, number):
        return [{"matchDate": d} for d in self.gameweek]

    def default_ids(self):
        return "l", "t"

    def team(self, *_):
        return {"teamMoney": self.money}

    def market(self, *_):
        return [self.listing] + self.extra

    def make_bid(self, league, market_id, amount):
        assert guard.is_open()
        self.bids.append((market_id, amount))

    def sell_player(self, league, player, amount):
        assert guard.is_open()
        self.sales.append((player, amount))


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        for patch in (mock.patch.object(orders, "PATH", os.path.join(tmp.name, "o.json")),
                      mock.patch.object(orders.events, "emit"),
                      mock.patch.dict(os.environ, {"FANTASYBOT_MIN_BALANCE": "5000000"})):
            patch.start()
            self.addCleanup(patch.stop)
        self.alerts, self.waits = [], []

    def run_due(self, client):
        orders.run_due(client, self.alerts.append, sleep=self.waits.append)

    def bid(self, amount=2_000_000, close=40):
        return orders.propose("bid", "m1", amount, "Jugador", due=iso(close))


class OrdersTest(Base):
    def test_real_client_writes_are_blocked(self):
        client = FantasyClient.__new__(FantasyClient)
        for call in (lambda: client.make_bid("l", "m", 1), lambda: client.sell_player("l", "p", 1),
                     lambda: client.pay_buyout_clause("l", "p", 1),
                     lambda: client.cancel_bid("l", "m", "b")):
            self.assertRaises(FantasyError, call)

    def test_unconfirmed_never_runs(self):
        client = FakeClient()
        self.bid()
        self.run_due(client)
        self.assertEqual(client.bids, [])

    def test_confirmed_bid_sends_exact_amount_15s_before_close(self):
        client = FakeClient(close=40)
        order = self.bid(close=40)
        orders.confirm(client, order["id"])
        self.run_due(client)
        self.assertEqual(client.bids, [("m1", 2_000_000)])
        self.assertAlmostEqual(self.waits[0], 27, delta=2)
        self.assertEqual(orders.get(order["id"])["status"], "done")
        self.assertEqual(self.alerts, [])
        self.run_due(client)
        self.assertEqual(len(client.bids), 1)

    def test_waits_while_close_is_far(self):
        client = FakeClient(close=3600)
        orders.confirm(client, self.bid(close=3600)["id"])
        self.run_due(client)
        self.assertEqual(client.bids, [])

    def test_minimum_balance_counts_all_confirmed_and_live_bids(self):
        client = FakeClient(money=10_000_000)
        orders.confirm(client, self.bid(3_000_000)["id"])
        second = orders.propose("bid", "m2", 2_500_000, "Otro", due=iso(40))
        self.assertRaises(orders.OrderError, orders.confirm, client, second["id"])
        client = FakeClient(money=10_000_000, extra=[{"id": "x", "bid": {"money": 4_000_000}}])
        third = orders.propose("bid", "m3", 2_500_000, "Más", due=iso(40))
        self.assertRaises(orders.OrderError, orders.confirm, client, third["id"])

    def test_earlier_markets_may_go_negative(self):
        client = FakeClient(money=1_000_000)
        client.gameweek = [iso(3 * 86400)]
        orders.confirm(client, self.bid(8_000_000)["id"])
        self.run_due(client)
        self.assertEqual(client.bids, [("m1", 8_000_000)])

    def test_unknown_gameweek_keeps_the_limit(self):
        client = FakeClient(money=1_000_000)
        client.gameweek = []
        order = self.bid(8_000_000)
        self.assertRaises(orders.OrderError, orders.confirm, client, order["id"])

    def test_gameweek_start_is_the_main_block(self):
        at = lambda day, hour: datetime(2026, 8, day, hour, tzinfo=timezone.utc)
        advanced = [at(3, 21), at(15, 19), at(16, 17), at(16, 19)]
        self.assertEqual(orders.main_block_start(advanced), at(15, 19))
        postponed = [at(15, 19), at(15, 21), at(16, 17), at(17, 21), at(19, 21),
                     at(25, 21), at(26, 21), at(27, 20)]
        self.assertEqual(orders.main_block_start(postponed), at(15, 19))

    def test_low_balance_warning_only_once_and_only_the_day_before(self):
        now = datetime(2026, 12, 10, 10, 0, tzinfo=timezone.utc)
        client = FakeClient(money=2_000_000)
        client.listing["expirationDate"] = "2026-12-10T11:11:00+00:00"
        client.gameweek = ["2026-12-11T21:00:00+00:00"]
        warning = orders.low_balance_warning(client, now)
        self.assertIn("2.000.000 €", warning[1])
        self.assertIsNone(orders.low_balance_warning(client, now - timedelta(days=1)))
        client.money = 9_000_000
        self.assertIsNone(orders.low_balance_warning(client, now))
        client.money = 2_000_000
        orders.mark_warned(warning[0])
        self.assertIsNone(orders.low_balance_warning(client, now))

    def test_only_the_last_daily_close_is_limited(self):
        close = datetime(2026, 12, 10, 11, 11, tzinfo=timezone.utc)
        market = [{"discr": "marketPlayerLeague", "expirationDate": close.isoformat()}]
        kickoff = datetime(2026, 12, 12, 21, 0, tzinfo=timezone.utc)
        day = timedelta(days=1)
        self.assertFalse(orders.floor_applies(market, close, kickoff))
        self.assertFalse(orders.floor_applies(market, close + day, kickoff))
        self.assertTrue(orders.floor_applies(market, close + 2 * day, kickoff))
        # an offer expiring mid-afternoon belongs to the next day's market
        self.assertTrue(orders.floor_applies(market, close + day + timedelta(hours=4), kickoff))
        self.assertFalse(orders.floor_applies(market, close + 3 * day, kickoff))

    def test_unreadable_live_bid_fails_closed(self):
        self.assertRaises(orders.OrderError, orders.live_bids, [{"bid": True}])

    def test_value_above_amount_is_skipped_with_alert(self):
        client = FakeClient(value=3_000_000)
        orders.confirm(client, self.bid(2_000_000)["id"])
        self.run_due(client)
        self.assertEqual(client.bids, [])
        self.assertEqual(len(self.alerts), 1)

    def test_sale_needs_confirmation(self):
        client = FakeClient()
        order = orders.propose("sale", "p9", 4_000_000, "Venta")
        self.run_due(client)
        self.assertEqual(client.sales, [])
        orders.confirm(client, order["id"])
        self.run_due(client)
        self.assertEqual(client.sales, [("p9", 4_000_000)])


class BotTest(Base):
    def setUp(self):
        super().setUp()
        self.sent = []
        self.client = FakeClient()
        self.bot = telegram.Bot("token", "7", client_factory=lambda: self.client,
                                call=lambda m, **p: self.sent.append((m, p)))

    def press(self, user, data, chat="private"):
        self.bot.handle({"callback_query": {"id": "1", "from": {"id": user}, "data": data,
                                            "message": {"chat": {"type": chat}}}})

    def test_strangers_and_groups_are_ignored(self):
        order = self.bid()
        self.press(8, f"ok:{order['id']}")
        self.press(7, f"ok:{order['id']}", chat="group")
        self.assertEqual(orders.get(order["id"])["status"], "proposed")
        self.assertEqual(self.sent, [])

    def test_change_amount_then_confirm(self):
        order = self.bid()
        self.press(7, f"amt:{order['id']}")
        self.bot.handle({"message": {"from": {"id": 7}, "chat": {"type": "private"},
                                     "text": "2,5M"}})
        self.press(7, f"ok:{order['id']}")
        saved = orders.get(order["id"])
        self.assertEqual((saved["amount"], saved["status"]), (2_500_000, "confirmed"))

    def test_parse_amount(self):
        self.assertEqual(telegram.parse_amount("12.500.000 €"), 12_500_000)
        self.assertIsNone(telegram.parse_amount("12.5"))


if __name__ == "__main__":
    unittest.main()
