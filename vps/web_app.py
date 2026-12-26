"""Web Dashboard quản lý ghi hình Bigo Live 24/7 cho VPS 2 GB RAM.

Chạy chung 1 tiến trình nhẹ (~40-60 MB RAM):
- Quản lý tiến trình `rust-srec` (tự khởi động lại, đồng bộ streamer, bật/tắt, xóa, ưu tiên, ghi chú).
- Vòng lặp nền tự động gộp `.flv` -> `.mp4`, cắt clip ngắn 9:16 (dance + sôi nổi) và `rclone move` clip lên OneDrive 1 TB.
- Video full vào hàng chờ duyệt (`review/` + SQLite); duyệt xong thì đăng YouTube bằng luồng nền.
- Giới hạn mỗi ngày: MAX_VIDEOS_PER_DAY, MAX_GB_PER_DAY (0 = không giới hạn).
- Giao diện web quản lý (FastAPI + HTML responsive, bảo vệ bằng mật khẩu).
"""
import collections
import datetime
import glob
import hashlib
import hmac
import json
import os
import queue
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal
from zoneinfo import ZoneInfo

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, HTMLResponse, StreamingResponse
from pydantic import BaseModel

# Tái sử dụng hàm xử lý media/highlight/rust-srec từ record_vps.py
sys.path.insert(0, str(Path(__file__).resolve().parent))
import bandwidth as bw  # noqa: E402
import push  # noqa: E402
import record_vps as rv  # noqa: E402
import review_store as rs  # noqa: E402
import youtube_upload as yt  # noqa: E402

VN = ZoneInfo("Asia/Ho_Chi_Minh")
STATIC_DIR = Path(__file__).resolve().parent / "static"

DEFAULT_SETTINGS = {
    "auto_cut_shorts": True,
    "shorts_only": False,
    "clip_sec": 45,
    "max_clips": 3,
    "min_video_min": 2.0,
    "dance_weight": 0.6,
    "session_end_min": 5,
    "gap_sec": 120,
    "min_free_gb": 2.0,
    "max_concurrent": 30,
    "remote": "onedrive:bigo_records",
}


