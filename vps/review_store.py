"""Kho SQLite dùng chung: hàng chờ duyệt video full + bộ đếm giới hạn theo ngày (giờ Việt Nam).

Chỉ dùng thư viện chuẩn để nhẹ và dễ kiểm thử.
"""
import datetime
import json
import os
import re
import sqlite3
import threading
import time
from pathlib import Path
from zoneinfo import ZoneInfo

VN = ZoneInfo("Asia/Ho_Chi_Minh")
PACIFIC = ZoneInfo("America/Los_Angeles")  # Quota YouTube đặt lại lúc 0:00 giờ Thái Bình Dương

DISK_PAUSE_GB = 5  # dưới mức này thì tạm ngừng ghi mọi người trừ VIP
QUEUE_LIMIT = 50  # số FLV chờ ghép được coi là quá tải
HIGH_EXTRA_SLOTS = 2  # cố định trong rust-srec (high_priority_extra_slots)

PENDING, APPROVED, UPLOADING = "pending", "approved", "uploading"
PUBLISHED, FAILED, REJECTED = "published", "failed", "rejected"

# failed -> approved: bấm thử lại; uploading -> approved: hết quota (chờ hôm sau) hoặc dịch vụ khởi động lại
TRANSITIONS = {
    PENDING: {APPROVED, REJECTED},
    APPROVED: {UPLOADING, REJECTED},
    UPLOADING: {PUBLISHED, FAILED, APPROVED},
    FAILED: {APPROVED, REJECTED},
    PUBLISHED: set(),
    REJECTED: set(),
}
UPDATABLE = {"title", "description", "tags", "error", "retry_at", "approved_at", "progress", "upload_uri", "youtube_url"}


class InvalidTransition(Exception):
    pass


def vn_day(ts: float | None = None) -> str:
    return datetime.datetime.fromtimestamp(time.time() if ts is None else ts, VN).strftime("%Y-%m-%d")


def next_quota_reset(now: float | None = None) -> float:
    """5 phút sau 0:00 giờ Thái Bình Dương kế tiếp (khoảng 14h-15h giờ VN)."""
    d = datetime.datetime.fromtimestamp(time.time() if now is None else now, PACIFIC).date()
    return datetime.datetime.combine(d + datetime.timedelta(days=1), datetime.time(0, 5), PACIFIC).timestamp()


def env_limit(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name) or default)
    except ValueError:
        print(f"⚠ {name} không phải là số, dùng mặc định {default}", flush=True)
        return default


def hold_reason(videos: int, open_sessions: int, gb: float, max_videos: int, max_gb: float,
                disk_paused: bool = False, free_gb: float = 0) -> str:
    """Lý do không được bắt đầu phiên ghi mới ('' = được ghi). Giới hạn <= 0 nghĩa là không giới hạn.

    Mỗi phiên đang ghi / chờ gộp sẽ thành 1 video nên được giữ chỗ trước; nếu không, 30 luồng
    đang ghi lúc đạt 19/20 sẽ thành 49 video.
    """
    if max_videos > 0 and videos + open_sessions >= max_videos:
        return f"đủ {max_videos} video/ngày ({videos} xong, {open_sessions} đang ghi/chờ gộp)"
    if max_gb > 0 and gb >= max_gb:
        return f"đã tải {gb:.1f}/{max_gb:g} GB hôm nay"
    if disk_paused:
        return f"ổ đĩa còn trống {free_gb:.1f} GB, chờ ổ rộng hơn và hàng đợi ghép giảm"
    return ""


def raw_segments(raw_dir) -> list[str]:
    """Các đoạn ghi trong raw/: .flv (luồng app) và .ts (luồng web của rust-srec v0.9.3)."""
    return sorted(str(p) for p in Path(raw_dir).iterdir() if p.suffix.lower() in (".flv", ".ts"))


class DiskGuard:
    """Tạm ngừng khi ổ đĩa sắp đầy; chỉ ghi lại khi rộng thêm 1 GB VÀ hàng đợi ghép đã giảm, để không bật/tắt liên tục."""

    def __init__(self):
        self.paused = False

    def update(self, free_gb: float, flv_waiting: int, min_free_gb: float = 0) -> bool:
        limit = max(DISK_PAUSE_GB, min_free_gb)
        if free_gb < limit:
            self.paused = True
        elif free_gb >= limit + 1 and flv_waiting <= QUEUE_LIMIT:
            self.paused = False
        return self.paused


