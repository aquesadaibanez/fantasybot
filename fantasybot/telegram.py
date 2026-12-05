"""Telegram confirmation bot (stdlib only, long polling, no open ports).

Only the configured user, in a private chat, can do anything. Each proposal is a
message with Confirm / Change amount / Discard buttons.
"""

import json
import os
import re
import threading
import time
import urllib.parse
import urllib.request

from . import orders
from .api import FantasyClient

PUJA_IDEAL_URL = "https://www.analiticafantasy.com/fantasy-la-liga/puja-ideal"
BALANCE_CHECK_SECONDS = 1800
LABELS = {"bid": "Puja", "sale": "Venta", "clause": "Cláusula"}
HELP = ("Te envío cada propuesta con botones. Nada se ejecuta sin confirmar.\n"
        "/plan — órdenes pendientes y confirmadas\n/ayuda — esta ayuda")


def load_env(path):
    """Minimal .env loader; real environment variables take priority."""
    if not os.path.exists(path):
        return
    with open(path, encoding="utf-8") as f:
        for line in f:
            key, sep, value = line.strip().partition("=")
            if sep and key and not key.startswith("#"):
                os.environ.setdefault(key, value.strip().strip('"').strip("'"))


def parse_amount(text):
    """'12500000', '12.500.000' or '12,5M' -> euros; None if it isn't a figure."""
    t = text.strip().lower().replace("€", "").replace(" ", "")
    m = re.fullmatch(r"(\d+(?:[.,]\d+)?)m", t)
    if m:
        return round(float(m.group(1).replace(",", ".")) * 1_000_000)
    if re.fullmatch(r"\d+|\d{1,3}(\.\d{3})+", t):
        return int(t.replace(".", ""))
    return None


def describe(order):
    lines = [f"{LABELS[order['kind']]}: {order['name']}",
             f"Cifra: {order['amount']:,} €".replace(",", ".")]
    if order["due"]:
        when = "Cierra" if order["kind"] == "bid" else "Se libera"
        local = orders.parse_time(order["due"]).astimezone()
        lines.append(f"{when}: {local:%d/%m %H:%M}")
    if order["reason"]:
        lines.append(order["reason"])
    if order["kind"] != "sale":
        lines.append(f"Puja ideal: {PUJA_IDEAL_URL}")
    return "\n".join(lines)


def keyboard(order_id):
    button = lambda text, action: {"text": text, "callback_data": f"{action}:{order_id}"}
    return {"inline_keyboard": [[button("Confirmar", "ok"), button("Cambiar cifra", "amt")],
                                [button("Descartar", "no")]]}


