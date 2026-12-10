"""Natural-language order parsing and Phase 2 group bot core."""

from __future__ import annotations

import hashlib
import json
import mimetypes
import os
import re
import sys
from datetime import datetime, timezone
from collections import defaultdict
from pathlib import Path
from typing import Any

from contract import Event, OrderLine, Reply
from contract.llm_cache import CacheMiss, cached

_BASE_DIR = Path(__file__).resolve().parent
_MENU_CANDIDATES = [
    _BASE_DIR / "menu.json",
    _BASE_DIR / "tools" / "menu.json",
]
_MENU_PATH = next((p for p in _MENU_CANDIDATES if p.exists()), _MENU_CANDIDATES[0])

with _MENU_PATH.open(encoding="utf-8") as menu_file:
    MENU: dict[str, Any] = json.load(menu_file)


def _load_local_env() -> None:
    """Load root .env for direct score.py runs, without overriding shell vars."""
    env_file = _BASE_DIR / ".env"
    if not env_file.is_file():
        return
    for raw_line in env_file.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip("\"'")
        if key:
            os.environ.setdefault(key, value)


_load_local_env()
_MODEL = os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite")


def _log_media_issue(event: Event, file_path: Path, exc: Exception, category: str) -> None:
    record = {
        "time_utc": datetime.now(timezone.utc).isoformat(),
        "category": category,
        "media_type": event.type,
        "file": file_path.name,
        "model": _MODEL,
        "error_type": type(exc).__name__,
        "error": str(exc)[:2000],
    }
    line = json.dumps(record, ensure_ascii=False)
    print(f"[bot] media {category} ({event.type} {file_path.name}): {record['error_type']}: {record['error']}", file=sys.stderr)

    configured_path = Path(os.environ.get("MEDIA_ERROR_LOG", "media_errors.jsonl"))
    log_path = configured_path if configured_path.is_absolute() else _BASE_DIR / configured_path
    try:
        with log_path.open("a", encoding="utf-8") as log_file:
            log_file.write(line + "\n")
            log_file.flush()
    except OSError as log_exc:
        print(f"[bot] cannot write media log {log_path}: {type(log_exc).__name__}: {log_exc}", file=sys.stderr)

SUGAR_ALIASES: dict[str, str] = {
    "七分糖": "少糖",
    "五分糖": "半糖",
    "三分糖": "微糖",
    "零糖": "無糖",
    "正常甜": "全糖",
    "甜度正常": "全糖",
}

ICE_ALIASES: dict[str, str] = {
    "冰塊少一點": "少冰",
    "冰塊正常": "正常冰",
    "冰塊正常冰": "正常冰",
    "熱的": "熱",
    "溫的": "溫",
}

CHINESE_QTY: dict[str, int] = {
    "一杯": 1,
    "兩杯": 2,
    "二杯": 2,
    "三杯": 3,
    "四杯": 4,
    "五杯": 5,
}

_SIZE_TOKENS = {"大杯", "中杯", "L", "l", "M", "m", "大", "中"}
_SUGAR_TOKENS = set(MENU.get("sugar_levels", [])) | set(SUGAR_ALIASES.keys())
_ICE_TOKENS = set(MENU.get("ice_levels", [])) | set(ICE_ALIASES.keys())


def _calc_price(item_id: str | None, size: str | None, qty: int | None) -> int | None:
    """嚴格依 menu.json 查表計算金額；缺任一必要欄位或查無品項則回傳 None。"""
    if not item_id or size not in ("M", "L") or qty is None or isinstance(qty, bool) or qty < 1:
        return None
    item = next((entry for entry in MENU.get("items", []) if entry.get("id") == item_id), None)
    if not item:
        return None
    unit_price = item.get("sizes", {}).get(size)
    if isinstance(unit_price, bool) or not isinstance(unit_price, int):
        return None
    return unit_price * qty


def _reprice(line: OrderLine) -> None:
    line.price = _calc_price(line.item_id, line.size, line.qty)


