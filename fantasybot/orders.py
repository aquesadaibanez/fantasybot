"""Orders the user confirmed in Telegram: build, validate and execute them.

Rules:
- An order is only created from an explicit confirmation, and runs ONCE: no
  retries on writes. If the outcome is unknown, the user is told to check.
- Everything is re-read right before writing; if the market changed against what
  was confirmed (player gone, clause raised, value above the bid), nothing is sent.
- Without FANTASYBOT_ALLOW_WRITES=1 at confirmation time the order is a dry run.
"""

import re
import secrets
from datetime import datetime, timedelta

from . import limits, review
from .api import FantasyError

BID_LEAD = timedelta(minutes=2)       # how long before an auction closes we bid
UNLOCK_DELAY = timedelta(seconds=5)   # wait just past a clause's unlock time
LATE_LIMIT = timedelta(minutes=10)    # a clause order older than this expires
OVERPRICE_WARNING = 1.2               # above ideal * this: ask twice
ACTIVE = ("scheduled", "running")


def _parse(iso):
    try:
        return datetime.fromisoformat(iso)
    except (TypeError, ValueError):
        return None


def parse_amount(text):
    """"21,5M", "800K", "21.500.000" -> int, or None if ambiguous or invalid."""
    t = (text or "").lower().replace("€", "").replace(" ", "")
    short = re.fullmatch(r"(\d+(?:[.,]\d+)?)([mk])", t)
    if short:
        scale = 1_000_000 if short.group(2) == "m" else 1_000
        return int(round(float(short.group(1).replace(",", ".")) * scale))
    if re.fullmatch(r"\d{1,3}(?:[.,]\d{3})+|\d{4,}", t):
        return int(t.replace(".", "").replace(",", ""))
    return None


def kind_of(section, item):
    if section == "mer":
        return "auction" if item["seller"] == "LaLiga" else "offer"
    return "clause"


def default_amount(section, item):
    kind = kind_of(section, item)
    if kind == "auction":
        return max(item["ideal"], item["price"])
    return item["price"]  # what the owner asks / the clause


def build_order(section, item, amount, r, now, league_id):
    """(order, None) or (None, why it can't be ordered)."""
    kind = kind_of(section, item)
    start = _parse(r["start"])
    lock = start - review.CLAUSE_LOCKOUT if start else None
    order = {"id": secrets.token_hex(4), "league_id": str(league_id), "kind": kind,
             "name": item["name"], "player_id": item["id"],
             "market_id": item.get("market_id"),
             "player_team_id": item.get("player_team_id"),
             "ideal": item["ideal"], "amount": int(amount),
             "run_at": now.isoformat(), "deadline": None,
             "status": "scheduled", "note": ""}
    if kind in ("auction", "offer"):
        closes = _parse(item.get("closes"))
        if closes and closes <= now:
            return None, "la venta ya ha cerrado"
        if kind == "auction" and amount < item["price"]:
            return None, f"la puja no llega al valor ({review._m(item['price'])})"
        if closes:
            order["deadline"] = closes.isoformat()
            if kind == "auction":
                order["run_at"] = max(now, closes - BID_LEAD).isoformat()
        return order, None
    unlock = _parse(item.get("unlock"))
    when = max(now, unlock + UNLOCK_DELAY) if unlock and unlock > now else now
    if lock and lock <= when < start:
        return None, "caería dentro del bloqueo de cláusulas"
    order["amount"] = int(item["price"])  # a clause is a fixed price
    order["run_at"] = when.isoformat()
    order["deadline"] = (when + LATE_LIMIT).isoformat()
    return order, None


def overpriced(order):
    return order["ideal"] > 0 and order["amount"] > order["ideal"] * OVERPRICE_WARNING


def committed(orders):
    """Money tied up in orders still to run."""
    return sum(o["amount"] for o in orders if o["status"] in ACTIVE and o["live"])


def _lockout_active(client, now):
    week = client.current_week()
    number = week["nextWeek"] if week.get("isLive") else week["weekNumber"]
    start = review.next_gameweek_start(client.calendar(number))
    return bool(start and start - review.CLAUSE_LOCKOUT <= now < start)


