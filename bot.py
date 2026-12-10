"""Natural-language order parsing with strict menu validation."""

import json
import os
import re
from collections import defaultdict
from pathlib import Path

from contract import Event, OrderLine, Reply
from contract.llm_cache import cached


with (Path(__file__).resolve().parent / "menu.json").open(encoding="utf-8") as menu_file:
    MENU = json.load(menu_file)


_MODEL = os.environ.get("GEMINI_MODEL", "gemini-2.5-flash")


def _ask_model(text):
    """Return model text; importing the optional SDK is deferred until needed."""
    api_key = os.environ.get("GEMINI_API_KEY")
    if not api_key:
        return None

    from google import genai

    client = genai.Client(api_key=api_key)
    items = [
        {"name": item["name"], "aliases": item.get("aliases", [])}
        for item in MENU["items"]
    ]
    prompt = f"""從這句點單抽取 JSON，不要解釋，只回傳一個 JSON 物件：
{{"item": 品名或別名或 null, "size": "M"/"L"/null, "sugar": 菜單甜度或 null, "ice": 菜單冰量或 null, "qty": 正整數}}
品項只能從以下清單選；無法確定時 item 必須是 null：{json.dumps(items, ensure_ascii=False)}
size_names={json.dumps(MENU['size_names'], ensure_ascii=False)}
sugar_levels={json.dumps(MENU['sugar_levels'], ensure_ascii=False)}
ice_levels={json.dumps(MENU['ice_levels'], ensure_ascii=False)}
只可將明確的同義寫法換成清單中對應的值；沒寫的 size/sugar/ice 用 null；未提數量視為 1。
點單：{text}"""
    response = client.models.generate_content(model=_MODEL, contents=prompt)
    return response.text


def _json_object(raw):
    if not isinstance(raw, str):
        return None
    match = re.search(r"\{.*\}", raw, flags=re.DOTALL)
    if not match:
        return None
    try:
        value = json.loads(match.group(0))
    except (json.JSONDecodeError, TypeError):
        return None
    return value if isinstance(value, dict) else None


def _find_item(name):
    if not isinstance(name, str) or not name.strip():
        return None
    needle = name.strip()
    hits = [
        item for item in MENU["items"]
        if needle == item["name"] or needle in item.get("aliases", [])
    ]
    return hits[0] if len(hits) == 1 else None


def _local_parse_order(text, user):
    """Parse clear menu names and options locally when no usable model result exists."""
    normalized = re.sub(r"[\s，。、,]+", "", text)
    candidates = []
    for item in MENU["items"]:
        for term in [item["name"], *item.get("aliases", [])]:
            term_normalized = re.sub(r"\s+", "", term)
            if term_normalized and term_normalized in normalized:
                candidates.append((len(term_normalized), item))
    if not candidates:
        return None
    longest = max(length for length, _ in candidates)
    item_ids = {item["id"] for length, item in candidates if length == longest}
    if len(item_ids) != 1:
        return None
    item = next(item for length, item in candidates if length == longest)

    size_matches = set()
    if re.search(r"大杯|(?<![A-Za-z])L(?![A-Za-z])", text, re.IGNORECASE):
        size_matches.add("L")
    if re.search(r"中杯|(?<![A-Za-z])M(?![A-Za-z])", text, re.IGNORECASE):
        size_matches.add("M")
    if re.search(r"(?<![\u4e00-\u9fff])大(?![\u4e00-\u9fff])", text):
        size_matches.add("L")
    if re.search(r"(?<![\u4e00-\u9fff])中(?![\u4e00-\u9fff])", text):
        size_matches.add("M")
    if len(size_matches) > 1:
        return None
    size = next(iter(size_matches), None)

    sugar_aliases = {
        "七分糖": "少糖",
        "五分糖": "半糖",
        "三分糖": "微糖",
        "零糖": "無糖",
        "正常甜": "全糖",
    }
    ice_aliases = {
        "冰塊少一點": "少冰",
        "冰塊正常": "正常冰",
        "熱的": "熱",
        "溫的": "溫",
    }

    def find_level(levels, aliases):
        matches = {level for level in levels if level in text}
        matches.update(target for alias, target in aliases.items() if alias in text)
        if not matches:
            return None
        # Prefer the most specific spelling: e.g. 常溫 contains 溫.
        longest = max(map(len, matches))
        best = {value for value in matches if len(value) == longest}
        return next(iter(best)) if len(best) == 1 else ...

    sugar = find_level(MENU["sugar_levels"], sugar_aliases)
    ice = find_level(MENU["ice_levels"], ice_aliases)
    if sugar is ... or ice is ...:
        return None

    qty_matches = re.findall(r"(?:x|X|×)\s*(\d+)|(\d+)\s*杯", text)
    quantities = [int(a or b) for a, b in qty_matches]
    chinese_qty = {"一杯": 1, "兩杯": 2, "二杯": 2, "三杯": 3, "四杯": 4, "五杯": 5}
    quantities.extend(value for phrase, value in chinese_qty.items() if phrase in text)
    if len(set(quantities)) > 1 or (quantities and quantities[0] < 1):
        return None
    qty = quantities[0] if quantities else 1
    price = item["sizes"].get(size) * qty if size is not None else None
    return OrderLine(
        person=str(user), item_id=item["id"], size=size,
        sugar=sugar, ice=ice, qty=qty, price=price,
    )


