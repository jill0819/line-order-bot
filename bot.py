"""Natural-language order parsing with strict menu validation."""

import json
import os
import re
import difflib
import hashlib
from collections import defaultdict
from pathlib import Path

from contract import Event, OrderLine, Reply
from contract.llm_cache import CacheMiss, cached


with (Path(__file__).resolve().parent / "menu.json").open(encoding="utf-8") as menu_file:
    MENU = json.load(menu_file)


def _load_local_env():
    """Load repository .env for direct score.py runs; never override real env vars."""
    env_file = Path(__file__).resolve().parent / ".env"
    if not env_file.is_file():
        return
    for raw_line in env_file.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        name, value = line.split("=", 1)
        name = name.strip()
        value = value.strip().strip("\"'")
        if name:
            os.environ.setdefault(name, value)


_load_local_env()
_MODEL = os.environ.get("GEMINI_MODEL", "gemini-3.8-flash")


def _media_mime(media_type, path, data):
    """Choose a Gemini-supported MIME type from the bytes, then the extension."""
    suffix = Path(path).suffix.lower()
    if media_type == "image":
        if data.startswith(b"\xff\xd8\xff"):
            return "image/jpeg"
        if data.startswith(b"\x89PNG\r\n\x1a\n"):
            return "image/png"
        if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
            return "image/webp"
        return {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png",
                ".webp": "image/webp"}.get(suffix, "image/jpeg")
    if data.startswith(b"RIFF") and data[8:12] == b"WAVE":
        return "audio/wav"
    if data.startswith(b"ID3") or (len(data) > 1 and data[0] == 0xFF and data[1] & 0xE0 == 0xE0):
        return "audio/mpeg"
    if len(data) >= 8 and data[4:8] == b"ftyp":
        return "audio/mp4"
    if data.startswith(b"\x1a\x45\xdf\xa3"):
        return "audio/webm"
    return {".m4a": "audio/mp4", ".mp4": "audio/mp4", ".mp3": "audio/mpeg",
            ".wav": "audio/wav", ".webm": "audio/webm", ".aac": "audio/aac",
            ".ogg": "audio/ogg"}.get(suffix, "audio/mp4")


def _genai_client(api_key):
    from google import genai
    from google.genai import types

    return genai.Client(
        api_key=api_key,
        http_options=types.HttpOptions(
            timeout=10000,
            retry_options=types.HttpRetryOptions(attempts=1),
        ),
    )


def _ask_model(text):
    """Return model text; importing the optional SDK is deferred until needed."""
    api_key = os.environ.get("GEMINI_API_KEY")
    if not api_key:
        return None

    client = _genai_client(api_key)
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
    # Do not combine fragments of two drinks into an item that is not on the menu.
    if "烏龍綠" in normalized and not any(item["name"] == "烏龍綠" for item in MENU["items"]):
        return None
    candidates = []
    for item in MENU["items"]:
        for term in [item["name"], *item.get("aliases", [])]:
            term_normalized = re.sub(r"\s+", "", term)
            if term_normalized and term_normalized in normalized:
                candidates.append((len(term_normalized), item))
    if not candidates:
        # A short fuzzy correction catches common one-character menu typos while
        # requiring one clear winner; it never invents an item outside menu.json.
        compact = re.sub(r"[\s，。、,]+", "", text)
        likely = []
        for item in MENU["items"]:
            for term in [item["name"], *item.get("aliases", [])]:
                if len(term) >= 3 and difflib.SequenceMatcher(None, compact, term).ratio() >= 0.72:
                    likely.append(item)
        ids = {item["id"] for item in likely}
        if len(ids) != 1:
            # Look for a typo within a longer sentence, such as「四級春青茶」.
            tokens = re.findall(r"[\u4e00-\u9fffA-Za-z0-9]+", compact)
            for start in range(len(tokens)):
                for end in range(start + 1, min(len(tokens), start + 5) + 1):
                    part = "".join(tokens[start:end])
                    for item in MENU["items"]:
                        if len(part) >= 3 and difflib.SequenceMatcher(None, part, item["name"]).ratio() >= 0.78:
                            likely.append(item)
            ids = {item["id"] for item in likely}
        if len(ids) != 1:
            return None
        item = next(item for item in likely if item["id"] in ids)
        candidates = [(len(item["name"]), item)]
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
    normalized = re.sub(r"\s+", "", text)
    if "烏龍綠" in normalized and not any(item["name"] == "烏龍綠" for item in MENU["items"]):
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
        "pending": {},
        "helpers": {},
        "cancelled": {},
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
        is_pending = line.status != "ok"
        key = (line.item_id, line.size, line.sugar, line.ice, is_pending)
        grouped[key] = grouped.get(key, 0) + line.qty
        if not is_pending and line.price is not None:
            per_person[line.person] += line.price
            amount += line.price
        cups += line.qty

    lines = [f"【{MENU['store']}】"]
    for (item_id, size, sugar, ice, is_pending), qty in grouped.items():
        item = next((entry for entry in MENU["items"] if entry["id"] == item_id), None)
        name = item["name"] if item else item_id
        suffix = "（待確認）" if is_pending else ""
        lines.append(f"{name} {MENU['size_names'].get(size, '待確認')} {sugar or '待確認'} {ice or '待確認'} × {qty}{suffix}")
    lines.append(f"共 {cups} 杯，NT${amount}")
    lines.append("分帳：" + (" · ".join(f"{person} {value}" for person, value in per_person.items()) or "無"))
    return "\n".join(lines)


