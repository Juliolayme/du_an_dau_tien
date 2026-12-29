"""Web Push cho PWA: khoá VAPID, danh sách thiết bị đăng ký (SQLite), chống spam và luồng gửi nền.

pywebpush chỉ được nạp khi gửi để dashboard nhẹ RAM.
"""
import base64
import json
import os
import queue
import sqlite3
import threading
import time
from pathlib import Path
from urllib.parse import urlparse

DISK_WARN_GB = 5
ALERT_INTERVAL = 6 * 3600
QUEUE_LIMIT = 50
JOB_LIMIT = 2 * 3600
CHECK_EVERY = 60
# Chỉ gửi tới máy chủ push thật của trình duyệt, không cho đăng ký URL tuỳ ý
PUSH_HOSTS = ("push.apple.com", "fcm.googleapis.com", "push.services.mozilla.com", "notify.windows.com")


def _b64(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).decode().rstrip("=")


def load_vapid(path: Path) -> dict:
    """Đọc khoá VAPID, tự tạo ở lần đầu. File hỏng thì báo lỗi chứ không tạo đè (đổi khoá là mất mọi đăng ký)."""
    path = Path(path)
    if not path.exists():
        from cryptography.hazmat.primitives.asymmetric import ec
        from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

        key = ec.generate_private_key(ec.SECP256R1())
        data = {
            "private_key": _b64(key.private_numbers().private_value.to_bytes(32, "big")),
            "public_key": _b64(key.public_key().public_bytes(Encoding.X962, PublicFormat.UncompressedPoint)),
        }
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        tmp = path.with_suffix(".tmp")
        tmp.unlink(missing_ok=True)
        with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as f:
            json.dump(data, f)
        os.replace(tmp, path)
    if path.stat().st_mode & 0o077:
        path.chmod(0o600)
    data = json.loads(path.read_text())
    return {"private_key": data["private_key"], "public_key": data["public_key"]}


