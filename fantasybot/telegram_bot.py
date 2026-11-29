"""Telegram interface, standard library only, long polling.

Needs TELEGRAM_BOT_TOKEN and TELEGRAM_USER_ID (in .env). Only that user, in a
private chat, is answered. Message text is only compared against a fixed list of
commands; it never reaches a shell.
"""

import json
import os
import secrets
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta

from . import bot_views, limits, order_views, orders, state
from .api import FantasyClient
from .review import _m, build_review, info_block
from .sources.matchday import SPAIN_TZ

MAX_MESSAGE = 4000
PLAN_TTL = timedelta(minutes=5)   # a plan must be confirmed within this
HELP = ("Comandos:\n/revisar — lee la liga y muestra el menú\n"
        "/mercado /48h /libres /plantilla — una sección; admiten posición: /mercado DEF\n"
        "/seleccion — los jugadores que has marcado\n"
        "/ordenes — órdenes programadas y hechas; permite cancelar\n"
        "/estado — si el login funciona y los límites activos\n/ayuda — esto")
SHORTCUTS = {"/mercado": "mer", "/48h": "48h", "/libres": "lib",
             "/plantilla": "pla", "/seleccion": "sel"}


class TelegramError(Exception):
    pass


def call(token, method, params, timeout=40):
    req = urllib.request.Request(
        f"https://api.telegram.org/bot{token}/{method}",
        data=json.dumps(params).encode("utf-8"),
        headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))["result"]
    except urllib.error.HTTPError as e:
        # Never include the URL in the message: it carries the token.
        raise TelegramError(f"Telegram {method} -> {e.code}")
    except (OSError, ValueError, KeyError) as e:
        raise TelegramError(f"Telegram {method} failed ({type(e).__name__})")


def chunks(text, size=MAX_MESSAGE):
    """Splits to respect Telegram's message limit, between blank-line blocks when
    they fit, so a player's lines stay together."""
    blocks = text.split("\n\n")
    if len(blocks) > 1 and all(len(b) <= size for b in blocks):
        out = [blocks[0]]
        for block in blocks[1:]:
            if len(out[-1]) + len(block) + 2 > size:
                out.append(block)
            else:
                out[-1] += "\n\n" + block
        return out
    out, current = [], ""
    for line in text.split("\n"):
        while len(line) > size:
            if current:
                out.append(current)
                current = ""
            out.append(line[:size])
            line = line[size:]
        candidate = f"{current}\n{line}" if current else line
        if len(candidate) > size:
            out.append(current)
            current = line
        else:
            current = candidate
    if current:
        out.append(current)
    return out


def status_text():
    client = FantasyClient()
    lid, _ = client.default_ids()
    name = next((lg.get("name") for lg in client.leagues()
                 if str(lg["id"]) == str(lid)), lid)
    return (f"Login: OK\nLiga: {str(name).strip()}\n"
            f"Reserva mínima: {limits.min_balance():,}\n"
            f"Ejecución en el juego: "
            f"{'ACTIVADA' if limits.writes_allowed() else 'desactivada'}")


def fetch_review():
    return build_review(FantasyClient())