class Manager:
    """Quản lý trạng thái dùng chung giữa vòng lặp ghi/gộp/cắt và API Web."""

    def __init__(self):
        self.srec_exe = Path(os.environ.get("SREC_EXE", "/opt/bigo-vps/bin/rust-srec"))
        self.usernames_file = Path(os.environ.get("USERNAMES_FILE", "/opt/bigo-vps/usernames.txt"))
        self.work_dir = Path(os.environ.get("WORK_DIR", "/opt/bigo-vps/data"))
        self.srec_home = Path(os.environ.get("SREC_HOME", "/opt/bigo-vps/srec_home"))
        self.rclone_config = os.environ.get("RCLONE_CONFIG", "/opt/bigo-vps/rclone.conf")
        self.srec_port = int(os.environ.get("SREC_PORT", "12555"))
        self.check_every = int(os.environ.get("CHECK_EVERY", "180"))
        self.no_srec = os.environ.get("DISABLE_SREC", "0") == "1"

        self.raw_dir = self.work_dir / "raw"
        self.merged_dir = self.work_dir / "merged"
        self.shorts_dir = self.work_dir / "shorts"
        self.tmp_dir = Path(tempfile.mkdtemp(prefix="bigo_web_"))
        for d in (self.work_dir, self.raw_dir, self.merged_dir, self.shorts_dir):
            d.mkdir(parents=True, exist_ok=True)

        self.settings_file = self.work_dir / "settings.json"
        self.meta_file = self.work_dir / "streamers_meta.json"
        self.nick_file = self.work_dir / "nicknames.json"

        self.lock = threading.Lock()
        self.logs: collections.deque[str] = collections.deque(maxlen=400)
        self.settings = self._load_json(self.settings_file, dict(DEFAULT_SETTINGS))
        for k, v in DEFAULT_SETTINGS.items():
            self.settings.setdefault(k, v)
        self.meta: dict[str, dict] = self._load_json(self.meta_file, {})
        self.nicks: dict[str, str] = self._load_json(self.nick_file, {})

        self.proc: subprocess.Popen | None = None
        self.stop_event = threading.Event()
        self.store = rs.ReviewStore(self.work_dir)
        self.max_videos = int(rs.env_limit("MAX_VIDEOS_PER_DAY", 20))
        self.max_gb = rs.env_limit("MAX_GB_PER_DAY", 35)
        self.bandwidth = bw.BandwidthMeter(
            self.work_dir / "bandwidth.json", rs.env_limit("BANDWIDTH_QUOTA_GB", 1536))
        self._bw_thread: threading.Thread | None = None
        self.push = push.Notifier(
            push.PushStore(self.work_dir / "push.db"), yt.secrets_dir() / "vapid.json",
            # Apple bắt buộc có địa chỉ liên hệ hợp lệ (https: hoặc mailto:)
            os.environ.get("VAPID_SUBJECT") or "https://bigo-live.duckdns.org", self._alert_status, self.log)
        self.hold = ""  # lý do đang ngừng bắt đầu phiên mới
        self._cap: int | None = None
        self._cut: set[str] = set()  # đang bị cắt ngang để nhường VIP
        self._hold_normal = False
        self._last_preempt = 0.0
        self.sync_lock = threading.RLock()
        self.merge_lock = threading.Lock()
        self.job_queue: queue.Queue[tuple[Path, str, int | None]] = queue.Queue()
        self._od_cache: tuple[float, dict] = (0.0, {})
        self._worker_thread: threading.Thread | None = None
        self._monitor_thread: threading.Thread | None = None

    def _alert_status(self) -> tuple:
        return (
            self.bandwidth.summary()["percent"], datetime.datetime.now(VN).strftime("%Y-%m"),
            shutil.disk_usage(self.work_dir).free / 1e9, float(self.settings["min_free_gb"]),
        )

    def _load_json(self, path: Path, default):
        if path.exists():
            try:
                return json.loads(path.read_text(encoding="utf-8"))
            except Exception:
                pass
        return default

    def _save_json(self, path: Path, data):
        path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")

    def log(self, msg: str):
        line = f"[{datetime.datetime.now(VN):%H:%M:%S}] {msg}"
        with self.lock:
            self.logs.append(line)
        print(line, flush=True)

    # ---------- Nicknames & Metadata ----------
    def remember_nick(self, u: str, nick: str):
        k = u.lower()
        if nick and self.nicks.get(k) != nick:
            self.nicks[k] = nick
            self._save_json(self.nick_file, self.nicks)

    def nickname(self, u: str) -> str:
        k = u.lower()
        if k not in self.nicks:
            try:
                r = rv.requests.get(
                    "https://ta.bigo.tv/official_website/OUserCenter/getUserInfoStudio",
                    params={"bigoId": u}, headers={"User-Agent": "Mozilla/5.0"}, timeout=10,
                )
                self.remember_nick(u, ((r.json().get("data") or {}).get("nickname") or "").strip())
            except Exception:
                pass
        val = self.nicks.get(k)
        return rv.clean_name(val, 50) if val else u

    def _rclone_base(self) -> list[str]:
        cmd = ["rclone"]
        if self.rclone_config and os.path.exists(self.rclone_config):
            cmd += ["--config", self.rclone_config]
        return cmd

    def _read_usernames_list(self) -> list[str]:
        return rv.load_usernames(self.usernames_file)

    def _write_usernames_list(self, ids: list[str]):
        self.usernames_file.parent.mkdir(parents=True, exist_ok=True)
        header = "# Danh sách ID Bigo Live (quản lý từ Web Dashboard)\n"
        self.usernames_file.write_text(header + "\n".join(ids) + ("\n" if ids else ""), encoding="utf-8")

    # ---------- Lifecycle ----------
    def start(self):
        self.stop_event.clear()
        for v in self.store.recover():
            self.job_queue.put((self.store.path(v), v["day"], v["id"]))
        threading.Thread(target=self._upload_loop, daemon=True).start()
        self._bw_thread = threading.Thread(target=self.bandwidth.run, args=(self.stop_event, self.log), daemon=True)
        self._bw_thread.start()
        threading.Thread(target=self.push.run, args=(self.stop_event,), daemon=True).start()
        self._worker_thread = threading.Thread(target=self._worker_loop, daemon=True)
        self._worker_thread.start()
        if not self.no_srec:
            self._monitor_thread = threading.Thread(target=self._monitor_loop, daemon=True)
            self._monitor_thread.start()
            threading.Thread(target=self._limit_loop, daemon=True).start()
        self.log("Web Dashboard đã khởi động.")

    def stop(self):
        self.stop_event.set()
        if self._bw_thread:
            self._bw_thread.join(timeout=5)  # kịp ghi số băng thông cuối xuống đĩa
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    # ---------- rust-srec Control ----------
    def ensure_srec(self) -> bool:
        if self.no_srec:
            return False
        if rv.healthy(self.srec_port):
            return True
        if not self.srec_exe.exists():
            self.log(f"⚠ Không tìm thấy rust-srec tại {self.srec_exe}")
            return False
        try:
            self.log("Khởi động rust-srec...")
            self._cap = self.day_status()["cap"]
            self.proc = rv.start_srec(
                self.srec_exe, self.srec_port, self.srec_home,
                self.raw_dir, self._cap,
            )
            self.sync_all_streamers()
            self.log("rust-srec đã sẵn sàng.")
            return True
        except BaseException as e:
            self.log(f"✗ Lỗi khởi động rust-srec: {e}")
            return False

    def restart_srec(self):
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        subprocess.run(["pkill", "-f", "rust-srec"], capture_output=True)
        time.sleep(2)
        self.proc = None
        return self.ensure_srec()

    def sync_all_streamers(self, hold: str | None = None):
        """hold=None: tự tính lại giới hạn."""
        if not rv.healthy(self.srec_port):
            return
        with self.sync_lock:
            hold = self.day_status()["hold"] if hold is None else hold
            rv.sync_streamers(self._wanted(), self.srec_port, hold=bool(hold),
                              recording=rv.recording_names(self.raw_dir), delete_missing=True,
                              hold_normal=self._hold_normal, cut=self._cut)
            # Chỉ ghi nhận sau khi đồng bộ thành công, để lần lỗi sẽ được thử lại ở vòng sau
            was, self.hold = self.hold, hold
            if hold and not was:
                self.log(f"⏸ Ngừng bắt đầu phiên ghi mới: {hold}")
            elif was and not hold:
                self.log("▶ Tiếp tục ghi phiên mới.")

    def _wanted(self) -> dict[str, tuple[bool, str]]:
        out = {}
        for u in self._read_usernames_list():
            m = self.meta.get(u.lower(), {})
            out[u] = (m.get("enabled", True), m.get("priority", "HIGH"))
        return out

    def _pick_cut(self, st: dict) -> set[str]:
        """ID phải cắt ngang để giữ phiên live của VIP; rỗng nếu VIP không gặp vấn đề."""
        wanted = {u.lower(): p for u, (enabled, p) in self._wanted().items() if enabled}
        vips = {k for k, p in wanted.items() if p == "VIP"}
        if not vips:
            return set()
        live = {s["name"].lower() for s in rv.streamers(self.srec_port) if s.get("state") == "LIVE"}
        recording = rv.recording_names(self.raw_dir)
        others = recording - vips
        vip_on = vips & (live | recording)
        if not vip_on or not others:
            return set()
        if st["disk_low"]:
            return others  # dành toàn bộ chỗ trống còn lại cho VIP
        # VIP đang live mà chưa ghi được do hết luồng: cắt 1 người mỗi phút, NORMAL trước
        full = len(recording) >= st["cap"] + rs.HIGH_EXTRA_SLOTS
        if (vips & live) - recording and full and time.time() - self._last_preempt > 60:
            self._last_preempt = time.time()
            return {min(others, key=lambda k: (wanted.get(k) != "NORMAL", k))}
        return set()

    # ---------- Streamer CRUD ----------
    def list_streamers_view(self) -> list[dict]:
        ids = self._read_usernames_list()
        srec_map = {}
        if rv.healthy(self.srec_port):
            try:
                srec_map = {s["name"].lower(): s for s in rv.streamers(self.srec_port)}
            except Exception:
                pass
        out = []
        for u in ids:
            k = u.lower()
            s = srec_map.get(k, {})
            m = self.meta.get(k, {})
            flvs = [
                f for f in glob.glob(str(self.raw_dir / "*.flv"))
                if re.match(re.escape(u) + r"-\d{8}-\d{6}-", os.path.basename(f), re.I)
            ]
            raw_mb = round(sum(os.path.getsize(f) for f in flvs) / 1e6, 1)
            out.append({
                "id": u,
                "srec_id": s.get("id"),
                "nickname": self.nicks.get(k, ""),
                "enabled": m.get("enabled", True),  # ý muốn người dùng, không phải trạng thái tạm ngừng do giới hạn
                "priority": m.get("priority", "HIGH"),
                "state": s.get("state", "OFFLINE" if not rv.healthy(self.srec_port) else "NOT_LIVE"),
                "last_error": s.get("last_error") or "",
                "note": m.get("note", ""),
                "raw_files": len(flvs),
                "raw_mb": raw_mb,
                "url": f"https://www.bigo.tv/{u}",
            })
        out.sort(key=lambda x: (x["priority"] != "VIP", 0 if x["state"] == "LIVE" else 1, 0 if x["enabled"] else 1, x["id"].lower()))
        return out

    def add_streamers(self, raw_text: str, priority: str = "HIGH", note: str = "") -> list[str]:
        tokens = [t.strip() for t in re.split(r"[\s,;]+", raw_text.strip()) if t.strip()]
        ids = self._read_usernames_list()
        have = {u.lower() for u in ids}
        added = []
        for u in tokens:
            u = re.sub(r"^https?://(?:www\.)?bigo\.tv/(?:vi/)?", "", u).strip("/")
            if not re.fullmatch(r"[A-Za-z0-9._-]+", u):
                continue
            k = u.lower()
            if k not in have:
                ids.append(u)
                have.add(k)
                self.meta[k] = {"enabled": True, "priority": priority, "note": note}
                added.append(u)
        if added:
            self._write_usernames_list(ids)
            self._save_json(self.meta_file, self.meta)
            self.sync_all_streamers()
            self.log(f"+ Thêm {len(added)} streamer: {', '.join(added)}")
            threading.Thread(target=self._fetch_nicks_bg, args=(added,), daemon=True).start()
        return added

    def _fetch_nicks_bg(self, ids: list[str]):
        for u in ids:
            self.nickname(u)

    def update_streamer(self, u: str, enabled: bool | None = None, priority: str | None = None, note: str | None = None):
        k = u.lower()
        m = self.meta.setdefault(k, {"enabled": True, "priority": "HIGH", "note": ""})
        if enabled is not None:
            m["enabled"] = enabled
        if priority is not None:
            m["priority"] = priority
        if note is not None:
            m["note"] = note
        self._save_json(self.meta_file, self.meta)
        self.sync_all_streamers()
        self.log(f"Cập nhật {u}: enabled={m['enabled']}, priority={m['priority']}, note={m['note']!r}")

    def delete_streamer(self, u: str):
        k = u.lower()
        ids = [x for x in self._read_usernames_list() if x.lower() != k]
        self._write_usernames_list(ids)
        self.meta.pop(k, None)
        self._save_json(self.meta_file, self.meta)
        self.sync_all_streamers()
        self.log(f"- Đã xóa streamer: {u}")

    # ---------- Merge, Shorts & OneDrive ----------
    def _sessions_by_user(self):
        gap = int(self.settings["gap_sec"])
        segs = {}
        for f in glob.glob(str(self.raw_dir / "*.flv")):
            m = rv.SEG.match(os.path.basename(f))
            if m:
                segs.setdefault(m.group(1).lower(), []).append(
                    (datetime.datetime.strptime(m.group(2), "%Y%m%d-%H%M%S"), f, m.group(3))
                )
        res = {}
        for u, items in segs.items():
            ss, end = [], None
            for st, f, title in sorted(items):
                try:
                    mtime = os.path.getmtime(f)
                except FileNotFoundError:  # luồng khác vừa gộp xong và xoá
                    continue
                if end is None or st.timestamp() - end > gap:
                    ss.append([])
                ss[-1].append((st, f, title))
                end = max(end or 0, mtime)
            res[u] = ss
        return res

    def _merge_file(self, part, out: Path) -> tuple[str | None, str]:
        tmp = self.tmp_dir / f"merging_{threading.get_ident()}.mp4"
        w, h = 540, 900
        run = lambda cmd: subprocess.run(cmd, capture_output=True, text=True)
        if len({q for _, _, q, _ in part}) == 1:
            lst = self.tmp_dir / f"list_{threading.get_ident()}.txt"
            lst.write_text("".join("file '" + f.replace("'", "'\\''") + "'\n" for f, *_ in part), encoding="utf-8")
            p = run([
                "ffmpeg", "-v", "error", "-y", "-f", "concat", "-safe", "0", "-i", str(lst),
                "-c", "copy", *(["-tag:v", "hvc1"] if part[0][2].startswith("hevc") else []),
                "-movflags", "+faststart", str(tmp),
            ])
            if p.returncode == 0:
                shutil.move(str(tmp), str(out))
                return "giữ nguyên", ""
        n, audio = len(part), all(a for *_, a in part)
        fc = "".join(
            f"[{i}:v]scale={w}:{h}:force_original_aspect_ratio=decrease,"
            f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2,setsar=1,fps=30,format=yuv420p[v{i}];"
            for i in range(n)
        )
        if audio:
            fc += "".join(f"[{i}:a]aformat=sample_rates=44100:channel_layouts=stereo[a{i}];" for i in range(n))
            fc += "".join(f"[v{i}][a{i}]" for i in range(n)) + f"concat=n={n}:v=1:a=1[v][a]"
            maps = ["-map", "[v]", "-map", "[a]", "-c:a", "aac", "-b:a", "128k"]
        else:
            fc += "".join(f"[v{i}]" for i in range(n)) + f"concat=n={n}:v=1:a=0[v]"
            maps = ["-map", "[v]"]
        p = run([
            "ffmpeg", "-v", "error", "-y", *sum([["-i", f] for f, *_ in part], []),
            "-filter_complex", fc, *maps, "-c:v", "libx264", "-preset", "veryfast", "-crf", "22",
            "-threads", "2", "-movflags", "+faststart", str(tmp),
        ])
        if p.returncode == 0:
            shutil.move(str(tmp), str(out))
            return "encode lại", ""
        return None, p.stderr[-400:]

    def _cut_short(self, src: Path, start_sec: float, clip_sec: int, out_path: Path, has_audio: bool) -> tuple[bool, str]:
        tmp = self.tmp_dir / f"short_{threading.get_ident()}.mp4"
        vf = (
            "[0:v]split=2[bg][fg];"
            "[bg]scale=720:1280:force_original_aspect_ratio=increase,crop=720:1280,boxblur=20:5[bg2];"
            "[fg]scale=720:1280:force_original_aspect_ratio=decrease[fg2];"
            "[bg2][fg2]overlay=(W-w)/2:(H-h)/2,fps=30,format=yuv420p[v]"
        )
        cmd = [
            "ffmpeg", "-v", "error", "-y", "-ss", str(start_sec), "-i", str(src), "-t", str(clip_sec),
            "-filter_complex", vf, "-map", "[v]",
            *(["-map", "0:a:0?", "-c:a", "aac", "-b:a", "128k", "-ar", "44100", "-ac", "2"] if has_audio else ["-an"]),
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "22", "-threads", "2", "-movflags", "+faststart", str(tmp),
        ]
        p = subprocess.run(cmd, capture_output=True, text=True)
        if p.returncode == 0 and tmp.exists():
            shutil.move(str(tmp), str(out_path))
            return True, ""
        return False, p.stderr[-300:]

    def upload_file(self, local_path: Path, day: str, subdir: str = "") -> bool:
        remote = (self.settings.get("remote") or "").strip().rstrip("/")
        if not remote or not local_path.exists() or not shutil.which("rclone"):
            return False
        remote_dir = f"{remote}/{day}" + (f"/{subdir}" if subdir else "")
        cmd = self._rclone_base() + [
            "move", str(local_path), remote_dir,
            "--retries", "5", "--low-level-retries", "10", "--transfers", "2",
        ]
        p = subprocess.run(cmd, capture_output=True, text=True)
        if p.returncode == 0:
            self.log(f"☁ OneDrive: {remote_dir}/{local_path.name}")
            return True
        self.log(f"⚠ Lỗi rclone ({local_path.name}): {p.stderr[-200:]}")
        return False

    # ---------- Giới hạn mỗi ngày ----------
    def day_status(self) -> dict:
        videos, size = self.store.usage()
        n_open = sum(len(ss) for ss in self._sessions_by_user().values())
        gb = size / 1e9
        free = shutil.disk_usage(self.work_dir).free / 1e9
        min_free = float(self.settings["min_free_gb"])
        vips = {u.lower() for u, (enabled, p) in self._wanted().items() if enabled and p == "VIP"}
        return {
            "videos": videos, "max_videos": self.max_videos, "open_sessions": n_open,
            "gb": round(gb, 1), "max_gb": self.max_gb,
            "hold": rs.hold_reason(
                videos, n_open, gb, self.max_videos, self.max_gb,
                free, min_free),
            "disk_low": free < min_free,
            # Có VIP thì HIGH/NORMAL như nhau trong rust-srec, nên tự giữ 2 suất cuối ngày cho HIGH
            "hold_normal": bool(vips) and 0 < self.max_videos <= videos + n_open + rs.HIGH_EXTRA_SLOTS,
            "cap": rs.concurrency_cap(
                int(self.settings["max_concurrent"]), videos, n_open,
                len(rv.recording_names(self.raw_dir) - vips), self.max_videos, bool(vips)),
        }

    def apply_limits(self):
        """Cập nhật bộ đếm và bật/tắt việc bắt đầu phiên mới. Sang ngày mới bộ đếm về 0 nên tự ghi lại."""
        with self.sync_lock:
            self.store.track_downloads(self.raw_dir)
            st = self.day_status()
            if not rv.healthy(self.srec_port):
                return
            if st["cap"] != self._cap:
                rv.api("PATCH", "/config/global", self.srec_port, json={"max_concurrent_downloads": st["cap"]})
                self._cap = st["cap"]
            cut, was_cut = self._pick_cut(st), self._cut
            changed = cut != was_cut or st["hold_normal"] != self._hold_normal
            if cut - was_cut:
                self.log(f"✂ Cắt phiên của {', '.join(sorted(cut - was_cut))} để giữ phiên live của VIP")
            self._cut, self._hold_normal = cut, st["hold_normal"]
            if st["hold"] or self.hold or cut or self._hold_normal or changed:
                try:
                    self.sync_all_streamers(st["hold"])
                except Exception:
                    self._cut, self._hold_normal = was_cut | cut, True  # buộc đồng bộ lại ở vòng sau
                    raise

    def _limit_loop(self):
        while not self.stop_event.wait(15):
            try:
                self.apply_limits()
            except Exception as e:
                self.log(f"[giới hạn] lỗi: {e!r}")

    def _upload_loop(self):
        while not self.stop_event.wait(3):
            try:
                v = self.store.claim_next()
                if v:
                    self.log(f"⬆ Bắt đầu đăng YouTube: {v['title']}")
                    yt.process(
                        self.store, v, self.log, self.stop_event,
                        notify=lambda title, body: self.push.notify(title, body, "review", f"video-{v['id']}"))
            except Exception as e:
                self.log(f"⚠ Lỗi luồng đăng YouTube: {e!r}")

    def merge_ready(self, final: bool = False) -> int:
        with self.merge_lock:  # nút "Gộp ngay" và vòng lặp nền không được gộp trùng 1 phiên
            return self._merge_ready(final)

    def _merge_ready(self, final: bool) -> int:
        self.store.track_downloads(self.raw_dir)
        quiet_min = int(self.settings["session_end_min"])
        now = time.time()
        merged_count = 0
        for u, ss in sorted(self._sessions_by_user().items()):
            for s in ss:
                if not final and now - max(os.path.getmtime(f) for _, f, _ in s) < quiet_min * 60:
                    continue
                part = []
                for st, f, title in s:
                    q, dur, a = rv.media_info(f)
                    if q != "?" and dur >= 1:
                        part.append((f, dur, q, a))
                        continue
                    self.log(f"Bỏ đoạn hỏng/rỗng: {os.path.basename(f)}")
                    if os.path.getsize(f) < 1e6:
                        os.remove(f)
                    else:
                        (self.raw_dir / "failed").mkdir(exist_ok=True)
                        shutil.move(f, str(self.raw_dir / "failed" / os.path.basename(f)))
                if not part:
                    continue
                day = s[0][0].astimezone(VN).strftime("%Y-%m-%d")
                live_title = next((t for *_, t in s if t.strip()), "")
                base = f"{self.nickname(u)} - {rv.clean_name(live_title)} - {s[0][0].astimezone(VN):%d-%m-%Y %Hh%M}"
                shorts_only = bool(self.settings.get("shorts_only", False))
                out_dir = self.merged_dir if shorts_only else self.store.review_dir
                out, idx = out_dir / f"{base}.mp4", 2
                while out.exists():
                    out, idx = out_dir / f"{base} ({idx}).mp4", idx + 1
                t0 = time.time()
                how, err = self._merge_file(part, out)
                if how:
                    secs = sum(d for _, d, _, _ in part)
                    mins = secs / 60
                    vid = None
                    if shorts_only:
                        self.store.count_video()
                    else:
                        vid = self.store.add_video(out, u, self.nickname(u), day, s[0][0], secs, live_title)
                    self.log(f"✓ Gộp {out.name} ({len(part)} đoạn, {how}, {mins:.1f}p, {time.time() - t0:.0f}s)")
                    for f, *_ in part:
                        for x in (f, f[:-4] + ".jpg"):
                            if os.path.exists(x):
                                os.remove(x)
                    self.job_queue.put((out, day, vid))
                    merged_count += 1
                else:
                    self.log(f"✗ Gộp lỗi {u}: {err}")
                    (self.raw_dir / "failed").mkdir(exist_ok=True)
                    for f, *_ in part:
                        if os.path.exists(f):
                            shutil.move(f, str(self.raw_dir / "failed" / os.path.basename(f)))
        return merged_count

    def _worker_loop(self):
        while not self.stop_event.is_set():
            try:
                mp4_path, day, vid = self.job_queue.get(timeout=2)
            except queue.Empty:
                continue
            try:
                if self.settings.get("auto_cut_shorts", True) and mp4_path.exists():
                    clip_sec = int(self.settings["clip_sec"])
                    max_clips = int(self.settings["max_clips"])
                    min_vid = float(self.settings["min_video_min"])
                    dw = float(self.settings["dance_weight"])
                    _, dur, has_audio = rv.media_info(str(mp4_path))
                    if dur >= max(min_vid * 60, clip_sec):
                        picks = rv.find_highlights(str(mp4_path), clip_sec=clip_sec, max_clips=max_clips, dance_weight=dw)
                        for idx, (st, tag) in enumerate(picks, 1):
                            short_out = self.shorts_dir / f"{mp4_path.stem}_clip{idx}.mp4"
                            t0 = time.time()
                            ok, err = self._cut_short(mp4_path, st, clip_sec, short_out, has_audio)
                            if ok:
                                self.log(f"✂ Clip {idx}/{len(picks)} [{tag}] (@{int(st // 60):02d}:{int(st % 60):02d}) -> {short_out.name} ({time.time() - t0:.0f}s)")
                                self.upload_file(short_out, day, subdir="shorts")
                            else:
                                self.log(f"✗ Lỗi cắt clip {idx}: {err}")
                if vid is None:  # chế độ chỉ giữ clip ngắn
                    mp4_path.unlink(missing_ok=True)
            except Exception as e:
                self.log(f"⚠ Lỗi luồng nền ({mp4_path.name}): {e!r}")
            finally:
                # Đang tắt dịch vụ thì để nguyên, lần khởi động sau cắt lại
                if vid is not None and not self.stop_event.is_set():
                    self.store.finish_clips(vid)
                self.job_queue.task_done()

    def _monitor_loop(self):
        while not self.stop_event.is_set():
            self.ensure_srec()
            try:
                self.merge_ready(final=False)
            except Exception as e:
                self.log(f"[gộp] lỗi: {e!r}")
            for _ in range(self.check_every):
                if self.stop_event.is_set():
                    break
                time.sleep(1)

    # ---------- System & OneDrive Info ----------
    def system_stats(self) -> dict:
        disk = shutil.disk_usage(self.work_dir)
        ram_total = ram_used = 0.0
        if os.path.exists("/proc/meminfo"):
            info = {}
            for line in Path("/proc/meminfo").read_text().splitlines():
                parts = line.split()
                if len(parts) >= 2:
                    info[parts[0].rstrip(":")] = int(parts[1])
            tot = info.get("MemTotal", 0)
            avail = info.get("MemAvailable", info.get("MemFree", 0))
            ram_total = round(tot / 1024 / 1024, 2)
            ram_used = round((tot - avail) / 1024 / 1024, 2)
        load = round(os.getloadavg()[0], 2) if hasattr(os, "getloadavg") else 0.0
        now = time.time()
        if now - self._od_cache[0] > 60:
            od = self._fetch_onedrive_about()
            self._od_cache = (now, od)
        s_list = self.list_streamers_view()
        return {
            "srec_healthy": rv.healthy(self.srec_port),
            "live_count": sum(1 for s in s_list if s["state"] == "LIVE"),
            "enabled_count": sum(1 for s in s_list if s["enabled"]),
            "total_streamers": len(s_list),
            "raw_flv_count": len(glob.glob(str(self.raw_dir / "*.flv"))),
            "queue_size": self.job_queue.qsize(),
            "today": self.day_status(),
            "ram_used_gb": ram_used,
            "ram_total_gb": ram_total,
            "cpu_load": load,
            "disk_free_gb": round(disk.free / 1e9, 2),
            "disk_total_gb": round(disk.total / 1e9, 2),
            "onedrive": self._od_cache[1],
            "server_time": datetime.datetime.now(VN).strftime("%d/%m/%Y %H:%M:%S"),
        }

    def _fetch_onedrive_about(self) -> dict:
        remote = (self.settings.get("remote") or "").split(":")[0]
        if not remote or not shutil.which("rclone"):
            return {}
        p = subprocess.run(self._rclone_base() + ["about", f"{remote}:", "--json"], capture_output=True, text=True, timeout=15)
        if p.returncode != 0:
            return {}
        try:
            d = json.loads(p.stdout)
            return {
                "total_gb": round((d.get("total") or 0) / 1e9, 1),
                "used_gb": round((d.get("used") or 0) / 1e9, 1),
                "free_gb": round((d.get("free") or 0) / 1e9, 1),
            }
        except Exception:
            return {}

    def list_onedrive_days(self) -> list[str]:
        remote = (self.settings.get("remote") or "").strip().rstrip("/")
        if not remote or not shutil.which("rclone"):
            return []
        p = subprocess.run(self._rclone_base() + ["lsjson", remote, "--dirs-only"], capture_output=True, text=True, timeout=20)
        if p.returncode != 0:
            return []
        try:
            return sorted([x["Name"] for x in json.loads(p.stdout) if x.get("IsDir")], reverse=True)
        except Exception:
            return []

    def list_onedrive_files(self, day: str, subdir: str = "") -> list[dict]:
        if not re.fullmatch(r"[A-Za-z0-9._-]+", day) or subdir not in ("", "shorts"):
            raise HTTPException(400, "Đường dẫn không hợp lệ")
        remote = (self.settings.get("remote") or "").strip().rstrip("/")
        if not remote or not shutil.which("rclone"):
            return []
        target = f"{remote}/{day}" + (f"/{subdir}" if subdir else "")
        p = subprocess.run(self._rclone_base() + ["lsjson", target, "--files-only"], capture_output=True, text=True, timeout=20)
        if p.returncode != 0:
            return []
        try:
            items = json.loads(p.stdout)
            items.sort(key=lambda x: x.get("ModTime", ""), reverse=True)
            return [{"name": x["Name"], "size_mb": round((x.get("Size") or 0) / 1e6, 2), "mod_time": x.get("ModTime", "")} for x in items]
        except Exception:
            return []


