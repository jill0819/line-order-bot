"""Standard-library web form for entering orders and settling the bill."""

import csv
from collections import defaultdict
from datetime import datetime
from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs

from bot import MENU, parse_order


ORDERS_FILE = Path(__file__).resolve().parent / "orders.csv"
CSV_COLUMNS = [
    "time", "person", "item_id", "item", "size", "sugar", "ice", "qty", "price"
]


def submit_order(user, message):
    order = parse_order(message, user)
    if order is None:
        return None

    item_name = next(
        (item["name"] for item in MENU["items"] if item["id"] == order.item_id),
        order.item_id,
    )
    new_file = not ORDERS_FILE.exists() or ORDERS_FILE.stat().st_size == 0
    with ORDERS_FILE.open("a", newline="", encoding="utf-8-sig") as csv_file:
        writer = csv.DictWriter(csv_file, fieldnames=CSV_COLUMNS)
        if new_file:
            writer.writeheader()
        writer.writerow({
            "time": datetime.now().astimezone().isoformat(timespec="seconds"),
            "person": order.person,
            "item_id": order.item_id,
            "item": item_name,
            "size": order.size or "",
            "sugar": order.sugar or "",
            "ice": order.ice or "",
            "qty": order.qty,
            "price": "" if order.price is None else order.price,
        })
    amount = order.price if order.price is not None else "待確認"
    return f"已加入：{order.person}，{item_name}，{order.qty} 杯，合計 {amount} 元。"


def make_settlement():
    """Read orders.csv and build a grouped order summary and per-person bill."""
    if not ORDERS_FILE.exists():
        return "目前沒有訂單。"

    drinks = {}
    people = defaultdict(int)
    total_cups = 0
    total_amount = 0
    try:
        with ORDERS_FILE.open("r", newline="", encoding="utf-8-sig") as csv_file:
            for row in csv.DictReader(csv_file):
                person = (row.get("person") or "未填姓名").strip()
                name = (row.get("item") or row.get("item_name") or row.get("item_id") or "未知品項").strip()
                size = (row.get("size") or "未選尺寸").strip()
                sugar = (row.get("sugar") or "未選甜度").strip()
                ice = (row.get("ice") or "未選冰量").strip()
                qty = int(row.get("qty") or 1)
                price_text = (row.get("price") or "").strip()
                if qty < 1 or not price_text:
                    return "有訂單缺少杯數或金額，請先補齊資料再結單。"
                price = int(float(price_text))

                key = (name, size, sugar, ice)
                if key not in drinks:
                    drinks[key] = 0
                drinks[key] += qty
                people[person] += price
                total_cups += qty
                total_amount += price
    except (OSError, ValueError, csv.Error):
        return "orders.csv 格式有誤，請檢查訂單資料。"

    if not drinks:
        return "目前沒有訂單。"

    lines = [f"【{MENU['store']}】"]
    for (name, size, sugar, ice), qty in drinks.items():
        lines.append(f"{name} {size} {sugar} {ice} × {qty}")
    lines.extend([
        f"共 {total_cups} 杯，NT${total_amount}",
        "",
        "分帳：" + " · ".join(f"{person} {amount}" for person, amount in people.items()),
    ])
    return "\n".join(lines)


def _page(message="", error=False, settlement=""):
    message_html = ""
    if message:
        css_class = "error" if error else "success"
        message_html = f'<p class="{css_class}">{escape(message)}</p>'
    settlement_html = ""
    if settlement:
        settlement_html = f'<pre>{escape(settlement)}</pre>'
    return f"""<!doctype html>
<html lang="zh-Hant">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>飲料點單</title>
  <style>
    body {{ font-family: sans-serif; max-width: 680px; margin: 36px auto; padding: 0 18px; color: #182230; }}
    label {{ display: block; margin: 14px 0 6px; }}
    input {{ box-sizing: border-box; width: 100%; padding: 10px; font-size: 16px; }}
    button {{ margin-top: 14px; padding: 10px 18px; font-size: 16px; cursor: pointer; }}
    .error {{ color: #b42318; }} .success {{ color: #067647; }}
    pre {{ white-space: pre-wrap; background: #f2f4f7; padding: 16px; border-radius: 8px; }}
    hr {{ margin: 30px 0; }}
  </style>
</head>
<body>
  <h1>飲料點單</h1>
  <form method="post">
    <input type="hidden" name="action" value="order">
    <label for="user">名字</label>
    <input id="user" name="user" required>
    <label for="message">點單訊息</label>
    <input id="message" name="message" placeholder="例如：四季春青茶 大杯 半糖少冰" required>
    <button type="submit">送出</button>
  </form>
  {message_html}
  <hr>
  <h2>結帳</h2>
  <form method="post"><input type="hidden" name="action" value="settle"><button type="submit">結單</button></form>
  {settlement_html}
</body>
</html>"""


class OrderHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        body = _page().encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0"))
        form = parse_qs(self.rfile.read(length).decode("utf-8"), keep_blank_values=True)
        action = form.get("action", [""])[0]
        if action == "settle":
            body_text = _page(settlement=make_settlement())
        elif action == "order":
            user = form.get("user", [""])[0].strip()
            message = form.get("message", [""])[0].strip()
            result = submit_order(user, message) if user and message else None
            body_text = _page(
                message=result or "這則看不懂，請重新輸入。",
                error=result is None,
            )
        else:
            body_text = _page("無效的操作。", error=True)

        body = body_text.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


if __name__ == "__main__":
    host = "127.0.0.1"
    port = 7860
    with ORDERS_FILE.open("w", newline="", encoding="utf-8-sig") as csv_file:
        csv.writer(csv_file).writerow(CSV_COLUMNS)
    print(f"點單頁面：http://{host}:{port}")
    ThreadingHTTPServer((host, port), OrderHandler).serve_forever()
