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
FREE_CLAUSES_SHOWN = 15
LAST_GAMEWEEK = 38
ADVANCE_GAP = timedelta(days=5)   # matches this far apart are separate blocks
ADVANCE_HORIZON = timedelta(days=7)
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


def daily_change(row, market_value):
    """Euros gained or lost since yesterday from a futbolfantasy row, or None."""
    if not row or not row.get("valor") or not row.get("valor1"):
        return None
    if market_value and abs(row["valor"] - market_value) / market_value > MAX_VALUE_MISMATCH:
        return None  # namesake, as in trend_pct
    return row["valor"] - row["valor1"]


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


def split_calendar(calendar):
    """(advanced, main) matches of a jornada. Some jornadas play a few matches weeks
    early; those don't lock lineups or clauses, so only the main block sets the start."""
    dated = sorted(((_parse(m.get("matchDate")), m) for m in calendar or []
                    if _parse(m.get("matchDate"))), key=lambda x: x[0])
    if not dated:
        return [], []
    blocks = [[dated[0]]]
    for item in dated[1:]:
        if item[0] - blocks[-1][-1][0] > ADVANCE_GAP:
            blocks.append([])
        blocks[-1].append(item)
    main = max(range(len(blocks)), key=lambda i: len(blocks[i]))
    return ([m for b in blocks[:main] for _, m in b], [m for _, m in blocks[main]])


def next_gameweek_start(calendar):
    """First kickoff of a jornada's main block, or None."""
    main = split_calendar(calendar)[1]
    return _parse(main[0]["matchDate"]) if main else None


def advanced_matches(client, upcoming, first_calendar, now):
    """[(jornada, match)] played, or about to be played, ahead of their jornada."""
    found = [(upcoming, m) for m in split_calendar(first_calendar)[0]]
    for week in range(upcoming + 1, LAST_GAMEWEEK + 1):
        for m in client.calendar(week) or []:
            when = _parse(m.get("matchDate"))
            if when and when < now + ADVANCE_HORIZON:
                found.append((week, m))
    return sorted(found, key=lambda x: x[1]["matchDate"])


def fixtures_by_team(calendar, names):
    """{team_id: (rival name, "casa"|"fuera", kickoff)} for the jornada's main block."""
    out = {}
    for m in split_calendar(calendar)[1]:
        home, away = str(m.get("localId")), str(m.get("visitorId"))
        out[home] = (names.get(away, f"equipo {away}"), "casa", m.get("matchDate"))
        out[away] = (names.get(home, f"equipo {home}"), "fuera", m.get("matchDate"))
    return out


def team_names(squads):
    """{team_id: name}. Only squad reads carry names, so gather them from the league's."""
    names = {}
    for squad in squads:
        for p in squad.get("players") or []:
            team = (p.get("playerMaster") or {}).get("team") or {}
            if team.get("id") and team.get("name"):
                names[str(team["id"])] = team["name"]
    return names