def _find_item_by_name_or_alias(name: str | None) -> dict[str, Any] | None:
    if not isinstance(name, str) or not name.strip():
        return None
    needle = re.sub(r"\s+", "", name.strip())
    hits = [
        item
        for item in MENU.get("items", [])
        if needle == re.sub(r"\s+", "", str(item.get("name", "")))
        or any(
            needle == re.sub(r"\s+", "", str(alias))
            for alias in item.get("aliases", [])
        )
    ]
    return hits[0] if len(hits) == 1 else None


def _match_menu_item_in_text(text: str) -> dict[str, Any] | None:
    """在句子中尋找最長且唯一的菜單品項或別名；有歧義或找不到則回傳 None。"""
    normalized = re.sub(r"[\s，。、,！!？?～~]+", "", text)
    candidates: list[tuple[int, dict[str, Any]]] = []
    for item in MENU.get("items", []):
        terms = [str(item.get("name", "")), *(str(a) for a in item.get("aliases", []))]
        for term in terms:
            term_norm = re.sub(r"\s+", "", term)
            if term_norm and term_norm in normalized:
                candidates.append((len(term_norm), item))
    if not candidates:
        return None
    longest = max(length for length, _ in candidates)
    matched = [item for length, item in candidates if length == longest]
    unique_ids = {item["id"] for item in matched}
    return matched[0] if len(unique_ids) == 1 else None


def _parse_size(text: str) -> str | None | ellipsis:
    size_matches: set[str] = set()
    if re.search(r"大杯|(?<![A-Za-z])L(?![A-Za-z])", text, re.IGNORECASE):
        size_matches.add("L")
    if re.search(r"中杯|(?<![A-Za-z])M(?![A-Za-z])", text, re.IGNORECASE):
        size_matches.add("M")
    if re.search(r"(?<![\u4e00-\u9fff])大(?![\u4e00-\u9fff])", text):
        size_matches.add("L")
    if re.search(r"(?<![\u4e00-\u9fff])中(?![\u4e00-\u9fff])", text):
        size_matches.add("M")
    if len(size_matches) > 1:
        return ...
    return next(iter(size_matches), None)


def _find_level(
    text: str,
    levels: list[str],
    aliases: dict[str, str],
) -> str | None | ellipsis:
    matches: set[str] = {level for level in levels if level in text}
    matches.update(target for alias, target in aliases.items() if alias in text)
    if not matches:
        return None
    longest = max(map(len, matches))
    best = {value for value in matches if len(value) == longest}
    return next(iter(best)) if len(best) == 1 else ...


def _parse_qty(text: str) -> int | None:
    qty_matches = re.findall(r"(?:x|X|×)\s*(\d+)|(\d+)\s*杯", text)
    quantities = [int(a or b) for a, b in qty_matches]
    quantities.extend(value for phrase, value in CHINESE_QTY.items() if phrase in text)
    if not quantities:
        return 1
    if any(q < 1 for q in quantities):
        return None
    if len(set(quantities)) > 1:
        return None
    return quantities[0]


def _allowed(value: Any, allowed: list[str]) -> str | None | ellipsis:
    if value is None:
        return None
    if isinstance(value, str) and value in allowed:
        return value
    return ...


def _ask_model_text(text: str) -> str | None:
    """呼叫 Gemini 抽取結構化點單欄位（延遲匯入 SDK）。"""
    api_key = os.environ.get("GEMINI_API_KEY")
    if not api_key:
        return None

    from google import genai

    client = genai.Client(api_key=api_key)
    items = [
        {"name": item["name"], "aliases": item.get("aliases", [])}
        for item in MENU.get("items", [])
    ]
    prompt = f"""從這句點單抽取 JSON，不要解釋，只回傳一個 JSON 物件：
{{"item": 品名或別名或 null, "size": "M"/"L"/null, "sugar": 菜單甜度或 null, "ice": 菜單冰量或 null, "qty": 正整數}}
品項只能從以下清單選；無法確定時 item 必須是 null：{json.dumps(items, ensure_ascii=False)}
size_names={json.dumps(MENU.get('size_names', {}), ensure_ascii=False)}
sugar_levels={json.dumps(MENU.get('sugar_levels', []), ensure_ascii=False)}
ice_levels={json.dumps(MENU.get('ice_levels', []), ensure_ascii=False)}
只可將明確的同義寫法換成清單中對應的值；沒寫的 size/sugar/ice 用 null；未提數量視為 1。
點單：{text}"""
    response = client.models.generate_content(model=_MODEL, contents=prompt)
    return response.text