# ---------- FastAPI App & Auth ----------
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "admin123")
SESSION_SECRET = os.environ.get("SESSION_SECRET") or secrets.token_hex(32)
COOKIE_NAME = "bigo_dash_session"

mgr = Manager()


def _make_token() -> str:
    msg = f"admin:{ADMIN_PASSWORD}".encode()
    return hmac.new(SESSION_SECRET.encode(), msg, hashlib.sha256).hexdigest()


def require_auth(request: Request):
    tok = request.cookies.get(COOKIE_NAME)
    if not tok or not hmac.compare_digest(tok, _make_token()):
        raise HTTPException(status_code=401, detail="Chưa đăng nhập")


@asynccontextmanager
async def lifespan(_app: FastAPI):
    mgr.start()
    try:
        yield
    finally:
        mgr.stop()


app = FastAPI(title="Bigo Live VPS Dashboard", lifespan=lifespan)


class LoginReq(BaseModel):
    password: str


Priority = Literal["VIP", "HIGH", "NORMAL"]


class AddStreamersReq(BaseModel):
    usernames: str
    priority: Priority = "HIGH"
    note: str = ""


class UpdateStreamerReq(BaseModel):
    enabled: bool | None = None
    priority: Priority | None = None
    note: str | None = None


class ApproveReq(BaseModel):
    title: str
    description: str = ""
    tags: list[str] = []