class Bot:
    """Answers one authorised user. Keeps the last review so buttons are instant.

    `io` delivers the replies: send(chat, text, keyboard), edit(chat, message,
    text, keyboard) and answer(callback_id, text).
    """

    def __init__(self, allowed_user, io, log=print, status=status_text,
                 review=fetch_review, load=state.load_selection,
                 save=state.save_selection, load_orders=state.load_orders,
                 save_orders=state.save_orders, client=FantasyClient,
                 clock=lambda: datetime.now(SPAIN_TZ)):
        self.allowed = allowed_user
        self.io, self.log = io, log
        self.status, self.fetch = status, review
        self.load, self.save = load, save
        self.review = None
        self.load_orders, self.save_orders = load_orders, save_orders
        self.client, self.clock = client, clock
        self.amounts = {}      # selection key -> amount typed by the user
        self.awaiting = None   # selection key whose amount we're waiting for
        self.pending = None    # (token, orders, keys, expires): the shown plan

    # --- orders ---
    def tick(self):
        """Runs the orders that are due. Called between polls."""
        if self.allowed is not None:
            orders.run_due(self.client, self.clock(), self.load_orders,
                           self.save_orders, self._notify)

    def recover(self):
        if self.allowed is not None:
            orders.recover(self.load_orders, self.save_orders, self._notify)

    def _notify(self, text):
        self.log(f"[orden] {text}")
        try:  # a failed message must not stop the other orders
            self.io.send(self.allowed, text)
        except TelegramError as e:
            self.log(f"[bot] {e}")

    def _plan(self):
        selected, now = self.load(), self.clock()
        r = {**self.review, "now": now.isoformat()}
        active = {o["player_id"] for o in self.load_orders()
                  if o["status"] in orders.ACTIVE}
        live = limits.writes_allowed()
        built, rejected, keys = [], [], []
        for key, saved in selected.items():
            code, player_id = key.split(":", 1)
            item = bot_views.find(r, code, player_id)
            if item is None:
                rejected.append((saved["name"], "ya no está disponible"))
                continue
            if item["id"] in active or item["id"] in {o["player_id"] for o in built}:
                rejected.append((item["name"], "ya tiene una orden"))
                continue
            amount = self.amounts.get(key, orders.default_amount(code, item))
            order, why = orders.build_order(code, item, amount, r, now, r["league_id"])
            if order is None:
                rejected.append((item["name"], why))
                continue
            order["live"] = live
            built.append(order)
            keys.append(key)
        token = secrets.token_hex(4)
        self.pending = (token, built, keys, now + PLAN_TTL)
        return order_views.plan(r, built, rejected,
                                orders.committed(self.load_orders()), token, live)

    def _confirm(self, token, second):
        """(screen, notice). A plan can be confirmed once, within PLAN_TTL."""
        now = self.clock()
        if not self.pending or self.pending[0] != token or now > self.pending[3]:
            self.pending = None
            return None, "Ese plan ya no vale: vuelve a prepararlo"
        _, built, keys, _ = self.pending
        r = {**self.review, "now": now.isoformat()}
        live = bool(built) and built[0]["live"]
        total = sum(o["amount"] for o in built)
        if total > r["budget"] - orders.committed(self.load_orders()):
            return None, "No cabe en tu saldo"
        if not second and any(orders.overpriced(o) for o in built):
            return order_views.plan(r, built, [], orders.committed(self.load_orders()),
                                    token, live, double=True), None
        self.pending = None  # single use, before anything can fail
        self.save_orders(self.load_orders() + built)
        if live:  # a rehearsal keeps the selection for the real run
            selected = self.load()
            for key in keys:
                selected.pop(key, None)
                self.amounts.pop(key, None)
            self.save(selected)
        self.tick()
        return order_views.listing(self.load_orders()), "Confirmado"

    def _typed_amount(self, chat_id, text):
        amount = orders.parse_amount(text)
        if amount is None:
            self.io.send(chat_id, "No entiendo la cifra. Ejemplos: 21,5M · 800K · 21500000")
            return
        key, self.awaiting = self.awaiting, None
        self.amounts[key] = amount
        self.pending = None
        self.io.send(chat_id, f"Cifra guardada: {_m(amount)}")
        self.io.send(chat_id, *order_views.draft(self.review, self.load(), self.amounts))

    def _authorised(self, sender, chat):
        if sender is None:
            return False
        if self.allowed is None:
            self.log(f"[bot] mensaje del usuario {sender}. Si eres tú, añade "
                     f"TELEGRAM_USER_ID={sender} a .env y reinicia el bot.")
            return False
        if str(sender) != str(self.allowed) or chat.get("type") != "private":
            self.log(f"[bot] ignorado un mensaje no autorizado (usuario {sender})")
            return False
        return True

    def handle(self, update):
        if "callback_query" in update:
            return self._button(update["callback_query"])
        message = update.get("message") or {}
        chat = message.get("chat") or {}
        if not self._authorised((message.get("from") or {}).get("id"), chat):
            return
        text = message.get("text") or ""
        words = text.split()
        command = words[0].split("@")[0].lower() if words else ""
        try:
            if self.awaiting and not command.startswith("/"):
                return self._typed_amount(chat["id"], text)
            self.awaiting = None
            self._command(chat["id"], command, words[1:])
        except TelegramError:
            raise
        except Exception as e:
            self.log(f"[bot] {command}: {type(e).__name__}: {e}")
            self.io.send(chat["id"], f"No he podido completar {command}: {str(e)[:300]}")

    def _ensure_review(self, chat_id, fresh=False):
        if fresh or self.review is None:
            self.io.send(chat_id, "Preparando la revisión, puede tardar un minuto…")
            self.review = self.fetch()
        return self.review

    def _command(self, chat_id, command, args):
        if command in ("/start", "/ayuda", "/help"):
            self.io.send(chat_id, HELP)
        elif command == "/estado":
            self.io.send(chat_id, self.status())
        elif command == "/revisar":
            r = self._ensure_review(chat_id, fresh=True)
            self.amounts, self.pending = {}, None
            self.io.send(chat_id, *bot_views.menu(r, self.load()))
        elif command == "/ordenes":
            self.io.send(chat_id, *order_views.listing(self.load_orders()))
        elif command in SHORTCUTS:
            position = args[0].upper() if args else "TODOS"
            if position not in bot_views.POSITIONS:
                position = "TODOS"
            r = self._ensure_review(chat_id)
            self.io.send(chat_id, *bot_views.section(
                r, SHORTCUTS[command], position, 0, self.load()))
        else:
            self.io.send(chat_id, "No entiendo ese mensaje.\n" + HELP)

    def _button(self, query):
        message = query.get("message") or {}
        chat = message.get("chat") or {}
        if not self._authorised((query.get("from") or {}).get("id"), chat):
            return
        needs_review = not (query.get("data") or "").startswith(("l", "c:"))
        if self.review is None and needs_review:
            self.io.answer(query["id"], "Datos caducados: envía /revisar")
            return
        notice = None
        try:
            screen, notice = self._screen(query.get("data") or "")
        except TelegramError:
            raise
        except Exception as e:
            self.log(f"[bot] botón: {type(e).__name__}: {e}")
            screen, notice = None, "No he podido hacerlo"
        self.io.answer(query["id"], notice)
        if (query.get("data") or "").startswith("e:") and notice:
            self.io.send(chat["id"], notice)
        if screen:
            self.io.edit(chat["id"], message["message_id"], *screen)

    def _screen(self, data):
        """(screen to show in place or None, short notice) for a button press."""
        r, selected = self.review, self.load()
        kind, _, rest = data.partition(":")
        if kind != "e":
            self.awaiting = None
        if kind == "o":
            return order_views.draft(r, selected, self.amounts), None
        if kind == "e":
            self.awaiting = rest
            name = selected.get(rest, {}).get("name", "")
            return None, f"Escribe la cifra para {name}, p. ej. 21,5M"
        if kind == "p":
            return self._plan(), None
        if kind in ("ok", "ok2"):
            return self._confirm(rest, second=kind == "ok2")
        if kind == "no":
            self.pending = None
            return bot_views.menu(r, selected), "Plan descartado"
        if kind == "l":
            return order_views.listing(self.load_orders()), None
        if kind == "c":
            all_orders = self.load_orders()
            for o in all_orders:
                if o["id"] == rest and o["status"] == "scheduled":
                    o["status"] = "cancelled"
                    self.save_orders(all_orders)
                    return order_views.listing(all_orders), f"Cancelada: {o['name']}"
            return order_views.listing(all_orders), "Ya no se puede cancelar"
        if kind == "m":
            return bot_views.menu(r, selected), None
        if kind == "i":
            return (info_block(r), [[{"text": "⬅ Menú", "callback_data": "m"}]]), None
        if kind == "z":
            self.save({})
            return bot_views.selection(r, {}), "Selección vaciada"
        if kind == "x":
            selected.pop(rest, None)
            self.save(selected)
            return bot_views.selection(r, selected), "Quitado"
        if kind == "v":
            code, position, page = rest.split(":")
            return bot_views.section(r, code, position, int(page), selected), None
        if kind == "t":
            code, position, page, player_id = rest.split(":")
            key = bot_views.selection_key(code, player_id)
            if key in selected:
                del selected[key]
                notice = "Quitado de tu selección"
            else:
                item = bot_views.find(r, code, player_id)
                if item is None:
                    return None, "Ese jugador ya no está"
                selected[key] = {"name": item["name"]}
                notice = f"⭐ {item['name']} añadido"
            self.save(selected)
            return bot_views.section(r, code, position, int(page), selected), notice
        return None, "Botón desconocido"