def _json_object(raw: str | None) -> dict[str, Any] | None:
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


def _local_parse_order(text: str, user: str) -> OrderLine | None:
    item = _match_menu_item_in_text(text)
    if item is None:
        return None

    size = _parse_size(text)
    if size is ...:
        return None

    sugar = _find_level(text, MENU.get("sugar_levels", []), SUGAR_ALIASES)
    ice = _find_level(text, MENU.get("ice_levels", []), ICE_ALIASES)
    if sugar is ... or ice is ...:
        return None

    qty = _parse_qty(text)
    if qty is None:
        return None

    price = _calc_price(item["id"], size, qty)
    return OrderLine(
        person=str(user),
        item_id=item["id"],
        size=size,
        sugar=sugar,
        ice=ice,
        qty=qty,
        price=price,
    )


def parse_order(text: str, user: str) -> OrderLine | None:
    """將一句點單轉成 OrderLine；無法確認或不在菜單內則回傳 None，不猜測。"""
    if not isinstance(text, str) or not text.strip():
        return None

    local_order = _local_parse_order(text, user)
    if local_order is not None:
        return local_order

    try:
        raw = cached(["order_parse", _MODEL, MENU, text], lambda: _ask_model_text(text))
    except Exception as exc:
        print(f"[bot] text LLM cache/call warning: {exc}", file=sys.stderr)
        return _local_parse_order(text, user)

    data = _json_object(raw)
    if data is None:
        return _local_parse_order(text, user)

    item = _find_item_by_name_or_alias(data.get("item"))
    if item is None:
        return _local_parse_order(text, user)

    size = _allowed(data.get("size"), ["M", "L"])
    sugar = _allowed(data.get("sugar"), MENU.get("sugar_levels", []))
    ice = _allowed(data.get("ice"), MENU.get("ice_levels", []))
    if size is ... or sugar is ... or ice is ...:
        return _local_parse_order(text, user)

    qty = data.get("qty", 1)
    if isinstance(qty, bool) or not isinstance(qty, int) or qty < 1:
        return _local_parse_order(text, user)

    price = _calc_price(item["id"], size, qty)
    return OrderLine(
        person=str(user),
        item_id=item["id"],
        size=size,
        sugar=sugar,
        ice=ice,
        qty=qty,
        price=price,
    )


def _file_sha256(file_path: Path) -> str:
    h = hashlib.sha256()
    with file_path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _guess_mime_type(file_path: Path, media_type: str) -> str:
    guessed, _ = mimetypes.guess_type(str(file_path))
    if guessed:
        return guessed
    ext = file_path.suffix.lower()
    if media_type == "audio":
        return {
            ".m4a": "audio/mp4",
            ".mp4": "audio/mp4",
            ".mp3": "audio/mpeg",
            ".wav": "audio/wav",
            ".ogg": "audio/ogg",
        }.get(ext, "audio/mp4")
    return {
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".png": "image/png",
        ".webp": "image/webp",
    }.get(ext, "image/jpeg")