class PushKeys(BaseModel):
    p256dh: str
    auth: str


class PushSubscribeReq(BaseModel):
    endpoint: str
    keys: PushKeys


class PushUnsubscribeReq(BaseModel):
    endpoint: str


class SettingsReq(BaseModel):
    auto_cut_shorts: bool | None = None
    shorts_only: bool | None = None
    clip_sec: int | None = None
    max_clips: int | None = None
    min_video_min: float | None = None
    dance_weight: float | None = None
    session_end_min: int | None = None
    gap_sec: int | None = None
    min_free_gb: float | None = None
    max_concurrent: int | None = None
    remote: str | None = None


@app.get("/", response_class=HTMLResponse)
def index():
    return HTMLResponse((STATIC_DIR / "index.html").read_text(encoding="utf-8"), headers={"Cache-Control": "no-cache"})


# File của PWA, không cần đăng nhập (danh sách cố định, không phục vụ file nào khác)
PWA_FILES = {
    "/manifest.webmanifest": ("manifest.webmanifest", "application/manifest+json"),
    "/offline.html": ("offline.html", "text/html"),
    "/icons/icon-180.png": ("icons/icon-180.png", "image/png"),
    "/icons/icon-192.png": ("icons/icon-192.png", "image/png"),
    "/icons/icon-512.png": ("icons/icon-512.png", "image/png"),
    "/apple-touch-icon.png": ("icons/icon-180.png", "image/png"),
}