class Bot:
    def __init__(self, token, user_id, client_factory=FantasyClient, call=None):
        self.user_id = int(user_id)
        self._base = f"https://api.telegram.org/bot{token}/"
        self._client_factory = client_factory
        self._call = call or self._http
        self._awaiting = None  # order id waiting for a new amount

    def _http(self, method, **params):
        data = urllib.parse.urlencode(
            {k: json.dumps(v) if isinstance(v, (dict, list)) else v
             for k, v in params.items()}).encode()
        try:
            with urllib.request.urlopen(self._base + method, data, timeout=40) as r:
                return json.load(r)["result"]
        except Exception as e:
            # the URL carries the bot token: never let it reach a log
            raise RuntimeError(f"Telegram {method} failed: {type(e).__name__}") from None

    def say(self, text, **extra):
        self._call("sendMessage", chat_id=self.user_id, text=text, **extra)

    def _authorized(self, user, chat):
        return user.get("id") == self.user_id and chat.get("type") == "private"

    def handle(self, update):
        query = update.get("callback_query")
        if query:
            if self._authorized(query.get("from", {}), query.get("message", {}).get("chat", {})):
                self._call("answerCallbackQuery", callback_query_id=query["id"])
                self._button(query.get("data", ""))
            return
        message = update.get("message") or {}
        if self._authorized(message.get("from", {}), message.get("chat", {})):
            self._text(message.get("text", ""))

    def _button(self, data):
        action, _, raw = data.partition(":")
        self._awaiting = None
        try:
            order_id = int(raw)
            if action == "ok":
                order = orders.confirm(self._client_factory(), order_id)
                self.say(f"✅ Confirmada.\n{describe(order)}")
            elif action == "no":
                order = orders.update(order_id, ("proposed", "confirmed"), status="discarded")
                self.say(f"Descartada: {order['name']}.")
            elif action == "amt":
                order = orders.get(order_id)
                self._awaiting = order_id
                self.say(f"Escribe la nueva cifra para {order['name']} (p. ej. 12,5M).")
        except Exception as e:
            self.say(f"⚠️ {e}")

    def _text(self, text):
        if text.startswith("/"):
            self._awaiting = None
            if text.startswith("/plan"):
                return self._plan()
            return self.say(HELP)
        if self._awaiting is None:
            return self.say(HELP)
        amount = parse_amount(text)
        if not amount:
            return self.say("No entiendo la cifra. Ejemplos: 12500000, 12.500.000 o 12,5M.")
        try:
            order = orders.update(self._awaiting, ("proposed",), amount=amount)
            self.say(describe(order), reply_markup=keyboard(order["id"]))
        except orders.OrderError as e:
            self.say(f"⚠️ {e}")
        self._awaiting = None

    def _plan(self):
        pending = [o for o in orders.all_orders() if o["status"] in ("proposed", "confirmed")]
        if not pending:
            return self.say("No hay órdenes pendientes.")
        for o in pending:
            if o["status"] == "proposed":
                self.say(describe(o), reply_markup=keyboard(o["id"]))
            else:
                self.say(f"✅ Confirmada\n{describe(o)}", reply_markup={"inline_keyboard": [
                    [{"text": "Anular", "callback_data": f"no:{o['id']}"}]]})

    def send_new_proposals(self):
        orders.expire_proposals()
        for o in orders.all_orders():
            if o["status"] == "proposed" and not o["notified"]:
                self.say(describe(o), reply_markup=keyboard(o["id"]))
                orders.update(o["id"], ("proposed",), notified=True)

    def check_balance_warning(self):
        warning = orders.low_balance_warning(self._client_factory())
        if warning:
            self.say(warning[1])
            orders.mark_warned(warning[0])

    def _executor(self):
        next_check = 0
        while True:
            if time.monotonic() >= next_check:
                next_check = time.monotonic() + BALANCE_CHECK_SECONDS
                try:
                    self.check_balance_warning()
                except Exception as e:
                    print(f"[balance] {e}")
            try:
                if any(o["status"] == "confirmed" for o in orders.all_orders()):
                    orders.run_due(self._client_factory(), self.say)
            except Exception as e:
                print(f"[executor] {e}")
            time.sleep(5)

    def run(self):
        stuck = [o for o in orders.all_orders() if o["status"] == "executing"]
        for o in stuck:
            self.say(f"⚠️ La orden de {o['name']} se quedó a medias. Compruébala en la app.")
            orders.update(o["id"], ("executing",), status="failed", error="interrupted")
        # Drop whatever was typed or tapped while the bot was off.
        old = self._call("getUpdates", offset=-1, timeout=0)
        offset = old[-1]["update_id"] + 1 if old else 0
        threading.Thread(target=self._executor, daemon=True).start()
        while True:
            try:
                self.send_new_proposals()
                for update in self._call("getUpdates", offset=offset, timeout=20):
                    offset = update["update_id"] + 1
                    self.handle(update)
            except Exception as e:
                print(f"[bot] {e}")
                time.sleep(5)


def main():
    token, user = os.environ.get("TELEGRAM_BOT_TOKEN"), os.environ.get("TELEGRAM_USER_ID")
    if not token or not user:
        raise SystemExit("Faltan TELEGRAM_BOT_TOKEN y TELEGRAM_USER_ID en .env")
    Bot(token, user).run()