def _check_listing(order, client):
    row = next((e for e in client.market(order["league_id"])
                if str(e.get("id")) == str(order["market_id"])), None)
    if row is None:
        return "el jugador ya no está en el mercado"
    if row.get("bid") or row.get("offer"):
        return "ya tienes una puja u oferta por él"
    if order["kind"] == "auction":
        value = max(row.get("salePrice") or 0,
                    (row.get("playerMaster") or {}).get("marketValue") or 0)
        if value > order["amount"]:
            return f"su valor ha subido a {review._m(value)}, por encima de tu puja"
    return None


def _check_clause(order, client, now):
    slot = next((p for t in client.league_teams(order["league_id"])
                 for p in t.get("players") or []
                 if str(p.get("playerTeamId")) == str(order["player_team_id"])), None)
    if slot is None:
        return "ya no está en la plantilla de ese rival"
    clause = int(slot.get("buyoutClause") or 0)
    if not clause or clause > order["amount"]:
        return f"la cláusula ha cambiado a {review._m(clause)}"
    unlock = _parse(slot.get("buyoutClauseLockedEndTime"))
    if unlock and unlock > now:
        return f"la cláusula sigue bloqueada hasta {review._when(unlock)}"
    if _lockout_active(client, now):
        return "las cláusulas están bloqueadas antes de la jornada"
    return None


def execute(order, client, now):
    """(status, note). Sends at most one write."""
    try:
        problem = (_check_clause(order, client, now) if order["kind"] == "clause"
                   else _check_listing(order, client))
    except Exception as e:
        return "failed", f"no pude comprobar el mercado: {str(e)[:150]}"
    if problem:
        return "failed", problem
    if not (order["live"] and limits.writes_allowed()):
        return "simulated", "simulación: no se ha enviado nada"
    try:
        if order["kind"] == "clause":
            client.pay_buyout_clause(order["league_id"], order["player_team_id"],
                                     order["amount"])
        else:
            client.make_bid(order["league_id"], order["market_id"], order["amount"])
    except (FantasyError, limits.LimitError) as e:
        return "failed", str(e)[:200]
    except Exception as e:  # e.g. a timeout: it may or may not have gone through
        return "unknown", f"sin respuesta ({type(e).__name__}); compruébalo en la app"
    return "done", ""


def run_due(client_factory, now, load, save, notify):
    """Runs every scheduled order whose time has come, saving before and after."""
    orders = load()
    for order in orders:
        if order["status"] != "scheduled" or _parse(order["run_at"]) > now:
            continue
        deadline = _parse(order.get("deadline"))
        if deadline and now > deadline:
            order["status"], order["note"] = "expired", "se pasó la hora (¿Mac dormido?)"
        else:
            order["status"] = "running"
            save(orders)  # if we die mid-write it must never run again
            try:
                client = client_factory()
            except Exception as e:
                order["status"], order["note"] = "failed", str(e)[:150]
            else:
                order["status"], order["note"] = execute(order, client, now)
        save(orders)
        notify(describe(order))


def recover(load, save, notify):
    """Orders left "running" by a crash have an unknown outcome."""
    orders = load()
    stale = [o for o in orders if o["status"] == "running"]
    for order in stale:
        order["status"] = "unknown"
        order["note"] = "el bot se cerró mientras se enviaba; compruébalo en la app"
    if stale:
        save(orders)
        for order in stale:
            notify(describe(order))


def next_due(orders):
    times = [_parse(o["run_at"]) for o in orders if o["status"] == "scheduled"]
    return min(times) if times else None


ACTIONS = {"auction": "Puja", "offer": "Oferta", "clause": "Cláusula"}
STATUSES = {"scheduled": "⏳ programada", "running": "▶ en curso", "done": "✅ enviada",
            "failed": "❌ no ejecutada", "expired": "⌛ caducada",
            "cancelled": "✖ cancelada", "simulated": "🧪 simulada",
            "unknown": "❓ sin confirmar"}


def describe(order):
    line = (f"{STATUSES[order['status']]} · {ACTIONS[order['kind']]} por "
            f"{order['name']}: {review._m(order['amount'])}")
    if order["status"] == "scheduled":
        line += f" · {review._when(order['run_at'])}"
        if not order["live"]:
            line += " (simulación)"
    return line + (f" — {order['note']}" if order["note"] else "")