def _pwa_route(file: str, media_type: str):
    return lambda: FileResponse(STATIC_DIR / file, media_type=media_type, headers={"Cache-Control": "no-cache"})


for _url, (_file, _type) in PWA_FILES.items():
    app.add_api_route(_url, _pwa_route(_file, _type), methods=["GET"], include_in_schema=False)


@app.get("/sw.js", include_in_schema=False)
def service_worker():
    h = hashlib.sha256()
    for f in sorted(p for p in STATIC_DIR.rglob("*") if p.is_file()):
        h.update(f.read_bytes())
    js = (STATIC_DIR / "sw.js").read_text(encoding="utf-8").replace("__VERSION__", h.hexdigest()[:12])
    return Response(js, media_type="text/javascript", headers={"Cache-Control": "no-cache"})


@app.post("/api/login")
def login(req: LoginReq, response: Response):
    if not hmac.compare_digest(req.password, ADMIN_PASSWORD):
        raise HTTPException(401, "Sai mật khẩu")
    response.set_cookie(COOKIE_NAME, _make_token(), httponly=True, secure=True, samesite="lax", max_age=86400 * 14)
    return {"ok": True}


@app.post("/api/logout")
def logout(response: Response):
    response.delete_cookie(COOKIE_NAME, httponly=True, secure=True, samesite="lax")
    return {"ok": True}


