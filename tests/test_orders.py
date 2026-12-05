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
        self.listing = {"id": "m1", "expirationDate": iso(close),
                        "playerMaster": {"marketValue": value}}
        self.extra = extra or []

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
        self.assertAlmostEqual(self.waits[0], 25, delta=2)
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