def _allowed(value, allowed):
    if value is None:
        return None
    if isinstance(value, str) and value in allowed:
        return value
    return ...


def parse_order(text, user):
    """一句完整的點單 → 一個 OrderLine；不是能做的單就回傳 None，不要猜。"""
    if not isinstance(text, str) or not text.strip():
        return None
    # Accept clear, exact menu orders deterministically; use the model only for
    # natural-language variants that the local parser cannot safely resolve.
    local_order = _local_parse_order(text, user)
    if local_order is not None:
        return local_order
    try:
        raw = cached(["order_parse", _MODEL, MENU, text], lambda: _ask_model(text))
    except Exception:
        return _local_parse_order(text, user)
    data = _json_object(raw)
    if data is None:
        return _local_parse_order(text, user)

    item = _find_item(data.get("item"))
    if item is None:
        return _local_parse_order(text, user)
    size = _allowed(data.get("size"), ["M", "L"])
    sugar = _allowed(data.get("sugar"), MENU["sugar_levels"])
    ice = _allowed(data.get("ice"), MENU["ice_levels"])
    if size is ... or sugar is ... or ice is ...:
        return _local_parse_order(text, user)

    qty = data.get("qty", 1)
    if isinstance(qty, bool) or not isinstance(qty, int) or qty < 1:
        return _local_parse_order(text, user)
    price = item["sizes"].get(size) * qty if size is not None else None
    return OrderLine(
        person=str(user),
        item_id=item["id"],
        size=size,
        sugar=sugar,
        ice=ice,
        qty=qty,
        price=price,
    )


def new_state():
    """Create isolated state for one group conversation."""
    return {
        "seen": set(),
        "orders": [],
        "last_order": None,
        "closed": False,
    }


def _reprice(line):
    if line.size is None:
        line.price = None
        return
    item = next((entry for entry in MENU["items"] if entry["id"] == line.item_id), None)
    line.price = item["sizes"].get(line.size) * line.qty if item else None


def _summary(state):
    grouped = {}
    per_person = defaultdict(int)
    cups = 0
    amount = 0
    for line in state["orders"]:
        if line.status != "ok":
            continue
        key = (line.item_id, line.size, line.sugar, line.ice)
        grouped[key] = grouped.get(key, 0) + line.qty
        if line.price is not None:
            per_person[line.person] += line.price
            amount += line.price
        cups += line.qty

    lines = [f"【{MENU['store']}】"]
    for (item_id, size, sugar, ice), qty in grouped.items():
        item = next((entry for entry in MENU["items"] if entry["id"] == item_id), None)
        name = item["name"] if item else item_id
        lines.append(f"{name} {MENU['size_names'].get(size, '待確認')} {sugar or '待確認'} {ice or '待確認'} × {qty}")
    lines.append(f"共 {cups} 杯，NT${amount}")
    lines.append("分帳：" + (" · ".join(f"{person} {value}" for person, value in per_person.items()) or "無"))
    return "\n".join(lines)


