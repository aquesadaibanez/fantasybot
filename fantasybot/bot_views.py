"""Screens of the Telegram bot: pure functions returning (text, keyboard).

Callback data (Telegram caps it at 64 bytes):
    m                         menu
    v:<section>:<pos>:<page>  a section, filtered and paged
    t:<section>:<pos>:<page>:<player_id>   toggle that player in the selection
    i                         information
    x:<section>:<player_id>   remove from the selection view
    z                         empty the selection
Orders (order_views.py):
    o  prepare   e:<key>  change amount   p  plan   ok/ok2:<token>  confirm
    no discard   l  list  c:<order id>  cancel
"""

from . import review

PAGE_SIZE = 10
POSITIONS = ["TODOS", "POR", "DEF", "MED", "DEL"]

# section code -> (title, key in the review, layout kind, can be selected)
SECTIONS = {
    "mer": ("🛒 MERCADO", "market", "market", True),
    "48h": ("🔓 CLAUSULAS EN 48H", "clauses_soon", "soon", True),
    "lib": ("🔓 CLAUSULAS LIBRES", "clauses_free", "free", True),
    "pla": ("👥 TU PLANTILLA", "squad", "squad", False),
}


def _button(text, data):
    return {"text": text, "callback_data": data}


def _rows(buttons, per_row):
    return [buttons[i:i + per_row] for i in range(0, len(buttons), per_row)]


def selection_key(section, player_id):
    return f"{section}:{player_id}"


def _stamp(r):
    return f"Datos de {review._when(r['now'])}"


def menu(r, selected):
    def count(code):
        return len(r[SECTIONS[code][1]])

    keyboard = [
        [_button(f"🛒 Mercado ({count('mer')})", "v:mer:TODOS:0"),
         _button(f"🔓 En 48 h ({count('48h')})", "v:48h:TODOS:0")],
        [_button(f"🔓 Libres ({count('lib')})", "v:lib:TODOS:0"),
         _button(f"👥 Mi plantilla ({count('pla')})", "v:pla:TODOS:0")],
        [_button(f"⭐ Mi selección ({len(selected)})", "v:sel:TODOS:0")],
        [_button("ℹ️ Información", "i"), _button("📋 Órdenes", "l")],
    ]
    return "\n\n".join(review.header_blocks(r) + [_stamp(r)]), keyboard


def section(r, code, position, page, selected):
    if code == "sel":
        return selection(r, selected)
    title, key, kind, selectable = SECTIONS[code]
    items = [i for i in r[key] if position in ("TODOS", i["pos"])]
    pages = max(1, (len(items) + PAGE_SIZE - 1) // PAGE_SIZE)
    page = max(0, min(page, pages - 1))
    shown = items[page * PAGE_SIZE:(page + 1) * PAGE_SIZE]
    now = review._parse(r["now"])

    head = f"{title} · {position.lower() if position == 'TODOS' else position}"
    head += f" · {len(items)} jugadores\n{_stamp(r)}"
    blocks = [head] + [review.player_block(i, now, kind) for i in shown]
    if not shown:
        blocks.append("Nadie con ese filtro.")
    elif selectable:
        blocks.append("Pulsa un nombre para añadirlo o quitarlo de tu selección.")

    keyboard = []
    if selectable:
        keyboard += _rows([
            _button(("⭐ " if selection_key(code, i["id"]) in selected else "☆ ") + i["name"],
                    f"t:{code}:{position}:{page}:{i['id']}") for i in shown], 2)
    keyboard.append([_button(f"·{p.title()}·" if p == position else p.title(),
                             f"v:{code}:{p}:0") for p in POSITIONS])
    if pages > 1:
        keyboard.append([
            _button("◀", f"v:{code}:{position}:{(page - 1) % pages}"),
            _button(f"{page + 1}/{pages}", f"v:{code}:{position}:{page}"),
            _button("▶", f"v:{code}:{position}:{(page + 1) % pages}")])
    keyboard.append([_button(f"⭐ Mi selección ({len(selected)})", "v:sel:TODOS:0"),
                     _button("⬅ Menú", "m")])
    return "\n\n".join(blocks), keyboard


def find(r, code, player_id):
    if code not in SECTIONS:
        return None
    return next((i for i in r[SECTIONS[code][1]] if str(i["id"]) == str(player_id)), None)


def selection(r, selected):
    """The players the user marked, with what they would cost together."""
    blocks, buttons, total = [f"⭐ MI SELECCIÓN\n{_stamp(r)}"], [], 0
    now = review._parse(r["now"])
    for key, saved in selected.items():
        code, player_id = key.split(":", 1)
        item = find(r, code, player_id)
        label = SECTIONS[code][0]
        if item is None:
            blocks.append(f"✖ {saved['name']}: ya no está en {label}.")
        else:
            blocks.append(f"{label}\n{review.player_block(item, now, SECTIONS[code][2])}")
            auction = code == "mer" and item["seller"] == "LaLiga"
            total += item["ideal"] if auction else item["price"]
        buttons.append(_button(f"Quitar {saved['name']}", f"x:{key}"))
    if not selected:
        blocks.append("Todavía no has marcado a nadie.")
    else:
        verdict = "cabe" if total <= r["budget"] else "NO cabe"
        blocks.append(
            f"Coste conjunto (puja ideal en subastas, precio pedido o cláusula en el resto): "
            f"{review._m(total)}\nDisponible: {review._m(r['budget'])} → {verdict}\n"
            "Nada se envía hasta que prepares las órdenes y las confirmes.")
    keyboard = _rows(buttons, 2)
    if selected:
        keyboard.insert(0, [_button("📝 Preparar órdenes", "o")])
        keyboard.append([_button("🗑 Vaciar selección", "z")])
    keyboard.append([_button("⬅ Menú", "m")])
    return "\n\n".join(blocks), keyboard