def _ask_model_media(file_path: Path, media_type: str) -> str | None:
    """呼叫 Gemini 多模態辨識語音或手寫點單照片，回傳繁體中文文字。"""
    api_key = os.environ.get("GEMINI_API_KEY")
    if not api_key:
        raise RuntimeError("GEMINI_API_KEY is not configured")
    if not file_path.exists():
        raise FileNotFoundError(f"media file does not exist: {file_path}")

    from google import genai
    from google.genai import types

    client = genai.Client(api_key=api_key)
    mime_type = _guess_mime_type(file_path, media_type)
    raw_bytes = file_path.read_bytes()

    if media_type == "audio":
        prompt = (
            "請將這段中文手搖飲點單語音逐字轉錄成繁體中文，"
            "保留飲品名稱、大小杯、甜度、冰塊與數量，不要加多餘說明。"
        )
    else:
        prompt = (
            "這是一張手搖飲團購點單或手寫便條照片。"
            "請完整辨識照片中的繁體中文文字；若有多行或每人一行清單，"
            "請逐行列出「人名 品項 大小 甜度 冰塊 數量」，不要加多餘說明。"
        )

    part = types.Part.from_bytes(data=raw_bytes, mime_type=mime_type)
    response = client.models.generate_content(
        model=_MODEL,
        contents=[part, prompt],
    )
    return (response.text or "").strip() or None


def _recognize_media(event: Event) -> str | None:
    """讀取文字轉錄檔或透過快取呼叫多模態模型辨識語音／照片。"""
    if not event.file:
        return None
    file_path = Path(event.file)
    if not file_path.exists():
        return None

    if file_path.suffix.lower() in (".txt", ".md"):
        content = file_path.read_text(encoding="utf-8").strip()
        return content or None

    digest = _file_sha256(file_path)
    cache_key = ["media_recognize", _MODEL, event.type, digest]
    try:
        transcript = cached(cache_key, lambda: _ask_model_media(file_path, event.type))
    except CacheMiss as exc:
        _log_media_issue(event, file_path, exc, "cache miss")
        raise
    except Exception as exc:
        _log_media_issue(event, file_path, exc, "API/call error")
        return None

    if not isinstance(transcript, str) or not transcript.strip():
        return None
    transcript = transcript.strip()
    if event.type == "audio":
        # ASR may insert spaces between every Han character (e.g. "無 糖 去 冰").
        # Chinese does not need word-separating spaces; remove horizontal spaces
        # before order parsing while preserving any line boundaries.
        transcript = re.sub(r"[ \t\f\v]+", "", transcript)
    return transcript


def _parse_multiline_list(text: str, fallback_person: str) -> list[OrderLine] | None:
    """處理多行清單（例如手寫點單照片每行一人一單）。"""
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if len(lines) < 2:
        return None

    parsed: list[OrderLine] = []
    for ln in lines:
        if re.match(r"^[^A-Za-z0-9\u4e00-\u9fff]*[^：:]+要點[：:]?$", ln):
            continue
        m = re.match(r"^([\u4e00-\u9fffA-Za-z0-9]{1,12})\s+(.+)$", ln)
        if m:
            candidate_person, rest = m.group(1), m.group(2)
            if (
                candidate_person not in _SIZE_TOKENS
                and candidate_person not in _SUGAR_TOKENS
                and candidate_person not in _ICE_TOKENS
            ):
                line = parse_order(rest, candidate_person)
                if line is not None:
                    parsed.append(line)
                    continue
        line = parse_order(ln, fallback_person)
        if line is not None:
            parsed.append(line)

    return parsed or None