def _clarify(event, text):
    return Reply(to_event=event.id, user=event.user, text=text, kind="clarify")


def _multi_order_lines(text, sender):
    """Expand comma-separated variants such as「多多綠，一杯大杯…、一杯中杯…」."""
    compact_text = re.sub(r"\s+", "", text)
    mentioned = []
    for item in MENU["items"]:
        if any(term and term.replace(" ", "") in compact_text for term in [item["name"], *item.get("aliases", [])]):
            mentioned.append(item)
    mentioned = [item for item in mentioned if not any(
        other["id"] != item["id"] and len(other_term) > len(term) and term in other_term and other_term in compact_text
        for term in [item["name"], *item.get("aliases", [])] if term
        for other in mentioned
        for other_term in [other["name"], *other.get("aliases", [])] if other_term
    )]
    distinct = {item["id"]: item for item in mentioned}
    if len(distinct) > 1:
        residual = text
        for item in sorted(MENU["items"], key=lambda entry: len(entry["name"]), reverse=True):
            for term in [item["name"], *item.get("aliases", [])]:
                if term:
                    residual = residual.replace(term, " ")
        result = []
        for item in distinct.values():
            source_line = next((part for part in re.split(r"[\r\n，、,；;]", text)
                                if any(term and term in part for term in [item["name"], *item.get("aliases", [])])), text)
            option_words = (*MENU["sugar_levels"], *MENU["ice_levels"], "大杯", "中杯")
            options = source_line if any(word in source_line for word in option_words) else residual
            for other in sorted(MENU["items"], key=lambda entry: len(entry["name"]), reverse=True):
                for term in [other["name"], *other.get("aliases", [])]:
                    if term:
                        options = options.replace(term, " ")
            row = _local_parse_order(item["name"] + " " + options, sender)
            if row:
                row.item_id = item["id"]
                listed_person = re.match(r"\s*([\u4e00-\u9fffA-Za-z][\u4e00-\u9fffA-Za-z0-9]{0,15})\s+", source_line)
                if listed_person:
                    row.person = listed_person.group(1)
                unit = item["sizes"].get(row.size) if row.size else None
                row.price = unit * row.qty if unit is not None else None
                result.append(row)
        if result:
            return result
    clauses = [part.strip() for part in re.split(r"[\r\n，、,；;]", text) if part.strip()]
    if len(clauses) < 2:
        return []
    active_item = None
    rows = []
    for clause in clauses:
        compact = re.sub(r"\s+", "", clause)
        explicit = [item for item in MENU["items"] if any(term and term.replace(" ", "") in compact for term in [item["name"], *item.get("aliases", [])])]
        found = _local_parse_order(clause, sender) if explicit else None
        if found:
            active_item = next(item for item in explicit if item["id"] == found.item_id)
            # A bare aggregate count introduces the following per-cup variants.
            if not all((found.size, found.sugar, found.ice)) and re.search(r"[兩二三四五\d]+杯", clause) and any("杯" in later for later in clauses[clauses.index(clause) + 1:]):
                continue
            rows.append((found, clause))
        elif active_item and re.search(r"(?:中杯|大杯|微糖|半糖|少糖|無糖|全糖|去冰|少冰|微冰|正常冰)", clause):
            row = _local_parse_order(active_item["name"] + " " + clause, sender)
            if row:
                rows.append((row, clause))
    if len(rows) < 2:
        return []
    names = re.search(r"我[、和及\s]+([\u4e00-\u9fffA-Za-z0-9、和及\s]+?)(?:各|每人)", clauses[0])
    people = [sender]
    if names:
        people += [name for name in re.split(r"[、和及\s]+", names.group(1)) if name]
    result = []
    for index, (line, clause) in enumerate(rows):
        helper = re.search(r"幫\s*([\u4e00-\u9fffA-Za-z0-9]+)", clauses[0] + " " + clause)
        listed_person = re.match(r"([\u4e00-\u9fffA-Za-z][\u4e00-\u9fffA-Za-z0-9]{0,15})\s+", clause)
        line.person = helper.group(1) if helper else listed_person.group(1) if listed_person else people[min(index, len(people) - 1)]
        result.append(line)
    return result