def _clarify(event, text):
    return Reply(to_event=event.id, user=event.user, text=text, kind="clarify")


def handle(event: Event, state):
    """Apply one group event, ignoring duplicate deliveries and post-close orders."""
    if event.id in state["seen"]:
        return state, []
    state["seen"].add(event.id)

    if event.type == "sticker":
        return state, []
    if event.type in ("audio", "image"):
        return state, [_clarify(event, "我目前無法辨識這則語音或圖片，請改用文字輸入訂單。")]
    if event.type != "text" or not isinstance(event.text, str):
        return state, []

    text = event.text.strip()
    if text == "/結單":
        state["closed"] = True
        return state, [Reply(to_event=event.id, user=event.user, text=_summary(state), kind="summary")]
    if state["closed"]:
        return state, [Reply(to_event=event.id, user=event.user, text="已結單，這筆不會加入訂單。", kind="other")]

    if text in ("+1", "+ 1") or "跟" in text and "一樣" in text:
        previous = state.get("last_order")
        if previous is None:
            return state, [_clarify(event, "請告訴我你要複製哪一杯，或重新輸入完整訂單。")]
        copied = OrderLine(**{**vars(previous), "person": event.user, "toppings": list(previous.toppings)})
        state["orders"].append(copied)
        state["last_order"] = copied
        return state, [Reply(to_event=event.id, user=event.user, text="收到，已照上一杯記下。", kind="confirm")]

    # Apply a clear preference correction to the user's latest order.
    if any(word in text for word in ("改", "換成", "改成")):
        own = next((line for line in reversed(state["orders"]) if line.person == event.user), None)
        if own:
            changed = False
            for value in MENU["sugar_levels"]:
                if value in text:
                    own.sugar = value
                    changed = True
            sugar_aliases = {"三分糖": "微糖", "五分糖": "半糖", "零糖": "無糖", "正常甜": "全糖"}
            for alias, value in sugar_aliases.items():
                if alias in text:
                    own.sugar = value
                    changed = True
            for value in MENU["ice_levels"]:
                if value in text:
                    own.ice = value
                    changed = True
            for alias, value in {"冰塊少一點": "少冰", "冰塊正常": "正常冰"}.items():
                if alias in text:
                    own.ice = value
                    changed = True
            if "大杯" in text or re.search(r"(?<![A-Za-z])L(?![A-Za-z])", text):
                own.size = "L"
                changed = True
            elif "中杯" in text or re.search(r"(?<![A-Za-z])M(?![A-Za-z])", text):
                own.size = "M"
                changed = True
            if changed:
                own.status = "ok" if all((own.size, own.sugar, own.ice)) else "待確認"
                _reprice(own)
                state["last_order"] = own
                return state, [Reply(to_event=event.id, user=event.user, text="收到，已更新你的訂單。", kind="confirm")]

    order = parse_order(text, event.user)
    if order is not None:
        # The sender can explicitly place an order for another named person.
        helper = re.search(r"幫\s*([\u4e00-\u9fffA-Za-z0-9]+)\s*(?:點|買)", text)
        if helper:
            order.person = helper.group(1)
        if not all((order.size, order.sugar, order.ice)):
            order.status = "待確認"
            state["orders"].append(order)
            state["last_order"] = order
            missing = []
            if not order.size:
                missing.append("大小")
            if not order.sugar:
                missing.append("甜度")
            if not order.ice:
                missing.append("冰塊")
            return state, [_clarify(event, f"請補充{ '、'.join(missing) }。")]
        order.status = "ok"
        state["orders"].append(order)
        state["last_order"] = order
        return state, [Reply(to_event=event.id, user=event.user, text="收到，已記下你的訂單。", kind="confirm")]

    orderish = any(token in text for token in ("杯", "我要", "我也要", "點", "珍奶", "奶茶", "紅茶", "綠茶", "青茶", "拿鐵"))
    if orderish:
        return state, [_clarify(event, "我無法確認這個品項或規格，請改用菜單上的品名和選項重新輸入。")]
    return state, []


def export_table(state):
    """Return a detached snapshot of orders that existed before /結單."""
    return [
        OrderLine(**{**vars(line), "toppings": list(line.toppings)})
        for line in state["orders"]
    ]
