"""LINE webhook adapter for the Phase 2 bot contract."""

import argparse
import base64
import dataclasses
import datetime as dt
import hashlib
import hmac
import http.server
import json
import os
import pathlib
import tempfile
import threading
import urllib.error
import urllib.parse
import urllib.request

from bot import export_table, handle, new_state
from contract import Event

ROOT = pathlib.Path(__file__).resolve().parent
TAIPEI = dt.timezone(dt.timedelta(hours=8))
MEDIA_DIR = pathlib.Path(tempfile.mkdtemp(prefix="dddrink_media_"))
STATES = {}
STATE_LOCK = threading.RLock()


def _load_dotenv():
    """Load simple KEY=VALUE settings without overriding existing environment."""
    env_file = ROOT / ".env"
    if not env_file.exists():
        return
    try:
        from dotenv import load_dotenv
        load_dotenv(env_file)
        return
    except ImportError:
        pass
    for line in env_file.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key, value = key.strip(), value.strip().strip("\"'")
        if key and key not in os.environ:
            os.environ[key] = value


def _request(url, method="GET", body=None, headers=None, timeout=8):
    data = None if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
    req_headers = {"Authorization": f"Bearer {TOKEN}", **(headers or {})}
    if data is not None:
        req_headers.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as response:
        return response.read(), response.headers.get("Content-Type", "")


def _member_name(source):
    uid = source.get("userId", "")
    if not uid:
        return "Unknown"
    if uid in NAME_CACHE:
        return NAME_CACHE[uid]
    group = source.get("groupId") or source.get("roomId")
    if group:
        path = f"/v2/bot/group/{urllib.parse.quote(group, safe='')}/member/{urllib.parse.quote(uid, safe='')}"
    else:
        path = f"/v2/bot/profile/{urllib.parse.quote(uid, safe='')}"
    try:
        raw, _ = _request(API_BASE + path)
        name = json.loads(raw.decode("utf-8")).get("displayName") or uid
    except Exception:
        name = uid
    NAME_CACHE[uid] = name
    return name


def _download(message_id, kind):
    url = f"{DATA_BASE}/v2/bot/message/{urllib.parse.quote(message_id, safe='')}/content"
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {TOKEN}"})
    with urllib.request.urlopen(req, timeout=8) as response:
        payload = response.read()
        content_type = response.headers.get("Content-Type", "")
    ext = ".m4a" if kind == "audio" else ".jpg"
    if "png" in content_type:
        ext = ".png"
    path = MEDIA_DIR / f"{message_id}{ext}"
    path.write_bytes(payload)
    return str(path)


def _to_event(line_event):
    msg = line_event["message"]
    kind = msg["type"]
    ts = dt.datetime.fromtimestamp(line_event["timestamp"] / 1000, tz=dt.timezone.utc).astimezone(TAIPEI)
    message_id = str(msg.get("id", ""))
    path = _download(message_id, kind) if kind in ("audio", "image") else None
    return Event(
        id=str(line_event.get("webhookEventId") or message_id),
        ts=ts.strftime("%H:%M:%S"),
        user=_member_name(line_event.get("source", {})),
        type=kind,
        text=msg.get("text"),
        file=path,
    )


def _get(obj, key, default=None):
    return obj.get(key, default) if isinstance(obj, dict) else getattr(obj, key, default)


def _reply(reply_token, replies):
    if not replies or not reply_token:
        return
    messages = [{"type": "text", "text": str(_get(r, "text", ""))[:5000]} for r in replies[:5]]
    kinds = [str(_get(r, "kind", "other")) for r in replies[:5]]
    _request(
        API_BASE + "/v2/bot/message/reply",
        method="POST",
        body={"replyToken": reply_token, "messages": messages},
        headers={"X-Order-Bot-Kind": ",".join(kinds)},
    )


def _row(order):
    if dataclasses.is_dataclass(order):
        return dataclasses.asdict(order)
    return dict(order)


def _json(handler, status, obj):
    body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
    try:
        handler.send_response(status)
        handler.send_header("Content-Type", "application/json; charset=utf-8")
        handler.send_header("Content-Length", str(len(body)))
        handler.end_headers()
        handler.wfile.write(body)
    except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError) as exc:
        # LINE/proxy may close a slow webhook connection before our error response.
        # This is secondary to the original "webhook error" logged by do_POST.
        print(f"webhook client disconnected before HTTP {status} response: {type(exc).__name__}", flush=True)


