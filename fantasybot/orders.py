"""Orders that need the user's confirmation, and the only code that executes them.

Lifecycle: proposed -> confirmed -> executing -> done | failed
           proposed -> discarded | expired

Limits enforced here, not by the model:
  - nothing runs unless it was confirmed;
  - balance minus everything committed never drops below the minimum;
  - a bid is sent for exactly the confirmed amount, FINAL_SECONDS before close.
"""

import contextlib
import fcntl
import json
import os
import time
from datetime import datetime, timezone

from . import config, events, guard

KINDS = ("bid", "sale", "clause")
FINAL_SECONDS = 15      # how long before the market close a bid is sent
PREPARE_SECONDS = 60    # how long before that the order is checked against the game
DEFAULT_MIN_BALANCE = 5_000_000
PATH = os.path.join(config.ROOT, ".state", "orders.json")


class OrderError(Exception):
    pass


def min_balance() -> int:
    return int(os.environ.get("FANTASYBOT_MIN_BALANCE") or DEFAULT_MIN_BALANCE)


def _now():
    return datetime.now(timezone.utc)


def parse_time(iso):
    if not iso:
        return None
    dt = datetime.fromisoformat(iso)
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


@contextlib.contextmanager
def _store():
    """Locked read-modify-write: the bot and the proposer are separate processes.
    A corrupt file raises instead of silently becoming an empty list."""
    os.makedirs(os.path.dirname(PATH), exist_ok=True)
    with open(PATH + ".lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        data = []
        if os.path.exists(PATH):
            with open(PATH, encoding="utf-8") as f:
                data = json.load(f)
        yield data
        with open(PATH + ".tmp", "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        os.replace(PATH + ".tmp", PATH)


def all_orders() -> list:
    with _store() as data:
        return [dict(o) for o in data]


def get(order_id) -> dict:
    for o in all_orders():
        if o["id"] == order_id:
            return o
    raise OrderError(f"No existe la orden {order_id}.")


def update(order_id, expected, **changes) -> dict:
    """Changes an order only if it is still in one of the `expected` states."""
    with _store() as data:
        for o in data:
            if o["id"] == order_id:
                if o["status"] not in expected:
                    raise OrderError(f"La orden {order_id} ya está en estado {o['status']}.")
                o.update(changes)
                return dict(o)
    raise OrderError(f"No existe la orden {order_id}.")


def propose(kind, target_id, amount, name, reason="", due=None) -> dict:
    """Records a proposal. `target_id`: marketId (bid) or player id (sale, clause).
    `due`: market close (bid) or clause unlock time (clause), ISO 8601."""
    if kind not in KINDS:
        raise OrderError(f"Tipo desconocido: {kind}")
    if amount <= 0:
        raise OrderError("La cifra tiene que ser positiva.")
    if kind == "bid" and not due:
        raise OrderError("Una puja necesita la hora de cierre.")
    parse_time(due)  # rejects a malformed time now rather than at execution
    with _store() as data:
        for o in data:
            same = o["kind"] == kind and o["target_id"] == str(target_id)
            if same and o["status"] in ("confirmed", "executing"):
                raise OrderError(f"Ya hay una orden confirmada para {o['name']}.")
            if same and o["status"] == "proposed":
                o["status"] = "discarded"  # replaced by the newer proposal
        order = {"id": max((o["id"] for o in data), default=0) + 1, "kind": kind,
                 "target_id": str(target_id), "amount": int(amount), "name": name,
                 "reason": reason, "due": due, "status": "proposed", "notified": False}
        data.append(order)
        return dict(order)


def committed(orders, exclude_id=None) -> int:
    """Money already promised by confirmed, not yet finished, spending orders."""
    return sum(o["amount"] for o in orders
               if o["kind"] in ("bid", "clause") and o["id"] != exclude_id
               and o["status"] in ("confirmed", "executing"))


def live_bids(market) -> int:
    """Money already sitting on the market (bids made earlier or from the app).
    Raises if a bid exists but its amount can't be read: fail closed."""
    total = 0
    for el in market:
        for key in ("bid", "offer"):
            mine = el.get(key)
            if not mine:
                continue
            money = mine.get("money") if isinstance(mine, dict) else None
            if money is None:
                raise OrderError("Hay una puja en el mercado cuya cifra no puedo leer.")
            total += int(money)
    return total


def check_balance(client, league_id, team_id, order):
    money = client.team(league_id, team_id)["teamMoney"]
    market = client.market(league_id)
    # An order of ours that is already placed shows up in the market, not in
    # `committed` (it is 'done'), so the two never count the same bid twice.
    left = money - live_bids(market) - committed(all_orders(), order["id"]) - order["amount"]
    if left < min_balance():
        raise OrderError(f"El saldo quedaría en {left:,} €, por debajo del mínimo "
                         f"de {min_balance():,} €.")


def confirm(client, order_id) -> dict:
    order = get(order_id)
    if order["status"] != "proposed":
        raise OrderError(f"La orden {order_id} ya está en estado {order['status']}.")
    due = parse_time(order["due"])
    if order["kind"] == "bid" and due <= _now():
        update(order_id, ("proposed",), status="expired")
        raise OrderError("El mercado de ese jugador ya ha cerrado.")
    if order["kind"] != "sale":
        check_balance(client, *client.default_ids(), order)
    return update(order_id, ("proposed",), status="confirmed")


def _listing(market, market_id):
    for el in market:
        if str(el.get("id")) == market_id:
            return el
    raise OrderError("El jugador ya no está en el mercado.")


def _send(client, order, sleep):
    """Validates against the live game, waits for the exact moment and writes."""
    league_id, team_id = client.default_ids()
    amount, due = order["amount"], parse_time(order["due"])
    if order["kind"] == "sale":
        with guard.confirmed():
            client.sell_player(league_id, order["target_id"], amount)
        return
    check_balance(client, league_id, team_id, order)
    if order["kind"] == "clause":
        if due:
            sleep(max(0, (due - _now()).total_seconds()))
        with guard.confirmed():
            client.pay_buyout_clause(league_id, order["target_id"], amount)
        return
    el = _listing(client.market(league_id), order["target_id"])
    if el.get("bid") or el.get("offer"):
        raise OrderError("Ya tienes una puja puesta por ese jugador.")
    value = max(el.get("salePrice") or 0, (el.get("playerMaster") or {}).get("marketValue") or 0)
    if amount < value:
        raise OrderError(f"El valor ({value:,} €) ya supera tu puja de {amount:,} €.")
    close = parse_time(el.get("expirationDate")) or due  # the live close time wins
    left = (close - _now()).total_seconds()
    if left <= 0:
        raise OrderError("El mercado ya ha cerrado.")
    if left > FINAL_SECONDS + PREPARE_SECONDS:
        raise _NotYet(close.isoformat())
    sleep(max(0, left - FINAL_SECONDS))
    with guard.confirmed():
        client.make_bid(league_id, order["target_id"], amount)


class _NotYet(Exception):
    """The live market closes later than recorded: go back to waiting."""


def is_ready(order, now) -> bool:
    if order["status"] != "confirmed":
        return False
    due = parse_time(order["due"])
    if order["kind"] == "sale" or due is None:
        return True
    lead = PREPARE_SECONDS + (FINAL_SECONDS if order["kind"] == "bid" else 0)
    return (due - now).total_seconds() <= lead


def run_due(client, alert, sleep=time.sleep):
    """Executes every confirmed order whose moment has come. Only failures are
    reported: the LaLiga app already notifies the results."""
    now = _now()
    ready = [o for o in all_orders() if is_ready(o, now)]
    for order in sorted(ready, key=lambda o: o["due"] or ""):
        try:
            # Marked before sending: after a crash it stays 'executing' and is
            # never sent twice.
            order = update(order["id"], ("confirmed",), status="executing")
            _send(client, order, sleep)
        except _NotYet as e:
            update(order["id"], ("executing",), status="confirmed", due=str(e))
        except Exception as e:  # one failed order must not stop the others
            with contextlib.suppress(OrderError):
                update(order["id"], ("confirmed", "executing"), status="failed", error=str(e))
            alert(f"❌ No se ha ejecutado la orden de {order['name']} "
                  f"({order['amount']:,} €): {e}")
        else:
            update(order["id"], ("executing",), status="done")
            events.emit(order["kind"], f"{order['name']}: {order['amount']:,}")


def expire_proposals():
    now = _now()
    with _store() as data:
        for o in data:
            if o["status"] == "proposed" and o["due"] and o["kind"] == "bid" \
                    and parse_time(o["due"]) <= now:
                o["status"] = "expired"