class PushStore:
    def __init__(self, path: Path):
        self.lock = threading.Lock()
        self.db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS subscriptions(
                endpoint TEXT PRIMARY KEY, p256dh TEXT NOT NULL, auth TEXT NOT NULL, created_at REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS alerts(key TEXT PRIMARY KEY, sent_at REAL NOT NULL);
        """)

    def subscribe(self, endpoint: str, p256dh: str, auth: str):
        u = urlparse(endpoint)
        host = u.hostname or ""
        if u.scheme != "https" or len(endpoint) > 2000 or not any(host == h or host.endswith("." + h) for h in PUSH_HOSTS):
            raise ValueError("Địa chỉ thông báo đẩy không hợp lệ")
        try:
            sizes = [len(base64.urlsafe_b64decode(k + "=" * (-len(k) % 4))) for k in (p256dh, auth)]
        except ValueError:
            sizes = []
        if sizes != [65, 16]:
            raise ValueError("Khoá đăng ký thông báo không hợp lệ")
        with self.lock:
            self.db.execute(
                "INSERT INTO subscriptions VALUES(?,?,?,?) ON CONFLICT(endpoint) DO UPDATE SET "
                "p256dh=excluded.p256dh, auth=excluded.auth", (endpoint, p256dh, auth, time.time()))

    def unsubscribe(self, endpoint: str):
        with self.lock:
            self.db.execute("DELETE FROM subscriptions WHERE endpoint=?", (endpoint,))

    def subscriptions(self) -> list[dict]:
        with self.lock:
            rows = self.db.execute("SELECT endpoint, p256dh, auth FROM subscriptions ORDER BY created_at").fetchall()
        return [{"endpoint": e, "keys": {"p256dh": p, "auth": a}} for e, p, a in rows]

    def due(self, key: str, interval: float | None, now: float) -> bool:
        """Được gửi cảnh báo này chưa? interval=None: mỗi key chỉ gửi 1 lần."""
        with self.lock:
            r = self.db.execute("SELECT sent_at FROM alerts WHERE key=?", (key,)).fetchone()
        return r is None or (interval is not None and now - r[0] >= interval)

    def mark(self, keys: list[str], now: float):
        with self.lock:
            self.db.executemany("INSERT OR REPLACE INTO alerts VALUES(?,?)", [(k, now) for k in keys])


def send_webpush(sub: dict, payload: str, vapid: dict, subject: str) -> int:
    """Gửi 1 thông báo, trả về mã HTTP (0 = lỗi mạng)."""
    import requests
    from pywebpush import WebPushException, webpush

    try:
        r = webpush(sub, data=payload, vapid_private_key=vapid["private_key"], vapid_claims={"sub": subject},
                    ttl=86400, timeout=10, headers={"Urgency": "high"})
        return r.status_code
    except WebPushException as e:
        return e.response.status_code if e.response is not None else 0
    except requests.RequestException:
        return 0


class Notifier:
    """notify() xếp hàng thông báo; luồng run() gửi đi và định kỳ kiểm tra băng thông, ổ đĩa."""

    def __init__(self, store: PushStore, vapid_file: Path, subject: str, status, log, send=send_webpush):
        self.store, self.vapid_file, self.subject = store, Path(vapid_file), subject
        self.status, self.log, self._send = status, log, send
        # status() -> (percent, "YYYY-MM", free_gb, min_free_gb, số FLV chờ ghép, (tên việc, bắt đầu lúc) | None)
        self.queue: queue.Queue[tuple[str, str, str, str]] = queue.Queue()
        self.key_lock = threading.Lock()
        self._vapid: dict | None = None

    def vapid(self) -> dict:
        with self.key_lock:
            if self._vapid is None:
                self._vapid = load_vapid(self.vapid_file)
            return self._vapid

    def notify(self, title: str, body: str, tab: str, tag: str):
        self.queue.put((title, body, tab, tag))

    def deliver(self, title: str, body: str, tab: str, tag: str, stop: threading.Event | None = None) -> tuple[int, int]:
        """Gửi tới mọi thiết bị, trả về (số gửi được, số thiết bị). Có stop thì thử lại khi lỗi tạm thời."""
        subs = self.store.subscriptions()
        if not subs:
            return 0, 0
        payload = json.dumps({"title": title[:120], "body": body[:500], "tab": tab, "tag": tag}, ensure_ascii=False)
        vapid, ok = self.vapid(), 0
        for sub in subs:
            for delay in ((2, 10, None) if stop else (None,)):
                try:
                    code = self._send(sub, payload, vapid, self.subject)
                except Exception as e:  # vd khoá của 1 máy bị hỏng: không được chặn các máy còn lại
                    self.log(f"⚠ Không mã hoá/gửi được thông báo: {e!r}")
                    code = -1
                if (code == 0 or code == 429 or code >= 500) and delay and not stop.wait(delay):
                    continue
                break
            if 200 <= code < 300:
                ok += 1
            elif code in (404, 410):
                self.store.unsubscribe(sub["endpoint"])
                self.log("🔕 Xoá một thiết bị nhận thông báo đã hết hạn")
            elif code != -1:
                self.log(f"⚠ Gửi thông báo lỗi (HTTP {code or 'mạng'}, {urlparse(sub['endpoint']).hostname})")
        return ok, len(subs)

    def _alert(self, keys: list[str], interval: float | None, now: float, *msg, stop=None):
        # Chỉ đánh dấu khi có thiết bị nhận được, để chưa bật thông báo thì không mất cảnh báo
        if self.store.due(keys[0], interval, now) and self.deliver(*msg, stop=stop)[0]:
            self.store.mark(keys, now)

    def check(self, now: float | None = None, stop: threading.Event | None = None):
        now = time.time() if now is None else now
        percent, month, free, min_free, waiting, job = self.status()
        for level in (90, 70):
            if percent is not None and percent >= level:
                # Vượt 90% thì coi như đã báo cả mốc 70%
                self._alert([f"bw{lv}:{month}" for lv in (90, 70) if lv <= level], None, now,
                            f"{'⛔' if level == 90 else '⚠️'} Băng thông đã vượt {level}%",
                            f"Tháng này đã dùng {percent:g}% hạn mức.", "bandwidth", "bandwidth", stop=stop)
                break
        if free < min_free:
            self._alert(["disk_min", "disk_warn"], ALERT_INTERVAL, now, "⛔ Ổ đĩa VPS gần đầy",
                        f"Chỉ còn {free:.1f} GB, đang tạm ngừng ghi (trừ VIP). Hãy duyệt bớt video.",
                        "review", "disk", stop=stop)
        elif free < DISK_WARN_GB:
            self._alert(["disk_warn"], ALERT_INTERVAL, now, "⚠️ Ổ đĩa VPS sắp đầy",
                        f"Còn {free:.1f} GB trống, đang tạm ngừng ghi (trừ VIP). Hãy duyệt bớt video.", "review", "disk", stop=stop)

        if waiting > QUEUE_LIMIT:
            self._alert(["queue"], ALERT_INTERVAL, now, "⚠️ Hàng đợi ghép video quá dài",
                        f"{waiting} file FLV đang chờ ghép.", "overview", "queue", stop=stop)
        if job and now - job[1] > JOB_LIMIT:
            self._alert([f"job:{job[1]:.0f}"], None, now, "🐌 Một việc xử lý chạy quá 2 giờ", job[0],
                        "overview", "job", stop=stop)

    def run(self, stop: threading.Event):
        next_check = 0.0
        while not stop.is_set():
            try:
                self.deliver(*self.queue.get(timeout=2), stop=stop)
            except queue.Empty:
                pass
            except Exception as e:
                self.log(f"⚠ Lỗi gửi thông báo: {e!r}")
            if time.monotonic() >= next_check:
                next_check = time.monotonic() + CHECK_EVERY
                try:
                    self.check(stop=stop)
                except Exception as e:
                    self.log(f"⚠ Lỗi kiểm tra cảnh báo: {e!r}")
