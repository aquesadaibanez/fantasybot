import unittest
from datetime import datetime

from fantasybot import review

NOW = datetime.fromisoformat("2026-11-29T18:00:00+01:00")


def pm(pid, name, pos=3, value=10_000_000, status="ok", team="1"):
    return {"id": pid, "nickname": name, "name": name, "positionId": pos,
            "marketValue": value, "playerStatus": status, "teamId": team}


def owned(master, clause, unlock):
    return {"playerMaster": master, "buyoutClause": clause,
            "buyoutClauseLockedEndTime": unlock, "isShielded": False,
            "playerTeamId": "t" + master["id"]}


class FakeClient:
    def __init__(self):
        self.mine = pm("1", "Propio")

    def default_ids(self):
        return "L", "T"

    def leagues(self):
        return [{"id": "L", "name": "Liga ", "team": {"id": "T"}}]

    def team(self, lid, tid):
        return {"teamMoney": 30_000_000,
                "players": [owned(self.mine, 20_000_000, "2026-12-30T00:00:00+01:00")]}

    def market(self, lid):
        def row(p, closes="2026-11-30T11:11:00+01:00"):
            return {"discr": "marketPlayerLeague", "id": "m" + p["id"],
                    "playerMaster": p, "salePrice": p["marketValue"],
                    "expirationDate": closes}
        return [row(pm("2", "Barato")),
                row(pm("3", "Caro", value=25_000_000)),
                row(pm("4", "Mister", pos=5)),
                row(pm("5", "Cerrado"), "2026-11-29T10:00:00+01:00"),
                row(pm("6", "Lesionado", status="injured"))]

    def league_teams(self, lid):
        return [{"id": "R", "manager": {"managerName": "Rival"}, "players": [
            owned(pm("7", "Pronto"), 12_000_000, "2026-11-30T11:00:00+01:00"),
            owned(pm("8", "Libre"), 12_000_000, "2026-11-01T00:00:00+01:00"),
            owned(pm("9", "Lejano"), 12_000_000, "2026-12-20T00:00:00+01:00"),
            owned(pm("10", "Bloqueado"), 12_000_000, "2026-12-01T12:00:00+01:00")]}]

    def all_players(self):
        return []

    def current_week(self):
        return {"weekNumber": 14, "nextWeek": 15, "isLive": True}

    def calendar(self, n):
        date = "2026-12-02T12:00:00+01:00" if n == 15 else "2027-03-01T12:00:00+01:00"
        return [{"localId": 1, "visitorId": 2, "matchDate": date}]


class BuildReviewTest(unittest.TestCase):
    def setUp(self):
        patches = [("probable_lineups", lambda: {}), ("trends_index", lambda: {})]
        for name, fake in patches:
            original = getattr(review, name)
            setattr(review, name, fake)
            self.addCleanup(setattr, review, name, original)
        original = review.rivals_mod.analyze_rivals
        review.rivals_mod.analyze_rivals = lambda c, l: []
        self.addCleanup(setattr, review.rivals_mod, "analyze_rivals", original)

    def test_sections_and_hard_filters(self):
        r = review.build_review(FakeClient(), now=NOW)
        self.assertEqual([i["name"] for i in r["market"]], ["Barato"])
        self.assertEqual(sorted(i["name"] for i in r["market_discarded"]),
                         ["Caro", "Lesionado"])  # over 30M - 10M reserve; injured
        self.assertEqual(sorted(i["name"] for i in r["clauses_soon"]), ["Bloqueado", "Pronto"])
        self.assertEqual([i["name"] for i in r["clauses_free"]], ["Libre"])
        self.assertEqual(r["gameweek"], 15)

    def test_lockout_flags_unlocks_in_the_last_24h(self):
        r = review.build_review(FakeClient(), now=NOW)
        flags = {i["name"]: i["in_lockout"] for i in r["clauses_soon"]}
        self.assertEqual(flags, {"Pronto": False, "Bloqueado": True})

    def test_text_renders(self):
        text = review.format_review(review.build_review(FakeClient(), now=NOW))
        self.assertIn("J15 empieza", text)
        self.assertNotIn("Mister", text)
        for line in ("REVISION — Liga", "💰 SALDO", "OPINION EXPERTOS", "- TITULAR: sin dato",
                     "- CLAUSULA: 12,0 M", "- LIBRE: lun 30/11 11:00", "- PUJA IDEAL:",
                     "- PARTIDO: equipo 2 (casa)"):
            self.assertIn(line, text)

    def test_information_only_talks_about_my_team(self):
        info = review.info_block(review.build_review(FakeClient(), now=NOW))
        for name in ("Barato", "Pronto", "Libre", "Bloqueado", "Caro", "Descartados"):
            self.assertNotIn(name, info)

    def test_advanced_matches_do_not_start_the_jornada(self):
        def match(date):
            return {"matchDate": date, "localId": 1, "visitorId": 2}
        calendar = [match("2026-12-02T19:00:00+01:00")] + [
            match(f"2027-02-0{d}T21:00:00+01:00") for d in (5, 6, 7)]
        advanced, main = review.split_calendar(calendar)
        self.assertEqual(len(advanced), 1)
        self.assertEqual(review.next_gameweek_start(calendar).month, 2)