@app.get("/api/me")
def me(request: Request):
    tok = request.cookies.get(COOKIE_NAME)
    ok = bool(tok and hmac.compare_digest(tok, _make_token()))
    return {"authenticated": ok, "default_pw": ADMIN_PASSWORD == "admin123"}


@app.get("/api/status", dependencies=[Depends(require_auth)])
def get_status():
    return mgr.system_stats()


@app.get("/api/push/key", dependencies=[Depends(require_auth)])
def api_push_key():
    return {"public_key": mgr.push.vapid()["public_key"]}


@app.post("/api/push/subscribe", dependencies=[Depends(require_auth)])
def api_push_subscribe(req: PushSubscribeReq):
    try:
        mgr.push.store.subscribe(req.endpoint, req.keys.p256dh, req.keys.auth)
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {"ok": True}


@app.post("/api/push/unsubscribe", dependencies=[Depends(require_auth)])
def api_push_unsubscribe(req: PushUnsubscribeReq):
    mgr.push.store.unsubscribe(req.endpoint)
    return {"ok": True}


@app.post("/api/push/test", dependencies=[Depends(require_auth)])
def api_push_test():
    sent, total = mgr.push.deliver("🔔 Gửi thử", "Thông báo của Bigo Recorder đang hoạt động.", "overview", "test")
    return {"sent": sent, "total": total}