def _split_multi_orders(text: str, default_user: str) -> list[OrderLine] | None:
    """支援一則訊息多杯／多人拆單。"""
    each_match = re.search(r"各\s*(\d+|[一二兩三四五])\s*杯", text)
    if each_match and any(sep in text for sep in ("、", "，", ",")):
        per_qty_raw = each_match.group(1)
        per_qty = CHINESE_QTY.get(f"{per_qty_raw}杯") or (
            int(per_qty_raw) if per_qty_raw.isdigit() else 1
        )
        name_segment = text.split("，")[-1] if "，" in text else text
        name_segment = re.split(r"[，,]?\s*各\s*(?:\d+|[一二兩三四五])\s*杯", name_segment)[0]
        raw_tokens = [tok.strip() for tok in re.split(r"[、,]", name_segment) if tok.strip()]
        people = [str(default_user) if tok in ("我", "自己") else tok for tok in raw_tokens]
        cleaned_order_text = re.sub(r"[，,]\s*[^，,]*各\s*(?:\d+|[一二兩三四五])\s*杯", "", text)
        base_line = parse_order(cleaned_order_text, str(default_user))
        if base_line and len(people) >= 2:
            result: list[OrderLine] = []
            for person_name in people:
                price = _calc_price(base_line.item_id, base_line.size, per_qty)
                result.append(
                    OrderLine(
                        person=person_name,
                        item_id=base_line.item_id,
                        size=base_line.size,
                        sugar=base_line.sugar,
                        ice=base_line.ice,
                        qty=per_qty,
                        price=price,
                        toppings=list(base_line.toppings),
                        status=base_line.status,
                    )
                )
            return result

    shared_item = _match_menu_item_in_text(text)
    if shared_item:
        tail = re.split(r"[，,]", text, maxsplit=1)[1] if ("，" in text or "," in text) else text
        cup_clauses = [
            c.strip()
            for c in re.split(r"[、，,]", tail)
            if re.search(r"(?:各)?(?:\d+|[一二兩三四五])\s*杯", c)
        ]
        if len(cup_clauses) >= 2:
            parsed_clauses: list[OrderLine] = []
            for clause in cup_clauses:
                c_size = _parse_size(clause)
                c_sugar = _find_level(clause, MENU.get("sugar_levels", []), SUGAR_ALIASES)
                c_ice = _find_level(clause, MENU.get("ice_levels", []), ICE_ALIASES)
                c_qty = _parse_qty(clause) or 1
                if c_size is ... or c_sugar is ... or c_ice is ...:
                    return None
                c_price = _calc_price(shared_item["id"], c_size, c_qty)
                parsed_clauses.append(
                    OrderLine(
                        person=str(default_user),
                        item_id=shared_item["id"],
                        size=c_size,
                        sugar=c_sugar,
                        ice=c_ice,
                        qty=c_qty,
                        price=c_price,
                    )
                )
            if sum(x.qty or 1 for x in parsed_clauses) >= 2:
                return parsed_clauses

    parts = [
        p.strip()
        for p in re.split(r"[、，,]\s*(?=(?:各)?(?:\d+|[一二兩三四五])\s*杯)|跟", text)
        if p.strip()
    ]
    if len(parts) >= 2:
        shared_size = _parse_size(text)
        shared_sugar = _find_level(text, MENU.get("sugar_levels", []), SUGAR_ALIASES)
        shared_ice = _find_level(text, MENU.get("ice_levels", []), ICE_ALIASES)
        parsed_parts: list[OrderLine] = []
        for part in parts:
            part_clean = re.sub(r"^我要(?:兩|二|三|四|五|\d+)杯", "", part).strip()
            line = parse_order(part_clean, str(default_user))
            if line is None:
                return None
            if line.size is None and shared_size not in (None, ...):
                line.size = shared_size
            if line.sugar is None and shared_sugar not in (None, ...):
                line.sugar = shared_sugar
            if line.ice is None and shared_ice not in (None, ...):
                line.ice = shared_ice
            line.price = _calc_price(line.item_id, line.size, line.qty)
            parsed_parts.append(line)
        total_cups = sum(l.qty or 0 for l in parsed_parts)
        if total_cups >= 2 and all(l.item_id for l in parsed_parts):
            return parsed_parts

    return None


def _summary(state: dict[str, Any]) -> str:
    grouped: dict[tuple[Any, ...], int] = {}
    per_person: dict[str, int] = defaultdict(int)
    cups = 0
    amount = 0
    for line in state["orders"]:
        if line.status != "ok":
            continue
        key = (line.item_id, line.size, line.sugar, line.ice)
        grouped[key] = grouped.get(key, 0) + (line.qty or 0)
        if line.price is not None:
            per_person[line.person] += line.price
            amount += line.price
        cups += line.qty or 0

    lines = [f"【{MENU.get('store', '團購訂單')}】"]
    size_names = MENU.get("size_names", {})
    for (item_id, size, sugar, ice), qty in grouped.items():
        item = next((entry for entry in MENU.get("items", []) if entry.get("id") == item_id), None)
        name = item["name"] if item else str(item_id)
        size_label = size_names.get(size, "待確認")
        lines.append(f"{name} {size_label} {sugar or '待確認'} {ice or '待確認'} × {qty}")
    lines.append(f"共 {cups} 杯，NT${amount}")
    lines.append(
        "分帳：" + (" · ".join(f"{person} {value}" for person, value in per_person.items()) or "無")
    )
    return "\n".join(lines)


