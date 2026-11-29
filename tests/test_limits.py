import os
import unittest
from unittest import mock

from fantasybot import api, limits


class FakeClient(api.FantasyClient):
    def __init__(self, money=30_000_000, market=()):
        self.tokens = {"id_token": "x"}
        self.money, self._market, self.sent = money, list(market), []

    def leagues(self):
        return [{"id": "L", "team": {"id": "T"}}]

    def team(self, lid, tid):
        return {"teamMoney": self.money}

    def market(self, lid):
        return self._market

    def _do(self, method, path, body, retry_on_401):
        self.sent.append((method, body))
        return {}


def env(**values):
    clean = {k: v for k, v in os.environ.items() if not k.startswith("FANTASYBOT_")}
    return mock.patch.dict(os.environ, {**clean, **values}, clear=True)


class LimitsTest(unittest.TestCase):
    def test_writes_are_disabled_by_default(self):
        fc = FakeClient()
        with env():
            for call in (lambda: fc.make_bid("L", "1", 1), lambda: fc.sell_player("L", "1", 1),
                         lambda: fc.pay_buyout_clause("L", "1", 1),
                         lambda: fc.update_lineup("T", {})):
                with self.assertRaises(api.FantasyError):
                    call()
        self.assertEqual(fc.sent, [])

    def test_minimum_balance_counts_pending_bids(self):
        fc = FakeClient(market=[{"id": "9", "bid": {"money": 15_000_000}}])
        with env(FANTASYBOT_ALLOW_WRITES="1"):
            fc.make_bid("L", "1", 5_000_000)  # leaves exactly 10M
            with self.assertRaises(api.FantasyError):
                fc.make_bid("L", "1", 5_000_001)
            with self.assertRaises(api.FantasyError):
                fc.pay_buyout_clause("L", "p", 6_000_000)
            fc.modify_bid("L", "9", "b", 20_000_000)  # replaces its own 15M
        self.assertEqual(len(fc.sent), 2)

    def test_unknown_pending_shape_fails_closed(self):
        with self.assertRaises(limits.LimitError):
            limits.pending_money([{"id": "1", "bid": {"amount": 5}}])