class TelegramIO:
    def __init__(self, token):
        self.token = token

    def _markup(self, params, keyboard):
        if keyboard:
            params["reply_markup"] = {"inline_keyboard": keyboard}
        return params

    def send(self, chat_id, text, keyboard=None):
        parts = chunks(text)
        for i, part in enumerate(parts):
            params = {"chat_id": chat_id, "text": part, "disable_web_page_preview": True}
            if i == len(parts) - 1:
                self._markup(params, keyboard)
            call(self.token, "sendMessage", params)

    def edit(self, chat_id, message_id, text, keyboard=None):
        if len(text) > MAX_MESSAGE:  # too long to edit in place: send it anew
            return self.send(chat_id, text, keyboard)
        try:
            call(self.token, "editMessageText", self._markup(
                {"chat_id": chat_id, "message_id": message_id, "text": text,
                 "disable_web_page_preview": True}, keyboard))
        except TelegramError as e:
            if "-> 400" not in str(e):  # 400 = nothing changed (same button twice)
                raise

    def answer(self, callback_id, text=None):
        params = {"callback_query_id": callback_id}
        if text:
            params["text"] = text
        try:
            call(self.token, "answerCallbackQuery", params)
        except TelegramError as e:
            if "-> 400" not in str(e):  # the press is too old to answer
                raise