class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *_args):
        return

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path == "/health":
            return _json(self, 200, {"ok": True, "contract": "1.0"})
        if parsed.path == "/table":
            group = urllib.parse.parse_qs(parsed.query).get("group", [""])[0]
            with STATE_LOCK:
                state = STATES.get(group)
                rows = [_row(row) for row in export_table(state)] if state is not None else []
            return _json(self, 200, rows)
        return _json(self, 404, {"message": "not found"})

    def do_POST(self):
        if urllib.parse.urlparse(self.path).path != CALLBACK_PATH:
            return _json(self, 404, {"message": "not found"})
        try:
            raw = self.rfile.read(int(self.headers.get("Content-Length", "0")))
            expected = base64.b64encode(hmac.new(CHANNEL_SECRET.encode("utf-8"), raw, hashlib.sha256).digest()).decode("ascii")
            supplied = self.headers.get("X-Line-Signature", "")
            if not hmac.compare_digest(expected, supplied):
                return _json(self, 400, {"message": "bad signature"})
            payload = json.loads(raw.decode("utf-8"))
            for line_event in payload.get("events", []):
                if line_event.get("type") != "message":
                    continue
                message = line_event.get("message", {})
                if message.get("type") not in ("text", "audio", "image", "sticker"):
                    continue
                source = line_event.get("source", {})
                group = source.get("groupId") or source.get("roomId") or source.get("userId")
                if not group:
                    continue
                with STATE_LOCK:
                    event = _to_event(line_event)
                    state = STATES.get(group)
                    if state is None:
                        state = new_state()
                    STATES[group], replies = handle(event, state)
                    for reply in replies or []:
                        if not str(_get(reply, "text", "")).strip():
                            raise ValueError("bot returned an empty reply")
                    _reply(line_event.get("replyToken"), list(replies or []))
            return _json(self, 200, {})
        except urllib.error.HTTPError as ex:
            print(f"LINE API error {ex.code}: {ex.read().decode('utf-8', 'replace')[:500]}")
            return _json(self, 502, {"message": "LINE API request failed"})
        except Exception as ex:
            print(f"webhook error: {type(ex).__name__}: {ex}")
            return _json(self, 500, {"message": "webhook processing failed"})


def main():
    global API_BASE, DATA_BASE, CALLBACK_PATH, CHANNEL_SECRET, TOKEN, NAME_CACHE
    parser = argparse.ArgumentParser(description="LINE webhook for DDdrink Phase 2 bot")
    parser.add_argument("--test", action="store_true", help="send LINE API calls to score.py mock server")
    parser.add_argument("--port", type=int, help="override PORT")
    parser.add_argument("--mock", default="http://127.0.0.1:8766")
    args = parser.parse_args()
    _load_dotenv()
    CHANNEL_SECRET = os.getenv("LINE_CHANNEL_SECRET", "")
    TOKEN = os.getenv("LINE_CHANNEL_ACCESS_TOKEN", "")
    if args.test:
        CHANNEL_SECRET = CHANNEL_SECRET or "smoke-test-secret"
        TOKEN = TOKEN or "test-token"
        API_BASE = DATA_BASE = args.mock.rstrip("/")
    else:
        if not CHANNEL_SECRET or not TOKEN:
            raise SystemExit("請在 .env 設定 LINE_CHANNEL_SECRET 和 LINE_CHANNEL_ACCESS_TOKEN；測試模擬請加 --test")
        API_BASE = os.getenv("LINE_API_BASE", "https://api.line.me").rstrip("/")
        DATA_BASE = os.getenv("LINE_API_DATA_BASE", "https://api-data.line.me").rstrip("/")
    port = args.port or int(os.getenv("PORT", "8000"))
    CALLBACK_PATH = urllib.parse.urlparse(os.getenv("WEBHOOK_URL", "http://localhost:8000/callback")).path or "/callback"
    NAME_CACHE = {}
    server = http.server.ThreadingHTTPServer(("0.0.0.0", port), Handler)
    print(f"LINE webhook listening at http://localhost:{port}{CALLBACK_PATH} ({'test' if args.test else 'live'} mode)")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("stopping webhook")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
