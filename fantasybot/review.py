"""Market review on the user's own criteria (read only).

Candidates: the league market, rivals' buyout clauses (opening in the next 48h,
and already open) and the user's own squad. Everything above `build_review` is
pure so it can be tested without network.
"""

from datetime import datetime, timedelta

from . import limits
from .matching import POS, match_name
from .sources import matchday
from .sources.lineups import probable_lineups
from .sources.market_trends import trends_index
from .strategy import rivals as rivals_mod
from .strategy import shield as shield_mod
from .strategy.captain import team_strength_index

# Weights of each factor. "experts" with no analysis is left out and the rest are
# rescaled. Any other missing datum counts as NEUTRAL, so that not knowing a
# player's starting chance never ranks him above one known to start.
WEIGHTS = {"titularidad": 30, "tendencia": 25, "puntos": 20,
           "expertos": 15, "calendario": 10}
COACH_POSITION = 5            # premium only: the user's leagues don't have it
NEUTRAL = 0.5
MIN_START_PROB = 50
UNAVAILABLE = {"injured": "lesionado", "suspended": "sancionado",
               "out_of_league": "fuera de LaLiga"}
GOOD_POINTS_PER_WEEK = 8      # average over the last 5 jornadas that scores 100%
TREND_FULL_SCALE = 10         # +/- % in 7 days that maps to 100% / 0%
MAX_CLAUSE_PENALTY = 15       # score points lost when a clause is >= 2x the value
MAX_VALUE_MISMATCH = 0.25     # trend row ignored if its value is this far from the API's
FREE_CLAUSES_SHOWN = 5
CLAUSE_WINDOW = timedelta(hours=48)
CLAUSE_LOCKOUT = timedelta(hours=24)
BID_REFERENCE_URL = "https://www.analiticafantasy.com/fantasy-la-liga/puja-ideal"


def _clamp(x, low=0.0, high=1.0):
    return max(low, min(high, x))