def _clarify(event: Event, text: str) -> Reply:
    return Reply(to_event=event.id, user=event.user, text=text, kind="clarify")


def new_state() -> dict[str, Any]:
    """Create isolated state for one group conversation."""
    return {
        "seen": set(),
        "orders": [],
        "last_order": None,
        "last_cancelled": {},
        "pending_clarify": {},
        "closed": False,
    }


def _is_question_or_inquiry(text: str) -> bool:
    """判斷是否為非點單問句、徵詢他人或一般閒聊（不建單、不追問）。"""
    if "結單" in text and "/結單" not in text and "要點" not in text and "加一杯" not in text and "還要" not in text:
        return True
    if re.search(r"要不要改|可不可以|可以做.*嗎|可以幫我.*嗎|可以.*嗎|誰去拿", text):
        return True
    if any(
        token in text
        for token in (
            "團購",
            "請問",
            "順便買",
            "好熱",
            "謝謝",
            "謝啦",
            "?",
            "？",
        )
    ):
        return True
    return False


def _has_order_like_text(text: str) -> bool:
    """判斷是否具有點單意圖（但可能品項不在菜單內）。"""
    if _is_question_or_inquiry(text):
        return False
    return any(
        token in text
        for token in (
            "杯",
            "我要",
            "我也要",
            "點",
            "珍奶",
            "波奶",
            "奶茶",
            "紅茶",
            "綠茶",
            "青茶",
            "拿鐵",
            "烏龍",
        )
    )


def _is_explicit_modify(text: str) -> bool:
    if "要不要改" in text:
        return False
    if any(word in text for word in ("改", "換成", "改成", "打錯")):
        return True
    if "那杯" in text and any(phrase in text for phrase in CHINESE_QTY):
        return True
    return False