@app.get("/api/bandwidth", dependencies=[Depends(require_auth)])
def api_bandwidth():
    return mgr.bandwidth.summary()


@app.post("/api/srec/restart", dependencies=[Depends(require_auth)])
def api_restart_srec():
    ok = mgr.restart_srec()
    return {"ok": ok}


@app.post("/api/merge-now", dependencies=[Depends(require_auth)])
def api_merge_now():
    n = mgr.merge_ready(final=False)
    return {"merged": n}


@app.get("/api/streamers", dependencies=[Depends(require_auth)])
def api_list_streamers():
    return {"items": mgr.list_streamers_view()}


@app.post("/api/streamers", dependencies=[Depends(require_auth)])
def api_add_streamers(req: AddStreamersReq):
    added = mgr.add_streamers(req.usernames, priority=req.priority, note=req.note)
    return {"added": added, "count": len(added)}


@app.patch("/api/streamers/{bigo_id}", dependencies=[Depends(require_auth)])
def api_update_streamer(bigo_id: str, req: UpdateStreamerReq):
    mgr.update_streamer(bigo_id, enabled=req.enabled, priority=req.priority, note=req.note)
    return {"ok": True}


@app.delete("/api/streamers/{bigo_id}", dependencies=[Depends(require_auth)])
def api_delete_streamer(bigo_id: str):
    mgr.delete_streamer(bigo_id)
    return {"ok": True}