def single_instance(path):
    """Holds an exclusive lock: two bots could run the same order twice."""
    import fcntl  # POSIX only, like the scheduled orders' target (macOS/Linux)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    handle_ = open(path, "w")
    try:
        fcntl.flock(handle_, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle_.close()
        raise TelegramError("Ya hay un bot en marcha. Ciérralo antes de abrir otro.")
    return handle_


def run(log=print):
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    if not token:
        raise TelegramError("Falta TELEGRAM_BOT_TOKEN en .env")
    allowed = os.environ.get("TELEGRAM_USER_ID") or None
    lock = single_instance(os.path.join(state.STATE_DIR, "bot.lock"))  # held while running

    me = call(token, "getMe", {})
    # Drop whatever piled up while the bot was off: old orders must not run.
    backlog = call(token, "getUpdates", {"offset": -1, "timeout": 0})
    offset = backlog[-1]["update_id"] + 1 if backlog else 0
    bot = Bot(allowed, TelegramIO(token), log=log)
    log(f"[bot] @{me.get('username')} escuchando. Ctrl+C para salir.")
    if allowed is None:
        log("[bot] Falta TELEGRAM_USER_ID: escribe al bot para ver tu identificador.")
    bot.recover()
    while True:
        try:
            bot.tick()
            due = orders.next_due(bot.load_orders())
            wait = 30 if due is None else max(
                1, min(30, int((due - bot.clock()).total_seconds())))
            for update in call(token, "getUpdates", {"offset": offset, "timeout": wait}):
                offset = update["update_id"] + 1
                bot.handle(update)
        except TelegramError as e:
            log(f"[bot] {e}; reintento en 5 s")
            time.sleep(5)