class PureTest(unittest.TestCase):
    def test_daily_change_amounts(self):
        self.assertEqual(review._change(200_000), " (+200K)")
        self.assertEqual(review._change(-1_100_000), " (-1,1M)")
        self.assertEqual(review._change(999_800), " (+1,0M)")
        self.assertEqual((review._change(0), review._change(None)), ("", ""))
        row = {"valor": 10_200_000, "valor1": 10_000_000}
        self.assertEqual(review.daily_change(row, 10_200_000), 200_000)

    def test_owner_price_only_on_manager_listings(self):
        base = {"name": "X", "pos": "DEF", "status": "ok", "prob": 90, "change": 0,
                "value": 1_000_000, "price": 3_000_000, "ideal": 1_000_000,
                "match": None, "free_points": []}
        now = NOW
        self.assertIn("PIDE EL PROPIETARIO: 3,0 M",
                      review.player_block({**base, "seller": "mánager"}, now, "market"))
        self.assertNotIn("PIDE", review.player_block({**base, "seller": "LaLiga"}, now, "market"))

    def test_unknown_start_chance_is_neutral_not_ignored(self):
        self.assertLess(review.score(None, 5, 6, 0.5), review.score(90, 5, 6, 0.5))

    def test_missing_experts_do_not_penalise(self):
        self.assertEqual(review.score(100, 10, 8, 1.0), 100.0)

    def test_clause_overpay_lowers_the_score(self):
        self.assertEqual(review.score(100, 10, 8, 1.0, overpay=1.0), 85.0)

    def test_recent_points_counts_missed_jornadas_as_zero(self):
        weeks = review.finished_weeks({"weekNumber": 14, "isLive": True})
        self.assertEqual(weeks, [9, 10, 11, 12, 13])
        self.assertEqual(review.recent_points(
            [{"weekNumber": 13, "points": 10}, {"weekNumber": 14, "points": 99}], weeks), 2.0)

    def test_trend_ignores_a_namesake(self):
        self.assertIsNone(review.trend_pct({"valor": 1_000_000, "valor7": 900_000}, 9_000_000))

    def test_suggested_bid_stays_within_15_percent(self):
        self.assertEqual(review.suggested_bid(10_000_000, 50, 100), 11_500_000)
        self.assertEqual(review.suggested_bid(10_000_000, -5, 40), 10_000_000)

    def test_sell_needs_signals(self):
        self.assertEqual(len(review.sell_signals(-2, 20, "ok")), 2)
        self.assertEqual(review.sell_signals(3, 90, "ok"), [])