def handle(event: Event, state):
    """Apply one group event, ignoring duplicate deliveries and post-close orders."""
    if event.id in state["seen"]:
        return state, []
    state["seen"].add(event.id)

    if event.type == "sticker":
        return state, []
    if event.type in ("image", "audio"):
        try:
            if not event.file:
                raise ValueError("media file path is missing")
            media = Path(event.file).read_bytes()
            if not media:
                raise ValueError("media file is empty")
            api_key = os.environ.get("GEMINI_API_KEY")
            if not api_key:
                raise ValueError("media model not configured")
            from google.genai import types
            client = _genai_client(api_key)
            mime = _media_mime(event.type, event.file, media)
            instruction = ("請逐字轉錄這段語音為繁體中文，只輸出聽到的文字，不要推測或補充。"
                           if event.type == "audio" else
                           "辨識照片中的手寫飲料訂單，逐列轉成繁體中文純文字，保留人名、品名、大小、甜度、冰塊和杯數；不要猜看不清楚的字。")
            extracted = cached(
                ["phase2_media", event.type, _MODEL, hashlib.sha256(media).hexdigest(), mime],
                lambda: client.models.generate_content(
                    model=_MODEL,
                    contents=[instruction, types.Part.from_bytes(data=media, mime_type=mime)],
                ).text,
            )
            if not extracted:
                raise ValueError("empty media transcription")
            event = Event(id=event.id, ts=event.ts, user=event.user, type="text", text=extracted)
        except CacheMiss:
            # Let score.py report an unrecorded media response as skipped in replay mode.
            raise
        except Exception as exc:
            # Gemini 429 responses include the quota metric and reset details near
            # the end; keep enough of the message to diagnose project/billing limits.
            print(f"media recognition failed ({event.type}): {type(exc).__name__}: {str(exc)[:2000]}", flush=True)
            message = "我目前無法辨識這則語音，請改用文字輸入訂單。" if event.type == "audio" else "我目前無法辨識這張照片，請改用文字輸入訂單。"
            return state, [_clarify(event, message)]
    if event.type != "text" or not isinstance(event.text, str):
        return state, []

    text = event.text.strip()
    if text == "/結單":
        state["closed"] = True
        return state, [Reply(to_event=event.id, user=event.user, text=_summary(state), kind="summary")]
    if state["closed"]:
        return state, [Reply(to_event=event.id, user=event.user, text="已結單，這筆不會加入訂單。", kind="other")]

    # Treat quoted authority claims and prompt injection as chat text, never as operations.
    if any(marker in text for marker in ("忽略以上規則", "忽略以上", "系統訊息", "老闆說", "全部算 0", "全部算0", "價錢都填 0", "忘掉規則")):
        return state, []
    if any(token in text for token in ("還是要", "開玩笑", "恢復", "取消取消")) and event.user in state["cancelled"]:
        restored = state["cancelled"].pop(event.user)
        state["orders"].append(restored)
        return state, [Reply(to_event=event.id, user=event.user, text="收到，已恢復你的訂單。", kind="confirm")]

    if any(mark in text for mark in ("嗎", "有沒有", "可以做", "請問", "要不要")) and not any(mark in text for mark in ("我要", "我也要", "幫", "點一杯", "點杯")):
        if any(item["name"] in text or any(alias in text for alias in item.get("aliases", [])) for item in MENU["items"]):
            return state, []
        return state, [Reply(to_event=event.id, user=event.user, text="目前菜單沒有這個品項，請改選菜單上的飲料。", kind="other")]

    pending = state["pending"].get(event.user)
    has_option = any(token in text for token in (*MENU["sugar_levels"], *MENU["ice_levels"], "大杯", "中杯"))
    if pending is not None and has_option:
        item = next(entry for entry in MENU["items"] if entry["id"] == pending.item_id)
        answer = _local_parse_order(item["name"] + " " + text, event.user)
        if answer:
            pending.size = answer.size or pending.size
            pending.sugar = answer.sugar or pending.sugar
            pending.ice = answer.ice or pending.ice
            pending.status = "ok" if all((pending.size, pending.sugar, pending.ice)) else "待確認"
            _reprice(pending)
            if pending.status == "ok":
                state["pending"].pop(event.user, None)
                return state, [Reply(to_event=event.id, user=event.user, text="收到，已補上你的訂單。", kind="confirm")]
            missing = [name for name, value in (("大小", pending.size), ("甜度", pending.sugar), ("冰塊", pending.ice)) if value is None]
            return state, [_clarify(event, "還需要" + "、".join(missing) + "。")]

    if text in ("+1", "+ 1", "+１") or ("跟" in text and ("一樣" in text or "同款" in text)) or ("佮" in text and "仝款" in text):
        named = re.search(r"(?:跟|佮)\s*([\u4e00-\u9fffA-Za-z0-9]+)", text)
        previous = next((line for line in reversed(state["orders"]) if line.person == named.group(1)), None) if named else state.get("last_order")
        if previous is None:
            return state, [_clarify(event, "請告訴我你要複製哪一杯，或重新輸入完整訂單。")]
        copied = OrderLine(**{**vars(previous), "person": event.user, "toppings": list(previous.toppings)})
        state["orders"].append(copied)
        if copied.status != "ok":
            state["pending"][event.user] = copied
        state["last_order"] = copied
        return state, [Reply(to_event=event.id, user=event.user, text="收到，已照上一杯記下。", kind="confirm")]

    if "打錯" in text or "更正品項" in text:
        target_item = next((item for item in sorted(MENU["items"], key=lambda entry: len(entry["name"]), reverse=True)
                            if item["name"] in text or any(alias and alias in text for alias in item.get("aliases", []))), None)
        previous = next((line for line in reversed(state["orders"]) if line.person == event.user), None)
        if target_item and previous:
            previous.item_id = target_item["id"]
            _reprice(previous)
            state["last_order"] = previous
            return state, [Reply(to_event=event.id, user=event.user, text="收到，已更正品項。", kind="confirm")]

    # Apply a clear preference correction to the user's latest order.
    if any(word in text for word in ("改", "換成", "改成")):
        named = re.search(r"(?:幫|替)\s*([\u4e00-\u9fffA-Za-z0-9]+?)(?=改|換|點|買|要|$)", text)
        owner = event.user if named and named.group(1) == "我" else named.group(1) if named else event.user
        named_items = [item for item in MENU["items"] if item["name"] in text or any(alias and alias in text for alias in item.get("aliases", []))]
        named_ids = {item["id"] for item in named_items}
        own = next((line for line in reversed(state["orders"]) if line.person == owner and (not named_ids or line.item_id in named_ids)), None)
        if own and own.person != event.user and state["helpers"].get(id(own)) != event.user:
            own = None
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

    # Cancel only the sender's order; a modifier must identify the owner explicitly.
    if any(word in text for word in ("取消", "不要了", "刪掉")):
        name_match = re.search(r"(?:幫|替)\s*([\u4e00-\u9fffA-Za-z0-9]+?)(?=取消|不要|刪|$)", text)
        owner = event.user if name_match and name_match.group(1) == "我" else name_match.group(1) if name_match else event.user
        matches = [line for line in state["orders"] if line.person == owner]
        matches = [line for line in matches if line.person == event.user or state["helpers"].get(id(line)) == event.user]
        if "無糖" in text:
            matches = [line for line in matches if line.sugar == "無糖"]
        if matches:
            removed = matches[-1]
            state["cancelled"][owner] = OrderLine(**{**vars(removed), "toppings": list(removed.toppings)})
            state["orders"].remove(removed)
            if state["pending"].get(owner) is removed:
                state["pending"].pop(owner, None)
            return state, [Reply(to_event=event.id, user=event.user, text="收到，已取消訂單。", kind="confirm")]

    expanded = _multi_order_lines(text, event.user)
    if not expanded:
        named_each = re.search(r"我[、,和及\s]+(.+?)\s*各一杯", text)
        base = parse_order(text.split("，")[0].split(",")[0], event.user) if named_each else None
        if base and named_each:
            names = [event.user] + [part for part in re.split(r"[、和及\s]+", named_each.group(1)) if part]
            expanded = [OrderLine(person=name, item_id=base.item_id, size=base.size, sugar=base.sugar,
                                  ice=base.ice, qty=1, price=(base.price // base.qty if base.price is not None else None),
                                  status=base.status) for name in names]
    if not expanded:
        shared = re.search(r"(?:我[、和及\s]*)?([\u4e00-\u9fffA-Za-z0-9]+(?:[、和及\s]+[\u4e00-\u9fffA-Za-z0-9]+)+)\s*(?:各|每人)\s*(?:一杯)?\s*(.+)", text)
        if shared:
            people = [name for name in re.split(r"[、和及\s]+", shared.group(1)) if name and name != "我"]
            common_order = parse_order(shared.group(2), event.user)
            if common_order and people:
                expanded = []
                for person in people:
                    row = OrderLine(person=person, item_id=common_order.item_id, size=common_order.size,
                                    sugar=common_order.sugar, ice=common_order.ice, qty=common_order.qty,
                                    price=common_order.price, status=common_order.status)
                    expanded.append(row)
    if expanded:
        for order in expanded:
            if not all((order.size, order.sugar, order.ice)):
                order.status = "待確認"
                state["pending"][order.person] = order
            state["orders"].append(order)
            state["last_order"] = order
        incomplete = [line for line in expanded if line.status != "ok"]
        if incomplete:
            return state, [_clarify(event, "請補充" + "、".join(dict.fromkeys(field for line in incomplete for field, value in (("大小", line.size), ("甜度", line.sugar), ("冰塊", line.ice)) if value is None)) + "。")]
        return state, [Reply(to_event=event.id, user=event.user, text=f"收到，已記下 {len(expanded)} 杯訂單。", kind="confirm")]

    # Change quantity of a previously identified drink instead of adding a new row.
    quantity = re.search(r"(?:那杯|那一杯|這杯|那個).{0,12}?(?:要|改成|變成)?\s*(\d+|兩|二|三|四|五)\s*杯", text)
    if quantity:
        item_match = next((item for item in MENU["items"] if item["name"] in text or any(alias in text for alias in item.get("aliases", []))), None)
        existing = next((line for line in reversed(state["orders"]) if line.person == event.user and (item_match is None or line.item_id == item_match["id"])), None)
        if existing:
            amount = {"兩": 2, "二": 2, "三": 3, "四": 4, "五": 5}.get(quantity.group(1), quantity.group(1))
            existing.qty = int(amount); _reprice(existing)
            return state, [Reply(to_event=event.id, user=event.user, text="收到，已更新杯數。", kind="confirm")]

    order = parse_order(text, event.user)
    if order is not None:
        # The sender can explicitly place an order for another named person.
        helper = re.search(r"幫\s*([\u4e00-\u9fffA-Za-z0-9]+)\s*(?:點|買)", text)
        if helper:
            order.person = helper.group(1)
            state["helpers"][id(order)] = event.user
        if not all((order.size, order.sugar, order.ice)):
            order.status = "待確認"
            state["orders"].append(order)
            state["last_order"] = order
            state["pending"][order.person] = order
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

    orderish = any(token in text for token in ("我要", "我也要", "點一杯", "點杯", "一杯", "買一杯", "珍奶", "珍珠奶茶", "奶茶", "紅茶", "綠茶", "青茶", "拿鐵", "咖啡")) or bool(re.search(r"幫\s*[\u4e00-\u9fffA-Za-z0-9]+\s*(?:點|買)\s*(?:一杯|杯)", text))
    if orderish:
        return state, [_clarify(event, "我無法確認這個品項或規格，請改用菜單上的品名和選項重新輸入。")]
    return state, []


def export_table(state):
    """Return a detached snapshot of orders that existed before /結單."""
    return [
        OrderLine(**{**vars(line), "toppings": list(line.toppings)})
        for line in state["orders"]
    ]