def _num(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def _parse(iso):
    try:
        return datetime.fromisoformat(iso)
    except (TypeError, ValueError):
        return None


def finished_weeks(week, count=5):
    """The last `count` jornadas already over, given the official `week/current`."""
    last = week["weekNumber"] - 1 if week.get("isLive") else week["weekNumber"]
    return [n for n in range(last - count + 1, last + 1) if n >= 1]


def recent_points(week_points, weeks):
    """Average points over `weeks`; a jornada without an entry scored 0."""
    if week_points is None or not weeks:
        return None
    by_week = {w.get("weekNumber"): _num(w.get("points")) for w in week_points}
    return sum(by_week.get(n, 0) for n in weeks) / len(weeks)


def schedule_ease(strength, calendars):
    """{team_id: 0..1}, higher = weaker rivals over the given jornadas."""
    rivals = {}
    for matches in calendars:
        for m in matches:
            home, away = str(m.get("localId")), str(m.get("visitorId"))
            if away in strength:
                rivals.setdefault(home, []).append(strength[away])
            if home in strength:
                rivals.setdefault(away, []).append(strength[home])
    return {team: 1 - sum(s) / len(s) for team, s in rivals.items()}


def trend_pct(row, market_value):
    """% value change over 7 days from a futbolfantasy row, or None."""
    if not row or not row.get("valor") or not row.get("valor7"):
        return None
    if market_value and abs(row["valor"] - market_value) / market_value > MAX_VALUE_MISMATCH:
        return None  # almost certainly a different player with a similar name
    return (row["valor"] - row["valor7"]) / row["valor7"] * 100


def score(prob, trend, points, ease, experts=None, overpay=0.0):
    """0..100 from the factors that have data; `overpay` is clause/value - 1."""
    factors = {
        "titularidad": None if prob is None else prob / 100,
        "tendencia": None if trend is None else
        _clamp(0.5 + trend / (2 * TREND_FULL_SCALE)),
        "puntos": None if points is None else _clamp(points / GOOD_POINTS_PER_WEEK),
        "expertos": experts,
        "calendario": ease,
    }
    known = {k: NEUTRAL if v is None else v for k, v in factors.items()
             if v is not None or k != "expertos"}
    total = sum(WEIGHTS[k] * v for k, v in known.items())
    result = 100 * total / sum(WEIGHTS[k] for k in known)
    result -= MAX_CLAUSE_PENALTY * _clamp(overpay)
    return round(max(result, 0.0), 1)


def suggested_bid(price, trend, player_score):
    """Own estimate for an auction: up to 15% over the price. Not yet validated."""
    rising = _clamp((trend or 0) / TREND_FULL_SCALE) * 0.05
    quality = _clamp((player_score - 60) / 40) * 0.10
    return int(round(price * (1 + rising + quality), -3))


def discard_reasons(status, prob, price, budget):
    out = []
    if status in UNAVAILABLE:
        out.append(UNAVAILABLE[status])
    if prob is not None and prob < MIN_START_PROB:
        out.append(f"titularidad {prob}%")
    if budget is not None and price > budget:
        out.append("no cabe en el saldo")
    return out


def sell_signals(trend, prob, status):
    out = []
    if trend is not None and trend < 0:
        out.append("el valor baja")
    if status in UNAVAILABLE:
        out.append(UNAVAILABLE[status])
    elif prob is not None and prob < MIN_START_PROB:
        out.append(f"titularidad {prob}%")
    return out


def next_gameweek_start(calendar):
    """First kickoff of a jornada's calendar, or None."""
    times = [t for t in (_parse(m.get("matchDate")) for m in calendar or []) if t]
    return min(times) if times else None


def assess(pm, price, ctx, kind):
    """Everything known about one player, scored. `ctx` holds the lookups."""
    info = ctx["lineups"] and match_name(pm.get("nickname", ""), pm.get("name", ""),
                                         ctx["lineups"])
    prob = info.get("prob") if info else None
    value = _num(pm.get("marketValue"))
    row = match_name(pm.get("nickname", ""), pm.get("name", ""), ctx["trends"])
    trend = trend_pct(row, value)
    points = recent_points(ctx["week_points"].get(str(pm.get("id"))), ctx["weeks"])
    ease = ctx["ease"].get(str(pm.get("teamId")))
    overpay = price / value - 1 if kind == "clausula" and value else 0.0
    return {
        "name": pm.get("nickname") or pm.get("name"),
        "pos": POS.get(int(_num(pm.get("positionId"))), "?"),
        "status": pm.get("playerStatus"),
        "prob": prob, "trend": trend, "points": points, "ease": ease,
        "value": int(value), "price": int(price), "overpay": overpay,
        "score": score(prob, trend, points, ease, overpay=overpay),
    }


def _is_coach(pm):
    return int(_num(pm.get("positionId"))) == COACH_POSITION


def _split(items, budget):
    """(accepted sorted by score, discarded) using the hard filters."""
    ok, out = [], []
    for it in items:
        reasons = discard_reasons(it["status"], it["prob"], it["price"], budget)
        if reasons:
            out.append({**it, "reasons": reasons})
        else:
            ok.append(it)
    ok.sort(key=lambda i: i["score"], reverse=True)
    return ok, out


def build_review(client, now=None):
    """Reads the league and returns the scored review. Never writes to the game."""
    now = now or datetime.now(matchday.SPAIN_TZ)
    lid, tid = client.default_ids()
    league = next((lg for lg in client.leagues() if str(lg["id"]) == str(lid)), {})
    team = client.team(lid, tid)
    market = client.market(lid)
    teams = client.league_teams(lid)
    players = client.all_players()
    week = client.current_week()
    upcoming = week["nextWeek"] if week.get("isLive") else week["weekNumber"]
    calendars = [client.calendar(n) for n in range(upcoming, upcoming + 3)]
    start = next_gameweek_start(calendars[0])
    if start and start <= now and not week.get("isLive"):
        upcoming += 1
        calendars = [client.calendar(n) for n in range(upcoming, upcoming + 3)]
        start = next_gameweek_start(calendars[0])

    warnings = []
    try:
        lineups = probable_lineups()
    except Exception:
        lineups = {}
        warnings.append("No pude leer las alineaciones probables: falta la titularidad.")
    try:
        trends = trends_index()
    except Exception:
        trends = {}
        warnings.append("No pude leer las tendencias de valor.")

    ctx = {
        "lineups": lineups, "trends": trends,
        "week_points": {str(p.get("id")): p.get("weekPoints") for p in players},
        "weeks": finished_weeks(week),
        "ease": schedule_ease(team_strength_index(players), calendars),
    }
    money = team["teamMoney"]
    budget = money - limits.min_balance()
    owned = {str(p["playerMaster"]["id"]) for p in team["players"]}

    on_sale = []
    for el in market:
        pm = el["playerMaster"]
        closes = _parse(el.get("expirationDate"))
        if str(pm["id"]) in owned or _is_coach(pm) or (closes and closes <= now):
            continue
        system = el.get("discr") == "marketPlayerLeague"
        price = _num(el.get("salePrice"))
        if system:
            price = max(price, _num(pm.get("marketValue")))
        it = assess(pm, price, ctx, "mercado")
        it["seller"] = "LaLiga" if system else "mánager"
        it["market_id"] = el.get("id")
        it["closes"] = el.get("expirationDate")
        it["suggested"] = (min(suggested_bid(price, it["trend"], it["score"]),
                               max(int(budget), int(price)))
                           if system else int(price))
        on_sale.append(it)

    soon, free = [], []
    for rival in teams:
        if str(rival.get("id")) == str(tid):
            continue
        for p in rival.get("players") or []:
            unlock = _parse(p.get("buyoutClauseLockedEndTime"))
            clause = _num(p.get("buyoutClause"))
            if (not clause or _is_coach(p["playerMaster"])
                    or (unlock and unlock > now + CLAUSE_WINDOW)):
                continue
            it = assess(p["playerMaster"], clause, ctx, "clausula")
            it["owner"] = (rival.get("manager") or {}).get("managerName")
            it["player_id"] = p["playerMaster"]["id"]
            it["unlock"] = unlock.isoformat() if unlock else None
            if unlock and unlock > now:
                it["in_lockout"] = bool(start and start - CLAUSE_LOCKOUT <= unlock < start)
                soon.append(it)
            else:
                free.append(it)

    squad = []
    for p in team["players"]:
        pm = p["playerMaster"]
        if _is_coach(pm):
            continue
        it = assess(pm, _num(pm.get("marketValue")), ctx, "plantilla")
        it["signals"] = sell_signals(it["trend"], it["prob"], it["status"])
        squad.append(it)

    shield = None
    try:
        rich = max((r.get("estimated_balance") or 0
                    for r in rivals_mod.analyze_rivals(client, lid)
                    if not r.get("is_me")), default=0)
        shield = shield_mod.shield_candidate(
            team, rich, now=now,
            gameweek_kickoff=start.isoformat() if start else None)
    except Exception:
        warnings.append("No pude calcular la recomendación de blindaje.")

    on_sale_ok, on_sale_out = _split(on_sale, budget)
    soon_ok, soon_out = _split(soon, budget)
    free_ok, _ = _split(free, budget)
    squad.sort(key=lambda i: (-len(i["signals"]), i["score"]))
    return {
        "league": (league.get("name") or str(lid)).strip(),
        "now": now.isoformat(), "money": money, "budget": budget,
        "gameweek": upcoming, "start": start.isoformat() if start else None,
        "warnings": warnings,
        "market": on_sale_ok, "market_discarded": on_sale_out,
        "clauses_soon": soon_ok, "clauses_soon_discarded": soon_out,
        "clauses_free": free_ok[:FREE_CLAUSES_SHOWN], "clauses_free_total": len(free),
        "squad": squad, "shield": shield,
    }


# --- text (terminal and Telegram) ---
DAYS = ["lun", "mar", "mié", "jue", "vie", "sáb", "dom"]


def _m(amount):
    return f"{amount / 1_000_000:.1f}".replace(".", ",") + " M"


def _when(value):
    dt = value if isinstance(value, datetime) else _parse(value)
    if not dt:
        return "?"
    dt = dt.astimezone(matchday.SPAIN_TZ)
    return f"{DAYS[dt.weekday()]} {dt.day}/{dt.month} {dt:%H:%M}"


def _facts(it):
    parts = ["tit. ?" if it["prob"] is None else f"tit. {it['prob']}%"]
    if it["trend"] is not None:
        parts.append(f"7d {it['trend']:+.1f}%")
    if it["points"] is not None:
        parts.append(f"{it['points']:.1f} pts/j")
    if it["ease"] is not None:
        parts.append("cal. " + ("fácil" if it["ease"] >= 0.6 else
                                "difícil" if it["ease"] <= 0.4 else "medio"))
    if it["status"] == "doubtful":
        parts.append("DUDA")
    return " · ".join(parts)


def format_review(r):
    out = [f"REVISIÓN — {r['league']}",
           f"Saldo {_m(r['money'])} · disponible {_m(r['budget'])} "
           f"(reserva {_m(r['money'] - r['budget'])})"]
    start = _parse(r["start"])
    if start:
        lock = start - CLAUSE_LOCKOUT
        out.append(f"J{r['gameweek']} empieza {_when(start)}")
        if lock <= _parse(r["now"]) < start:
            out.append("⛔ Cláusulas bloqueadas ahora (24 h antes de la jornada)")
        else:
            out.append(f"Cláusulas bloqueadas desde {_when(lock)}")
    out.append("Expertos: sin análisis todavía.")
    out += [f"⚠️ {w}" for w in r["warnings"]]

    out += ["", "— MERCADO —"]
    for i, it in enumerate(r["market"], 1):
        out.append(f"{i}. {it['name']} ({it['pos']}) · nota {it['score']:.0f}")
        out.append(f"   {_facts(it)}")
        label = "puja sugerida" if it["seller"] == "LaLiga" else "pide"
        out.append(f"   valor {_m(it['value'])} · {label} {_m(it['suggested'])} "
                   f"· cierra {_when(it['closes'])}")
    if not r["market"]:
        out.append("Nada cumple los filtros.")
    out.append(f"Descartados: {len(r['market_discarded'])}")

    out += ["", "— CLÁUSULAS QUE SE LIBERAN EN 48 H —"]
    for it in r["clauses_soon"]:
        out.append(f"• {it['name']} ({it['pos']}, de {it['owner']}) · nota {it['score']:.0f}")
        out.append(f"   {_facts(it)}")
        out.append(f"   cláusula {_m(it['price'])} ({it['overpay']:+.0%} sobre valor) "
                   f"· se libera {_when(it['unlock'])}")
        if it["in_lockout"]:
            out.append("   ⛔ se libera durante el bloqueo: no se podrá pagar entonces")
    for it in r["clauses_soon_discarded"]:
        out.append(f"✗ {it['name']} ({_m(it['price'])}): {', '.join(it['reasons'])}")
    if not r["clauses_soon"] and not r["clauses_soon_discarded"]:
        out.append("Ninguna.")

    out += ["", f"— MEJORES CLÁUSULAS YA LIBRES ({r['clauses_free_total']} en total) —"]
    for it in r["clauses_free"]:
        out.append(f"• {it['name']} ({it['pos']}, de {it['owner']}) · nota {it['score']:.0f}")
        out.append(f"   {_facts(it)}")
        out.append(f"   cláusula {_m(it['price'])} ({it['overpay']:+.0%} sobre valor)")
    if not r["clauses_free"]:
        out.append("Ninguna cumple los filtros.")

    out += ["", "— TU PLANTILLA —"]
    sell = [i for i in r["squad"] if len(i["signals"]) >= 2]
    watch = [i for i in r["squad"] if len(i["signals"]) == 1]
    for it in sell:
        out.append(f"🔻 Vender: {it['name']} ({_m(it['value'])}) — {', '.join(it['signals'])}")
    for it in watch:
        out.append(f"👀 {it['name']} ({_m(it['value'])}) — {it['signals'][0]}")
    if not sell and not watch:
        out.append("Sin señales de venta.")
    s = r["shield"]
    if s:
        out.append(f"🛡 Blindar (en la app): {s['nombre']} — valor {_m(s['value'])}, "
                   f"cláusula {_m(s['clause'])}")
    elif start:
        out.append(f"🛡 Blindaje: ventana desde {_when(start - timedelta(hours=72))}")

    out += ["", f"Puja ideal de referencia: {BID_REFERENCE_URL}",
            "La puja sugerida es una estimación propia aún sin validar."]
    return "\n".join(out)