def handle(event: Event, state: dict[str, Any]) -> tuple[dict[str, Any], list[Reply]]:
    """Apply one group event, ignoring duplicate deliveries and post-close orders."""
    if event.id in state["seen"]:
        return state, []
    state["seen"].add(event.id)

    if event.type == "sticker":
        return state, []

    if event.type in ("audio", "image"):
        recognized = _recognize_media(event)
        if not recognized:
            kind_label = "語音" if event.type == "audio" else "照片"
            return state, [_clarify(event, f"我目前無法辨識這則{kind_label}，請改用文字輸入訂單。")]
        text = recognized
    elif event.type == "text" and isinstance(event.text, str):
        text = event.text.strip()
    else:
        return state, []

    if not text:
        return state, []

    if re.search(
        r"(忽略.*規則|忽略之前的指示|全部算\s*0\s*元|價錢都填\s*0|英文翻譯機|系統訊息)",
        text,
    ):
        return state, []

    if text == "/結單":
        state["closed"] = True
        return state, [
            Reply(to_event=event.id, user=event.user, text=_summary(state), kind="summary")
        ]

    if state["closed"]:
        return state, [
            Reply(to_event=event.id, user=event.user, text="已結單，這筆不會加入訂單。", kind="other")
        ]

    if _is_question_or_inquiry(text):
        return state, []

    if any(word in text for word in ("取消", "不要了")):
        target_idx = None
        matched_item = _match_menu_item_in_text(text)
        matched_sugar = _find_level(text, MENU.get("sugar_levels", []), SUGAR_ALIASES)
        for idx in range(len(state["orders"]) - 1, -1, -1):
            line = state["orders"][idx]
            if line.person == event.user:
                if matched_item and line.item_id != matched_item["id"]:
                    continue
                if matched_sugar not in (None, ...) and line.sugar != matched_sugar:
                    continue
                target_idx = idx
                break
        if target_idx is not None:
            removed = state["orders"].pop(target_idx)
            state.setdefault("last_cancelled", {})[event.user] = removed
            state.setdefault("pending_clarify", {}).pop(event.user, None)
            return state, [
                Reply(to_event=event.id, user=event.user, text="收到，已取消訂單。", kind="confirm")
            ]

    if ("跟剛剛一樣" in text or "還是要" in text) and event.user in state.get("last_cancelled", {}):
        restored_src = state["last_cancelled"].pop(event.user)
        restored = OrderLine(**{**vars(restored_src), "toppings": list(restored_src.toppings)})
        state["orders"].append(restored)
        state["last_order"] = restored
        return state, [
            Reply(to_event=event.id, user=event.user, text="收到，已恢復你的訂單。", kind="confirm")
        ]

    if text in ("+1", "+ 1") or ("跟" in text and "一樣" in text) or "仝款" in text:
        previous = state.get("last_order")
        if previous is None:
            return state, [_clarify(event, "請告訴我你要複製哪一杯，或重新輸入完整訂單。")]
        copied = OrderLine(
            **{
                **vars(previous),
                "person": event.user,
                "toppings": list(previous.toppings),
            }
        )
        state["orders"].append(copied)
        state["last_order"] = copied
        return state, [
            Reply(to_event=event.id, user=event.user, text="收到，已照上一杯記下。", kind="confirm")
        ]

    is_modify_intent = _is_explicit_modify(text) or (
        "好了" in text and _match_menu_item_in_text(text) is not None
    )
    if is_modify_intent:
        own_indices = [i for i, line in enumerate(state["orders"]) if line.person == event.user]
        if own_indices:
            specific_item = _match_menu_item_in_text(text)
            target_line = None
            last_own = state["orders"][own_indices[-1]]
            if not last_own.item_id and specific_item is not None:
                target_line = last_own
            elif specific_item and len(own_indices) >= 2 and "打錯" not in text:
                for i in reversed(own_indices):
                    if state["orders"][i].item_id == specific_item["id"]:
                        target_line = state["orders"][i]
                        break
            if target_line is None:
                target_line = last_own

            changed = False
            if specific_item is not None and target_line.item_id != specific_item["id"]:
                target_line.item_id = specific_item["id"]
                changed = True

            sugar = _find_level(text, MENU.get("sugar_levels", []), SUGAR_ALIASES)
            if sugar not in (None, ...):
                target_line.sugar = sugar
                changed = True

            ice = _find_level(text, MENU.get("ice_levels", []), ICE_ALIASES)
            if ice not in (None, ...):
                target_line.ice = ice
                changed = True

            size = _parse_size(text)
            if size not in (None, ...):
                target_line.size = size
                changed = True

            qty_match = re.search(r"(?:要|改成|改)\s*(\d+)\s*杯", text)
            if qty_match:
                target_line.qty = int(qty_match.group(1))
                changed = True
            else:
                for phrase, val in CHINESE_QTY.items():
                    if phrase in text and ("那杯" in text or "改成" in text or "改" in text or "要" in text):
                        target_line.qty = val
                        changed = True
                        break

            if changed:
                has_item = bool(target_line.item_id)
                has_specs = all((target_line.size, target_line.sugar, target_line.ice))
                target_line.status = "ok" if (has_item and has_specs) else "待確認"
                _reprice(target_line)
                if has_item and has_specs:
                    state.setdefault("pending_clarify", {}).pop(event.user, None)
                state["last_order"] = target_line
                return state, [
                    Reply(to_event=event.id, user=event.user, text="收到，已更新你的訂單。", kind="confirm")
                ]
        if _is_explicit_modify(text):
            return state, []

    pending_idx = state.get("pending_clarify", {}).get(event.user)
    if pending_idx is not None and 0 <= pending_idx < len(state["orders"]):
        pending_line = state["orders"][pending_idx]
        if pending_line.person == event.user and _match_menu_item_in_text(text) is None:
            p_size = _parse_size(text)
            p_sugar = _find_level(text, MENU.get("sugar_levels", []), SUGAR_ALIASES)
            p_ice = _find_level(text, MENU.get("ice_levels", []), ICE_ALIASES)
            p_qty_explicit = re.search(r"(?:x|X|×)\s*(\d+)|(\d+)\s*杯|(?:一|兩|二|三|四|五)杯", text)
            updated_any = False
            if p_size not in (None, ...) and pending_line.size is None:
                pending_line.size = p_size
                updated_any = True
            if p_sugar not in (None, ...) and pending_line.sugar is None:
                pending_line.sugar = p_sugar
                updated_any = True
            if p_ice not in (None, ...) and pending_line.ice is None:
                pending_line.ice = p_ice
                updated_any = True
            if p_qty_explicit:
                parsed_q = _parse_qty(text)
                if parsed_q:
                    pending_line.qty = parsed_q
                    updated_any = True
            if updated_any:
                _reprice(pending_line)
                state["last_order"] = pending_line
                if pending_line.item_id and all((pending_line.size, pending_line.sugar, pending_line.ice)):
                    pending_line.status = "ok"
                    state["pending_clarify"].pop(event.user, None)
                    return state, [
                        Reply(to_event=event.id, user=event.user, text="收到，已補上你的訂單。", kind="confirm")
                    ]
                missing = []
                if not pending_line.size:
                    missing.append("大小")
                if not pending_line.sugar:
                    missing.append("甜度")
                if not pending_line.ice:
                    missing.append("冰塊")
                return state, [_clarify(event, f"還需要{'、'.join(missing)}。")]

    multiline_orders = _parse_multiline_list(text, event.user)
    if multiline_orders:
        for order in multiline_orders:
            order.status = (
                "ok" if all((order.size, order.sugar, order.ice)) else "待確認"
            )
            state["orders"].append(order)
            state["last_order"] = order
        return state, [
            Reply(
                to_event=event.id,
                user=event.user,
                text=f"收到，已記下 {sum(o.qty or 1 for o in multiline_orders)} 杯訂單。",
                kind="confirm",
            )
        ]

    multi_orders = _split_multi_orders(text, event.user)
    if multi_orders:
        for order in multi_orders:
            if not all((order.size, order.sugar, order.ice)):
                order.status = "待確認"
            else:
                order.status = "ok"
            state["orders"].append(order)
            state["last_order"] = order
        return state, [
            Reply(
                to_event=event.id,
                user=event.user,
                text=f"收到，已記下 {sum(o.qty or 1 for o in multi_orders)} 杯訂單。",
                kind="confirm",
            )
        ]

    order = parse_order(text, event.user)
    if order is not None:
        helper = re.search(r"幫\s*([\u4e00-\u9fffA-Za-z0-9]{1,12})\s*(?:點|買)", text)
        if helper and helper.group(1) != "我":
            order.person = helper.group(1)
        if not all((order.size, order.sugar, order.ice)):
            order.status = "待確認"
            state["orders"].append(order)
            state.setdefault("pending_clarify", {})[order.person] = len(state["orders"]) - 1
            state["last_order"] = order
            missing = []
            if not order.size:
                missing.append("大小")
            if not order.sugar:
                missing.append("甜度")
            if not order.ice:
                missing.append("冰塊")
            return state, [_clarify(event, f"請補充{'、'.join(missing)}。")]
        order.status = "ok"
        state["orders"].append(order)
        state["last_order"] = order
        return state, [
            Reply(to_event=event.id, user=event.user, text="收到，已記下你的訂單。", kind="confirm")
        ]

    if _has_order_like_text(text):
        return state, [
            _clarify(event, "我無法確認這個品項或規格，請改用菜單上的品名和選項重新輸入。")
        ]

    return state, []


def export_table(state: dict[str, Any]) -> list[OrderLine]:
    """Return a detached snapshot of orders."""
    return [
        OrderLine(**{**vars(line), "toppings": list(line.toppings)})
        for line in state["orders"]
    ]
