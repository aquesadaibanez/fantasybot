"""Telegram screens for preparing, confirming and listing orders."""

from . import bot_views, limits, orders, review

HISTORY_SHOWN = 10


def _button(text, data):
    return {"text": text, "callback_data": data}


def _items(r, selected):
    """(key, section, item or None, saved) for every selected player."""
    for key, saved in selected.items():
        code, player_id = key.split(":", 1)
        yield key, code, bot_views.find(r, code, player_id), saved


def draft(r, selected, amounts):
    """What would be ordered, with the amounts still editable."""
    blocks, keyboard, ready = ["📝 PREPARAR ÓRDENES"], [], 0
    for key, code, item, saved in _items(r, selected):
        if item is None:
            blocks.append(f"✖ {saved['name']}: ya no está disponible.")
            continue
        ready += 1
        kind = orders.kind_of(code, item)
        amount = amounts.get(key, orders.default_amount(code, item))
        lines = [f"{orders.ACTIONS[kind]} · {item['name']}: {review._m(amount)}"]
        if kind == "auction":
            lines.append(f"Valor {review._m(item['price'])} · puja ideal "
                         f"{review._m(item['ideal'])} · cierra {review._when(item['closes'])}")
        elif kind == "offer":
            lines.append(f"Pide {review._m(item['price'])} · puja ideal "
                         f"{review._m(item['ideal'])} · se envía al confirmar")
        else:
            unlock = item.get("unlock")
            later = unlock and review._parse(unlock) > review._parse(r["now"])
            lines.append("Se paga al liberarse, " + review._when(unlock) if later
                         else "Se paga al confirmar")
        blocks.append("\n".join(lines))
        if kind != "clause":
            keyboard.append([_button(f"✏️ Cambiar cifra: {item['name']}", f"e:{key}")])
    if not ready:
        blocks.append("Marca jugadores en Mercado o Cláusulas para preparar órdenes.")
    else:
        keyboard.append([_button("➡️ Ver plan", "p")])
    keyboard.append([_button("⭐ Mi selección", "v:sel:TODOS:0"), _button("⬅ Menú", "m")])
    return "\n\n".join(blocks), keyboard


def plan(r, built, rejected, already, token, live, double=False):
    """The exact orders that a press of "Ejecutar" would create."""
    total = sum(o["amount"] for o in built)
    free = r["budget"] - already
    blocks = ["🧾 PLAN" if live else "🧾 PLAN — SIMULACIÓN (no se enviará nada)"]
    for o in built:
        when = ("al confirmar" if review._parse(o["run_at"]) <= review._parse(r["now"])
                else review._when(o["run_at"]))
        line = f"• {orders.ACTIONS[o['kind']]} {o['name']}: {review._m(o['amount'])} · {when}"
        if orders.overpriced(o):
            line += f"\n  ⚠️ más de un 20% sobre la puja ideal ({review._m(o['ideal'])})"
        blocks.append(line)
    blocks += [f"✖ {name}: {why}" for name, why in rejected]
    summary = f"Total: {review._m(total)}\nDisponible: {review._m(free)}"
    if already:
        summary += f" (ya descontados {review._m(already)} de órdenes programadas)"
    blocks.append(summary)

    back = [_button("✏️ Volver", "o"), _button("Cancelar", "no")]
    if not built:
        return "\n\n".join(blocks), [back]
    if total > free:
        blocks.append("⛔ No cabe sin bajar de tu reserva. Quita o reduce algo.")
        return "\n\n".join(blocks), [back]
    if any(o["run_at"] > r["now"] for o in built):
        blocks.append("Lo programado necesita el Mac encendido y el bot abierto a esa hora.")
    if double:
        blocks.append("⚠️ Hay cifras muy por encima de la puja ideal. ¿Seguro?")
        confirm = _button("⚠️ Sí, ejecutar igualmente", f"ok2:{token}")
    else:
        confirm = _button("✅ Ejecutar" if live else "🧪 Simular", f"ok:{token}")
    return "\n\n".join(blocks), [[confirm], back]


def listing(all_orders):
    pending = [o for o in all_orders if o["status"] in orders.ACTIVE]
    past = [o for o in all_orders if o["status"] not in orders.ACTIVE][-HISTORY_SHOWN:]
    blocks = ["📋 ÓRDENES",
              "Escritura en el juego: "
              + ("ACTIVADA" if limits.writes_allowed() else "desactivada (simulación)")]
    if pending:
        blocks.append("\n".join(orders.describe(o) for o in pending))
    if past:
        blocks.append("Últimas:\n" + "\n".join(orders.describe(o) for o in past))
    if not pending and not past:
        blocks.append("No hay órdenes.")
    keyboard = [[_button(f"Cancelar {o['name']}", f"c:{o['id']}")]
                for o in pending if o["status"] == "scheduled"]
    keyboard.append([_button("⬅ Menú", "m")])
    return "\n\n".join(blocks), keyboard