@app.get("/api/settings", dependencies=[Depends(require_auth)])
def api_get_settings():
    return mgr.settings


@app.put("/api/settings", dependencies=[Depends(require_auth)])
def api_put_settings(req: SettingsReq):
    patch = req.model_dump(exclude_none=True)
    mgr.settings.update(patch)
    mgr._save_json(mgr.settings_file, mgr.settings)
    if "max_concurrent" in patch or "min_free_gb" in patch:
        try:
            mgr.apply_limits()
        except Exception:
            pass
    mgr.log(f"Đã lưu cấu hình: {patch}")
    return mgr.settings


def _review_action(fn):
    try:
        v = fn()
    except KeyError:
        raise HTTPException(404, "Không tìm thấy video")
    except ValueError as e:
        raise HTTPException(400, str(e))
    except rs.InvalidTransition as e:
        raise HTTPException(409, str(e))
    return _review_view(v)


def _review_view(v: dict) -> dict:
    keys = ("id", "streamer", "nickname", "started_at", "created_at", "duration", "size", "status",
            "title", "description", "tags", "progress", "error", "retry_at", "youtube_url")
    return {k: v[k] for k in keys}  # không trả upload_uri ra ngoài


@app.get("/api/review", dependencies=[Depends(require_auth)])
def api_review_list():
    return {
        "items": [_review_view(v) for v in mgr.store.list_videos()],
        "youtube_ready": yt.configured(), "privacy": yt.privacy_status(),
    }


@app.get("/api/review/{vid}/video", dependencies=[Depends(require_auth)])
def api_review_video(vid: int):
    v = mgr.store.get(vid)
    if not v or v["status"] in (rs.PUBLISHED, rs.REJECTED) or not mgr.store.path(v).is_file():
        raise HTTPException(404, "Không tìm thấy video")
    # FileResponse hỗ trợ HTTP Range và đọc file theo từng khối nhỏ
    return FileResponse(mgr.store.path(v), media_type="video/mp4", headers={"Cache-Control": "private, no-store"})


@app.post("/api/review/{vid}/approve", dependencies=[Depends(require_auth)])
def api_review_approve(vid: int, req: ApproveReq):
    if not yt.configured():
        raise HTTPException(409, "Chưa cấu hình YouTube: thiếu client_secret.json hoặc token.json trong thư mục secrets")
    v = _review_action(lambda: mgr.store.approve(vid, req.title, req.description, req.tags))
    mgr.log(f"👍 Đã duyệt: {v['title']}")
    return v


@app.post("/api/review/{vid}/reject", dependencies=[Depends(require_auth)])
def api_review_reject(vid: int):
    v = _review_action(lambda: mgr.store.reject(vid))
    mgr.log(f"👎 Đã từ chối và xoá: {v['title']}")
    return v


@app.get("/api/logs", dependencies=[Depends(require_auth)])
def api_logs():
    with mgr.lock:
        return {"lines": list(mgr.logs)}


@app.get("/api/onedrive/days", dependencies=[Depends(require_auth)])
def api_od_days():
    return {"days": mgr.list_onedrive_days()}


@app.get("/api/onedrive/files", dependencies=[Depends(require_auth)])
def api_od_files(day: str, subdir: str = ""):
    return {"files": mgr.list_onedrive_files(day, subdir)}


@app.get("/api/onedrive/download", dependencies=[Depends(require_auth)])
def api_od_download(day: str, name: str, subdir: str = ""):
    if not re.fullmatch(r"[A-Za-z0-9._-]+", day) or subdir not in ("", "shorts") or "/" in name or "\\" in name or ".." in name:
        raise HTTPException(400, "Tên file không hợp lệ")
    remote = (mgr.settings.get("remote") or "").strip().rstrip("/")
    src = f"{remote}/{day}" + (f"/{subdir}" if subdir else "") + f"/{name}"
    cmd = mgr._rclone_base() + ["cat", src]
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)

    def gen():
        try:
            while True:
                chunk = p.stdout.read(256 * 1024)
                if not chunk:
                    break
                yield chunk
        finally:
            p.stdout.close()
            p.wait()

    return StreamingResponse(
        gen(),
        media_type="video/mp4",
        headers={"Content-Disposition": f'attachment; filename="{name}"'},
    )


@app.delete("/api/onedrive/file", dependencies=[Depends(require_auth)])
def api_od_delete(day: str, name: str, subdir: str = ""):
    if not re.fullmatch(r"[A-Za-z0-9._-]+", day) or subdir not in ("", "shorts") or "/" in name or "\\" in name or ".." in name:
        raise HTTPException(400, "Tên file không hợp lệ")
    remote = (mgr.settings.get("remote") or "").strip().rstrip("/")
    src = f"{remote}/{day}" + (f"/{subdir}" if subdir else "") + f"/{name}"
    p = subprocess.run(mgr._rclone_base() + ["deletefile", src], capture_output=True, text=True, timeout=20)
    if p.returncode != 0:
        raise HTTPException(500, p.stderr[-200:] or "Xóa file lỗi")
    mgr.log(f"🗑 Đã xóa trên OneDrive: {src}")
    return {"ok": True}
