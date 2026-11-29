"""Telegram interface (read only for now), standard library only, long polling.

Needs TELEGRAM_BOT_TOKEN and TELEGRAM_USER_ID (in .env). Only that user, in a
private chat, is answered. Message text is only compared against a fixed list of
commands; it never reaches a shell.
"""

import json
import os
import time
import urllib.error
import urllib.request

from . import limits
from .api import FantasyClient
from .review import build_review, format_review

MAX_MESSAGE = 4000
HELP = ("Comandos:\n/revisar — mercado, cláusulas y tu plantilla\n"
        "/estado — si el login funciona y los límites activos\n/ayuda — esto")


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


def review_text():
    return format_review(build_review(FantasyClient()))


def handle(update, allowed_user, send, log=print,
           status=status_text, review=review_text):
    """Processes one update. `send(chat_id, text)` delivers the replies."""
    message = update.get("message") or {}
    sender = (message.get("from") or {}).get("id")
    chat = message.get("chat") or {}
    if sender is None:
        return
    if allowed_user is None:
        log(f"[bot] mensaje del usuario {sender}. Si eres tú, añade "
            f"TELEGRAM_USER_ID={sender} a .env y reinicia el bot.")
        return
    if str(sender) != str(allowed_user) or chat.get("type") != "private":
        log(f"[bot] ignorado un mensaje no autorizado (usuario {sender})")
        return
    words = (message.get("text") or "").split()
    command = words[0].split("@")[0].lower() if words else ""
    try:
        if command in ("/start", "/ayuda", "/help"):
            send(chat["id"], HELP)
        elif command == "/estado":
            send(chat["id"], status())
        elif command == "/revisar":
            send(chat["id"], "Preparando la revisión, puede tardar un minuto…")
            send(chat["id"], review())
        else:
            send(chat["id"], "No entiendo ese mensaje.\n" + HELP)
    except TelegramError:
        raise
    except Exception as e:
        log(f"[bot] {command}: {type(e).__name__}: {e}")
        send(chat["id"], f"No he podido completar {command}: {str(e)[:300]}")


def run(log=print):
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    if not token:
        raise TelegramError("Falta TELEGRAM_BOT_TOKEN en .env")
    allowed = os.environ.get("TELEGRAM_USER_ID") or None

    def send(chat_id, text):
        for part in chunks(text):
            call(token, "sendMessage", {"chat_id": chat_id, "text": part,
                                        "disable_web_page_preview": True})

    me = call(token, "getMe", {})
    # Drop whatever piled up while the bot was off: old orders must not run.
    backlog = call(token, "getUpdates", {"offset": -1, "timeout": 0})
    offset = backlog[-1]["update_id"] + 1 if backlog else 0
    log(f"[bot] @{me.get('username')} escuchando. Ctrl+C para salir.")
    if allowed is None:
        log("[bot] Falta TELEGRAM_USER_ID: escribe al bot para ver tu identificador.")
    while True:
        try:
            for update in call(token, "getUpdates", {"offset": offset, "timeout": 30}):
                offset = update["update_id"] + 1
                handle(update, allowed, send, log=log)
        except TelegramError as e:
            log(f"[bot] {e}; reintento en 5 s")
            time.sleep(5)