def concurrency_cap(configured: int, videos: int, open_sessions: int, recording: int, max_videos: int,
                    has_vip: bool = False) -> int:
    """max_concurrent_downloads gửi cho rust-srec để không vượt số video còn lại trong ngày.

    Khi hết luồng, rust-srec cho HIGH vào trước, và HIGH luôn có thêm 2 luồng riêng ngoài số này.
    Trừ sẵn 2 luồng đó nên các suất cuối trong ngày dành cho HIGH. Khi có VIP, 2 luồng riêng chỉ
    thuộc về VIP (xem record_vps.srec_priority) nên không trừ.
    """
    if max_videos <= 0:
        return max(1, configured)
    remaining = max(0, max_videos - videos - open_sessions)
    return max(1, min(configured, recording + remaining - (0 if has_vip else HIGH_EXTRA_SLOTS)))


def suggest_metadata(nick: str, username: str, started: datetime.datetime, live_title: str = "") -> dict:
    nick = re.sub(r"[<>,]", " ", nick).strip() or username
    d = started.astimezone(VN)
    desc = f"{nick} livestream trên Bigo Live ngày {d:%d/%m/%Y} lúc {d:%H:%M}."
    if live_title:
        desc += "\n" + re.sub(r"[<>]", " ", live_title).strip()
    tags = list(dict.fromkeys([nick, username, "Bigo Live", "livestream", f"{d:%d/%m/%Y}"]))
    return {"title": f"{nick} - Bigo Live {d:%d/%m/%Y}"[:100], "description": desc, "tags": tags}


def validate_metadata(title: str, description: str, tags: list[str]) -> tuple[str, str, list[str]]:
    """Kiểm tra theo giới hạn của YouTube; sai thì ValueError."""
    title, description = title.strip(), description.strip()
    tags = list(dict.fromkeys(t.strip() for t in tags if t.strip()))
    if not title or len(title) > 100:
        raise ValueError("Tiêu đề phải có từ 1 đến 100 ký tự")
    if any(c in title + description for c in "<>"):
        raise ValueError("Tiêu đề và mô tả không được chứa ký tự < hoặc >")
    if len(description.encode("utf-8")) > 5000:
        raise ValueError("Mô tả tối đa 5000 byte")
    # YouTube tính cả dấu phẩy ngăn cách, và cặp ngoặc kép cho tag có dấu cách
    if sum(len(t) + (2 if " " in t else 0) for t in tags) + max(0, len(tags) - 1) > 500:
        raise ValueError("Tổng độ dài tags tối đa 500 ký tự")
    return title, description, tags