def assess(pm, price, ctx, kind):
    """Everything known about one player, scored. `ctx` holds the lookups."""
    info = ctx["lineups"] and match_name(pm.get("nickname", ""), pm.get("name", ""),
                                         ctx["lineups"])
    prob = info.get("prob") if info else None
    value = _num(pm.get("marketValue"))
    row = match_name(pm.get("nickname", ""), pm.get("name", ""), ctx["trends"])
    trend = trend_pct(row, value)
    points = recent_points(ctx["week_points"].get(str(pm.get("id"))), ctx["weeks"])
    ease = ctx["ease"].get(str(pm.get("teamId") or (pm.get("team") or {}).get("id")))
    overpay = price / value - 1 if kind == "clausula" and value else 0.0
    team_id = str(pm.get("teamId") or (pm.get("team") or {}).get("id"))
    player_score = score(prob, trend, points, ease, overpay=overpay)
    return {
        "id": str(pm.get("id")),
        "change": daily_change(row, value),
        "team_id": team_id,
        "match": ctx["fixtures"].get(team_id),
        "free_points": ctx["free_points"].get(str(pm.get("id")), []),
        "ideal": suggested_bid(value, trend, score(prob, trend, points, ease)),
        "name": pm.get("nickname") or pm.get("name"),
        "pos": POS.get(int(_num(pm.get("positionId"))), "?"),
        "status": pm.get("playerStatus"),
        "prob": prob, "trend": trend, "points": points, "ease": ease,
        "value": int(value), "price": int(price), "overpay": overpay,
        "score": player_score,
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

    advanced = advanced_matches(client, upcoming, calendars[0], now)
    squads = [client.team(lid, str(t["id"])) for t in teams]
    names = team_names(squads + [team])
    week_points = {str(p.get("id")): p.get("weekPoints") for p in players}
    free_points = {}
    for number, m in advanced:
        if _parse(m["matchDate"]) >= now:
            continue
        sides = {str(m.get("localId")), str(m.get("visitorId"))}
        for p in players:
            if str(p.get("teamId")) in sides:
                for w in p.get("weekPoints") or []:
                    if w.get("weekNumber") == number:
                        free_points.setdefault(str(p.get("id")), []).append(
                            (number, w.get("points")))

    ctx = {
        "fixtures": fixtures_by_team(calendars[0], names),
        "free_points": free_points,
        "lineups": lineups, "trends": trends,
        "week_points": week_points,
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
            it["player_team_id"] = p.get("playerTeamId")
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
        it["clause"] = int(_num(p.get("buyoutClause")))
        it["unlock"] = p.get("buyoutClauseLockedEndTime")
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
        "league": (league.get("name") or str(lid)).strip(), "league_id": str(lid),
        "now": now.isoformat(), "money": money, "budget": budget,
        "gameweek": upcoming, "start": start.isoformat() if start else None,
        "warnings": warnings,
        "market": on_sale_ok, "market_discarded": on_sale_out,
        "clauses_soon": soon_ok, "clauses_soon_discarded": soon_out,
        "clauses_free": free_ok[:FREE_CLAUSES_SHOWN], "clauses_free_total": len(free),
        "squad": squad, "shield": shield,
        "advanced": [{"gameweek": n, "date": m["matchDate"],
                      "teams": [str(m.get("localId")), str(m.get("visitorId"))],
                      "home": names.get(str(m.get("localId")), "?"),
                      "away": names.get(str(m.get("visitorId")), "?")}
                     for n, m in advanced],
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


def _trend_icon(change):
    if change is None:
        return "❔"
    if not change:
        return "➡️"
    return "📈" if change > 0 else "📉"


def _change(change):
    """" (+200K)" / " (-1,1M)", or "" when it didn't move or is unknown."""
    if not change:
        return ""
    sign, size = "+" if change > 0 else "-", abs(change)
    if size >= 999_500:
        return f" ({sign}{size / 1_000_000:.1f}M)".replace(".", ",")
    return f" ({sign}{max(1, round(size / 1000))}K)"


def player_block(it, now, kind):
    """One player block in the user's layout; `kind` decides the extra lines."""
    start = "sin dato" if it["prob"] is None else f"{it['prob']}%"
    if it["status"] in UNAVAILABLE:
        start += f" ({UNAVAILABLE[it['status']]})"
    elif it["status"] == "doubtful":
        start += " (duda)"
    out = [f"{_trend_icon(it['change'])} {it['name']} ({it['pos']})",
           f"- TITULAR: {start}",
           f"- VALOR ACTUAL: {_m(it['value'])}{_change(it['change'])}"]
    if kind == "market" and it["seller"] != "LaLiga":
        out.append(f"- PIDE EL PROPIETARIO: {_m(it['price'])}")
    if kind in ("soon", "free"):
        out.append(f"- CLAUSULA: {_m(it['price'])}")
    if kind == "squad":
        out.append(f"- CLAUSULA: {_m(it['clause'])}")
    if kind in ("soon", "squad"):
        unlock = _parse(it["unlock"])
        label = _when(unlock) if unlock and unlock > now else "ya libre"
        if kind == "soon" and it["in_lockout"]:
            label += " ⛔ dentro del bloqueo"
        out.append(f"- LIBRE: {label}")
    out.append(f"- PUJA IDEAL: {_m(it['ideal'])}")
    match = it["match"]
    out.append(f"- PARTIDO: {match[0]} ({match[1]}) · {_when(match[2])}"
               if match else "- PARTIDO: sin dato")
    for number, points in it["free_points"]:
        out.append(f"- 🎁 PUNTOS J{number} ya jugada: {points}")
    return "\n".join(out)


def header_blocks(r):
    start = _parse(r["start"])
    head = [f"REVISION — {r['league']}", "", f"💰 SALDO: {_m(r['money'])}"]
    if start:
        head.append(f"📅 CALENDARIO: J{r['gameweek']} empieza {_when(start)}")
    for m in r["advanced"]:
        head.append(f"🎁 Adelantado J{m['gameweek']}: {m['home']} - {m['away']}, "
                    f"{_when(m['date'])}")
    return ["\n".join(head),
            "OPINION EXPERTOS\nSin análisis todavía (llega en la iteración 2)."]


def info_block(r):
    """Only about the user's own team: nothing on rivals or their players."""
    now = _parse(r["now"])
    start = _parse(r["start"])
    info = ["ℹ️ INFORMACIÓN DE TU EQUIPO"]
    info.append(f"Disponible para gastar: {_m(r['budget'])} "
                f"(reserva {_m(r['money'] - r['budget'])})")
    for i in r["squad"]:
        if len(i["signals"]) >= 2:
            info.append(f"🔻 Vender {i['name']}: {', '.join(i['signals'])}")
    for i in r["squad"]:
        if len(i["signals"]) == 1:
            info.append(f"👀 Vigilar {i['name']}: {i['signals'][0]}")
    opening = sorted((i for i in r["squad"] if _parse(i["unlock"])
                      and now < _parse(i["unlock"]) <= now + CLAUSE_WINDOW),
                     key=lambda i: i["unlock"])
    for i in opening:
        info.append(f"🔓 Se libera la cláusula de {i['name']} "
                    f"({_m(i['clause'])}) {_when(i['unlock'])}")
    shield = r["shield"]
    if shield:
        info.append(f"🛡 Blindar (en la app): {shield['nombre']}")
    elif start:
        info.append(f"🛡 Ventana de blindaje desde {_when(start - timedelta(hours=72))}")
    if start:
        lock = start - CLAUSE_LOCKOUT
        info.append("⛔ Cláusulas bloqueadas ahora" if lock <= now < start
                    else f"⛔ Cláusulas bloqueadas desde {_when(lock)}")
    for m in r["advanced"]:
        mine = [i["name"] for i in r["squad"] if i["team_id"] in m["teams"]]
        if mine:
            info.append(f"🎁 Juegan el adelantado J{m['gameweek']} ({_when(m['date'])}): "
                        f"{', '.join(mine)}")
    info += [f"⚠️ {w}" for w in r["warnings"]]
    info.append("PUJA IDEAL es una estimación propia aún sin validar. Referencia: "
                f"{BID_REFERENCE_URL}")
    return "\n".join(info)


def format_review(r):
    now = _parse(r["now"])
    blocks = header_blocks(r)

    def section(title, items, kind, empty):
        blocks.append(title)
        blocks.extend(player_block(i, now, kind) for i in items)
        if not items:
            blocks.append(empty)

    section("🛒 MERCADO 🛒", r["market"], "market", "Nada cumple los filtros.")
    section("🔓 CLAUSULAS QUE SE LIBERAN EN 48H 🔓", r["clauses_soon"], "soon",
            "Ninguna cumple los filtros.")
    section("🔓 MEJORES CLAUSULAS YA LIBRES 🔓", r["clauses_free"], "free",
            "Ninguna cumple los filtros.")
    section("👥 TU PLANTILLA 👥", r["squad"], "squad", "Sin jugadores.")

    blocks.append(info_block(r))
    return "\n\n".join(blocks)