class ReviewStore:
    def __init__(self, work_dir: Path):
        self.review_dir = Path(work_dir) / "review"
        self.review_dir.mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()
        self.db = sqlite3.connect(Path(work_dir) / "review.db", check_same_thread=False, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS videos(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                filename TEXT NOT NULL, streamer TEXT NOT NULL, nickname TEXT NOT NULL,
                day TEXT NOT NULL, started_at REAL NOT NULL, created_at REAL NOT NULL,
                duration REAL NOT NULL, size INTEGER NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                title TEXT NOT NULL, description TEXT NOT NULL, tags TEXT NOT NULL,
                clips_done INTEGER NOT NULL DEFAULT 0, progress INTEGER NOT NULL DEFAULT 0,
                error TEXT NOT NULL DEFAULT '', retry_at REAL NOT NULL DEFAULT 0,
                approved_at REAL NOT NULL DEFAULT 0, updated_at REAL NOT NULL,
                upload_uri TEXT NOT NULL DEFAULT '', youtube_url TEXT NOT NULL DEFAULT '');
            CREATE INDEX IF NOT EXISTS videos_status ON videos(status);
            CREATE TABLE IF NOT EXISTS daily(
                day TEXT PRIMARY KEY, videos INTEGER NOT NULL DEFAULT 0, bytes INTEGER NOT NULL DEFAULT 0);
            CREATE TABLE IF NOT EXISTS raw_files(name TEXT PRIMARY KEY, size INTEGER NOT NULL);
        """)

    def close(self):
        with self.lock:
            self.db.close()

    # ---------- Bộ đếm theo ngày ----------
    def _bump(self, day: str, videos: int = 0, size: int = 0):
        self.db.execute(
            "INSERT INTO daily(day, videos, bytes) VALUES(?,?,?) "
            "ON CONFLICT(day) DO UPDATE SET videos=videos+excluded.videos, bytes=bytes+excluded.bytes",
            (day, videos, size),
        )

    def count_video(self, now: float | None = None):
        with self.lock:
            self._bump(vn_day(now), videos=1)

    def usage(self, now: float | None = None) -> tuple[int, int]:
        """(số video, số byte tải về) trong ngày theo giờ VN."""
        with self.lock:
            r = self.db.execute("SELECT videos, bytes FROM daily WHERE day=?", (vn_day(now),)).fetchone()
        return (r["videos"], r["bytes"]) if r else (0, 0)

    def track_downloads(self, raw_dir: Path, now: float | None = None):
        """Cộng phần tăng thêm của các file .flv vào hôm nay; bền qua khởi động lại."""
        today = vn_day(now)
        with self.lock, self.db:
            self.db.execute("BEGIN")
            # Liệt kê trong lock để 2 luồng gọi cùng lúc không đếm trùng file vừa bị xoá
            files = {}
            for p in map(Path, raw_segments(raw_dir)):
                try:
                    st = p.stat()
                    files[p.name] = (st.st_size, st.st_mtime)
                except FileNotFoundError:
                    pass
            seen = {r["name"]: r["size"] for r in self.db.execute("SELECT name, size FROM raw_files")}
            added = 0
            for name, (size, mtime) in files.items():
                if name in seen:
                    added += max(0, size - seen[name])
                elif vn_day(mtime) == today:  # file cũ từ hôm trước thì chỉ ghi nhận mốc
                    added += size
                if size > seen.get(name, -1):
                    self.db.execute("INSERT OR REPLACE INTO raw_files VALUES(?,?)", (name, size))
            self.db.executemany("DELETE FROM raw_files WHERE name=?", [(n,) for n in seen if n not in files])
            if added:
                self._bump(today, size=added)

    # ---------- Hàng chờ duyệt ----------
    def add_video(self, path: Path, streamer: str, nickname: str, day: str, started: datetime.datetime,
                  duration: float, live_title: str = "", now: float | None = None, part: int = 1) -> int:
        """Thêm video pending và tăng bộ đếm ngày trong cùng 1 transaction.

        part > 1: phần tách thêm của cùng một phiên (khác độ phân giải), không tính thêm suất trong ngày.
        """
        now = time.time() if now is None else now
        m = suggest_metadata(nickname, streamer, started, live_title)
        if part > 1:
            m["title"] = f"{m['title'][:88]} (phần {part})"
        with self.lock, self.db:
            self.db.execute("BEGIN")
            cur = self.db.execute(
                "INSERT INTO videos(filename, streamer, nickname, day, started_at, created_at, duration, size,"
                " title, description, tags, updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (path.name, streamer, nickname, day, started.timestamp(), now, duration, path.stat().st_size,
                 m["title"], m["description"], json.dumps(m["tags"], ensure_ascii=False), now),
            )
            if part == 1:
                self._bump(vn_day(now), videos=1)
            return cur.lastrowid

    @staticmethod
    def _row(r) -> dict | None:
        return dict(r, tags=json.loads(r["tags"])) if r else None

    def get(self, vid: int) -> dict | None:
        with self.lock:
            return self._row(self.db.execute("SELECT * FROM videos WHERE id=?", (vid,)).fetchone())

    def path(self, v: dict) -> Path:
        return self.review_dir / v["filename"]

    def list_videos(self, history: int = 30) -> list[dict]:
        """Toàn bộ video chưa xong + một số video đã đăng/từ chối gần nhất."""
        with self.lock:
            rows = self.db.execute(
                "SELECT * FROM videos WHERE status NOT IN (?,?) ORDER BY id DESC", (PUBLISHED, REJECTED)).fetchall()
            rows += self.db.execute(
                "SELECT * FROM videos WHERE status IN (?,?) ORDER BY updated_at DESC LIMIT ?",
                (PUBLISHED, REJECTED, history)).fetchall()
        return [self._row(r) for r in rows]

    def update(self, vid: int, **fields):
        bad = set(fields) - UPDATABLE
        if bad:
            raise ValueError(f"Trường không hợp lệ: {bad}")
        if "tags" in fields:
            fields["tags"] = json.dumps(fields["tags"], ensure_ascii=False)
        with self.lock:
            self.db.execute(
                f"UPDATE videos SET {''.join(k + '=?, ' for k in fields)}updated_at=? WHERE id=?",
                (*fields.values(), time.time(), vid))

    def transition(self, vid: int, to: str, **fields) -> dict:
        with self.lock, self.db:
            self.db.execute("BEGIN")
            v = self.get(vid)
            if v is None:
                raise KeyError(vid)
            if to not in TRANSITIONS[v["status"]]:
                raise InvalidTransition(f"Không thể chuyển từ {v['status']} sang {to}")
            self.db.execute("UPDATE videos SET status=? WHERE id=?", (to, vid))
            self.update(vid, **fields)
            return self.get(vid)

    def approve(self, vid: int, title: str, description: str, tags: list[str]) -> dict:
        title, description, tags = validate_metadata(title, description, tags)
        with self.lock:
            v = self.get(vid)
            if v is None:
                raise KeyError(vid)
            same = (v["title"], v["description"], v["tags"]) == (title, description, tags)
            return self.transition(
                vid, APPROVED, title=title, description=description, tags=tags, error="", retry_at=0,
                progress=0, approved_at=time.time(),
                # Phiên upload dở gắn với metadata cũ, chỉ nối tiếp được khi không sửa gì
                upload_uri=v["upload_uri"] if same else "")

    def reject(self, vid: int) -> dict:
        v = self.transition(vid, REJECTED, error="", retry_at=0, upload_uri="")
        self.purge(vid)
        return v

    def claim_next(self, now: float | None = None) -> dict | None:
        """Lấy video approved lâu nhất để upload. Đang chờ quota thì cả hàng đợi cùng chờ."""
        now = time.time() if now is None else now
        with self.lock:
            if self.db.execute("SELECT 1 FROM videos WHERE status=? AND retry_at>?", (APPROVED, now)).fetchone():
                return None
            r = self.db.execute(
                "SELECT id FROM videos WHERE status=? ORDER BY approved_at, id LIMIT 1", (APPROVED,)).fetchone()
            return self.transition(r["id"], UPLOADING, error="", retry_at=0) if r else None

    def wait_quota(self, vid: int, now: float | None = None) -> dict:
        return self.transition(vid, APPROVED, retry_at=next_quota_reset(now), upload_uri="", progress=0,
                               error="Hết quota YouTube, tự thử lại hôm sau")

    def publish(self, vid: int, url: str) -> dict:
        v = self.transition(vid, PUBLISHED, youtube_url=url, progress=100, error="", upload_uri="")
        self.purge(vid)
        return v

    def recover(self) -> list[dict]:
        """Gọi khi khởi động: nối lại upload dở, trả về các video chưa cắt clip xong."""
        with self.lock:
            for r in self.db.execute("SELECT id FROM videos WHERE status=?", (UPLOADING,)).fetchall():
                self.transition(r["id"], APPROVED)
            rows = [self._row(r) for r in self.db.execute("SELECT * FROM videos WHERE clips_done=0 ORDER BY id")]
        return rows

    def finish_clips(self, vid: int):
        with self.lock:
            self.db.execute("UPDATE videos SET clips_done=1 WHERE id=?", (vid,))
        self.purge(vid)

    def purge(self, vid: int):
        """Xoá file của video đã đăng/từ chối; nếu luồng cắt clip còn dùng file thì finish_clips sẽ xoá."""
        with self.lock:
            v = self.get(vid)
            if v and v["clips_done"] and v["status"] in (PUBLISHED, REJECTED):
                self.path(v).unlink(missing_ok=True)
