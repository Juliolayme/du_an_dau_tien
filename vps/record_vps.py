"""Ghi hình Bigo Live 24/7 siêu nhẹ cho VPS Linux (2 GB RAM) -> Gộp MP4 (vào hàng chờ duyệt) -> Cắt clip 9:16 (dance + sôi nổi) -> Đẩy clip lên OneDrive 1 TB (rclone).

Đặc điểm tối ưu cho VPS 2 GB RAM:
- Không dùng PyTorch / Playwright (~150-300 MB RAM tổng cộng).
- Tự nạp lại `usernames.txt` mỗi khi file thay đổi (thêm/bớt ID không cần khởi động lại dịch vụ).
- Tự khởi động lại `rust-srec` nếu bị dừng đột ngột.
- Gộp phiên đã kết thúc thành `<nickname> - <tiêu đề> - <ngày giờ VN>.mp4`.
- Luồng nền song song: cắt clip ngắn 9:16 (720x1280 nền mờ blur, bắt khúc dance + âm thanh sôi nổi) và dùng `rclone move` đẩy clip lên `onedrive:bigo_records/<YYYY-MM-DD>/shorts/`.
- Video full giữ lại ở `review/` chờ duyệt trên Web Dashboard; giới hạn mỗi ngày theo MAX_VIDEOS_PER_DAY / MAX_GB_PER_DAY.
"""
import argparse
import array
import datetime
import json
import math
import os
import queue
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from zoneinfo import ZoneInfo

import requests

sys.path.insert(0, str(Path(__file__).resolve().parent))
import review_store as rs  # noqa: E402

VN = ZoneInfo("Asia/Ho_Chi_Minh")
SEG = re.compile(r"(.+?)-(\d{8}-\d{6})-(.*)\.(?:flv|ts)$", re.S | re.I)
STOP_REQUESTED = False


def _on_signal(signum, _frame):
    global STOP_REQUESTED
    STOP_REQUESTED = True
    print(f"\n[VPS] Nhận tín hiệu dừng ({signum}), đang dừng an toàn...", flush=True)


def load_usernames(usernames_file: Path) -> list[str]:
    if not usernames_file.exists():
        return []
    seen, out = set(), []
    for line in usernames_file.read_text(encoding="utf-8").splitlines():
        u = line.strip()
        if not u or u.startswith("#"):
            continue
        if not re.fullmatch(r"[A-Za-z0-9._-]+", u):
            print(f"[usernames] bỏ qua ID không hợp lệ: {u!r}", flush=True)
            continue
        k = u.lower()
        if k not in seen:
            seen.add(k)
            out.append(u)
    return out


def clean_name(s: str | None, n: int = 80) -> str:
    s = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', " ", s or "")
    s = re.sub(r"\s+", " ", s).strip(" .")
    return s[:n].strip(" .") or "khong tieu de"


class Interrupted(Exception):
    """ffmpeg bị tín hiệu dừng (dịch vụ đang tắt/khởi động lại): giữ nguyên file để lần sau làm lại."""


class FfmpegSlot:
    """Chỉ cho 1 ffmpeg chạy cùng lúc trong cả tiến trình.

    Việc ghép (urgent) được làm ngay: ffmpeg cắt clip/tìm đoạn hay đang chạy bị tạm dừng (SIGSTOP) rồi chạy tiếp.
    """

    def __init__(self):
        self.cond = threading.Condition()
        self.urgent: tuple[str, float] | None = None  # (tên việc, thời điểm bắt đầu)
        self.normal: tuple[str, float] | None = None
        self.urgent_waiting = 0
        self.normal_thread = self.proc = None

    @property
    def job(self) -> tuple[str, float] | None:
        return self.urgent or self.normal

    def _signal(self, sig):
        if self.proc:
            self.proc.send_signal(sig)

    @contextmanager
    def run(self, label: str, urgent: bool = False):
        with self.cond:
            if urgent:
                self.urgent_waiting += 1
                try:
                    self.cond.wait_for(lambda: not self.urgent)
                finally:
                    self.urgent_waiting -= 1
                self.urgent = (label, time.time())
                self._signal(signal.SIGSTOP)
            else:
                self.cond.wait_for(lambda: not self.job and not self.urgent_waiting)
                self.normal, self.normal_thread = (label, time.time()), threading.get_ident()
        try:
            yield
        finally:
            with self.cond:
                if urgent:
                    self.urgent = None
                    self._signal(signal.SIGCONT)
                else:
                    self.normal = self.normal_thread = self.proc = None
                self.cond.notify_all()

    def popen(self, cmd: list[str], **kw) -> subprocess.Popen:
        with self.cond:
            if self.normal_thread != threading.get_ident():
                return subprocess.Popen(cmd, **kw)
            self.cond.wait_for(lambda: not self.urgent)
            self.proc = subprocess.Popen(cmd, **kw)
            return self.proc


FFMPEG = FfmpegSlot()
# Việc nặng CPU nhường cho phần ghi hình đang chạy
LOW_PRIO = [*(["nice", "-n", "19"] if shutil.which("nice") else []),
            *(["ionice", "-c", "2", "-n", "7"] if shutil.which("ionice") else [])]
X264 = ["-c:v", "libx264", "-preset", "ultrafast", "-crf", "23", "-pix_fmt", "yuv420p", "-threads", "1"]


def _run_ffmpeg(args: list[str], low: bool) -> tuple[bool, str]:
    p = FFMPEG.popen([*(LOW_PRIO if low else []), "ffmpeg", "-nostdin", "-v", "error", "-y", *args],
                     stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True, errors="replace")
    err = p.communicate()[1]
    if p.returncode in (255, -signal.SIGTERM, -signal.SIGINT):
        raise Interrupted()
    return p.returncode == 0, err[-400:]


def segment_info(f: str) -> dict | None:
    """Thông tin 1 đoạn .flv; key giống nhau thì ghép "-c copy" được. None = đoạn hỏng/rỗng.

    fps không nằm trong key: MP4 cho phép fps thay đổi giữa chừng nên khác fps vẫn ghép copy được.
    """
    p = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries",
         "stream=codec_type,codec_name,width,height,sample_rate,channels:format=duration", "-of", "json", f],
        capture_output=True, text=True,
    )
    try:
        j = json.loads(p.stdout)
        ss = [x for x in j["streams"] if x.get("codec_type") in ("video", "audio")]
        v = next(x for x in ss if x["codec_type"] == "video")
        dur = float(j["format"].get("duration") or 0)
        if dur < 1 or not v.get("width"):
            return None
        # Thứ tự luồng cũng phải giống vì concat demuxer ghép theo số thứ tự
        # .flv và .ts khác mốc thời gian, nối chung sẽ sai thời lượng nên tách nhóm
        key = (os.path.splitext(f)[1].lower(), *((x["codec_name"], x.get("width"), x.get("height"), x.get("sample_rate"), x.get("channels")) for x in ss))
        return {"file": f, "dur": dur, "key": key, "codec": v["codec_name"], "res": f'{v["width"]}x{v["height"]}'}
    except (ValueError, KeyError, StopIteration):
        return None


def group_segments(segs: list[dict]) -> list[list[dict]]:
    """Chia các đoạn theo độ phân giải/codec, giữ thứ tự thời gian trong nhóm; nhóm dài nhất đứng đầu."""
    groups: dict[tuple, list[dict]] = {}
    for x in segs:
        groups.setdefault(x["key"], []).append(x)
    return sorted(groups.values(), key=lambda g: -sum(x["dur"] for x in g))


def merge_group(group: list[dict], out: Path, tmp_dir: Path, name: str) -> tuple[str | None, str]:
    """Ghép các đoạn cùng định dạng bằng "-c copy"; chỉ encode lại nếu copy lỗi."""
    tmp, lst = tmp_dir / "merging.mp4", tmp_dir / "list.txt"
    lst.write_text("".join("file '" + os.path.abspath(x["file"]).replace("'", "'\\''") + "'\n" for x in group), encoding="utf-8")
    src = ["-f", "concat", "-safe", "0", "-i", str(lst)]
    label = f"{name} ({len(group)} đoạn)"
    try:
        with FFMPEG.run(f"Ghép {label}", urgent=True):
            ok, err = _run_ffmpeg([
                *src, "-c", "copy", *(["-tag:v", "hvc1"] if group[0]["codec"] == "hevc" else []),
                "-movflags", "+faststart", str(tmp)], low=False)
        how = "giữ nguyên"
        if not ok:
            how = "encode lại"
            with FFMPEG.run(f"Encode lại {label}", urgent=True):
                ok, err = _run_ffmpeg([
                    "-threads", "1", *src, *X264, "-c:a", "aac", "-b:a", "128k",
                    "-movflags", "+faststart", str(tmp)], low=True)
        if not ok:
            return None, err
        shutil.move(str(tmp), str(out))
        return how, ""
    finally:
        tmp.unlink(missing_ok=True)


def cut_short_9_16(src: Path, start_sec: float, clip_sec: int, out_path: Path, has_audio: bool, tmp_dir: Path) -> tuple[bool, str]:
    tmp = tmp_dir / "short.mp4"
    vf = (
        "[0:v]split=2[bg][fg];"
        # Làm mờ ở cỡ nhỏ rồi phóng to: nhìn như nhau mà nhẹ CPU hơn nhiều
        "[bg]scale=180:320:force_original_aspect_ratio=increase,crop=180:320,boxblur=5:5,scale=720:1280[bg2];"
        "[fg]scale=720:1280:force_original_aspect_ratio=decrease[fg2];"
        "[bg2][fg2]overlay=(W-w)/2:(H-h)/2,fps=30,format=yuv420p[v]"
    )
    try:
        with FFMPEG.run(f"Cắt {out_path.name}"):
            ok, err = _run_ffmpeg([
                "-filter_complex_threads", "1", "-threads", "1", "-ss", str(start_sec), "-i", str(src), "-t", str(clip_sec),
                "-filter_complex", vf, "-map", "[v]",
                *(["-map", "0:a:0?", "-c:a", "aac", "-b:a", "128k", "-ar", "44100", "-ac", "2"] if has_audio else ["-an"]),
                *X264, "-movflags", "+faststart", str(tmp)], low=True)
        if ok:
            shutil.move(str(tmp), str(out_path))
        return ok, err
    finally:
        tmp.unlink(missing_ok=True)


def waiting_flv(sessions: dict, quiet_min: float) -> tuple[int, int]:
    """(số file .flv, số phiên) đã live xong và đang chờ ghép."""
    files = n = 0
    for ss in sessions.values():
        for s in ss:
            try:
                last = max(os.path.getmtime(f) for _, f, _ in s)
            except FileNotFoundError:
                continue
            if time.time() - last >= quiet_min * 60:
                files, n = files + len(s), n + 1
    return files, n


_no_space_logged: set[str] = set()  # chỉ báo thiếu chỗ 1 lần cho mỗi phiên


def merge_session(session, u: str, nick: str, raw_dir: Path, out_dir: Path, tmp_dir: Path, store, shorts_only: bool,
                  log, on_done) -> bool:
    """Ghép 1 phiên live thành 1 MP4, hoặc mỗi độ phân giải 1 MP4. on_done(out, day, vid) cho từng file xong.

    Trả về False nếu chưa ghép được gì; Interrupted được ném ra ngoài và file .flv còn nguyên.
    """
    failed, segs = raw_dir / "failed", []

    def to_failed(f: str):
        failed.mkdir(exist_ok=True)
        if os.path.exists(f):
            shutil.move(f, str(failed / os.path.basename(f)))

    # MP4 mới nằm cạnh .flv cũ cho tới khi ghép xong cả phiên. Thiếu chỗ thì để lại hàng đợi, đừng để ffmpeg lỗi giữa chừng
    need = sum(os.path.getsize(f) for _, f, _ in session) * 1.02 + 3e8
    if shutil.disk_usage(tmp_dir).free < need:
        if session[0][1] not in _no_space_logged:
            _no_space_logged.add(session[0][1])
            log(f"⏳ Chưa ghép phiên của {u}: cần trống {need / 1e9:.1f} GB. Hãy duyệt/từ chối bớt video.")
        return False
    _no_space_logged.discard(session[0][1])

    for _, f, _ in session:
        x = segment_info(f)
        if x:
            segs.append(x)
            continue
        log(f"Bỏ đoạn hỏng/rỗng: {os.path.basename(f)}")
        if os.path.getsize(f) < 1e6:
            os.remove(f)
        else:
            to_failed(f)
    if not segs:
        return False
    groups = group_segments(segs)
    started = session[0][0]
    live_title = next((t for *_, t in session if t.strip()), "")
    local = started.astimezone(VN)
    base = f"{nick} - {clean_name(live_title)} - {local:%d-%m-%Y %Hh%M}"
    # Ghép hết các nhóm rồi mới lưu và xoá .flv: nếu dịch vụ dừng giữa chừng thì cả phiên còn nguyên để ghép lại
    ready = []
    for n, g in enumerate(groups):
        name = base if len(groups) == 1 else f"{base} [{g[0]['res']}]"
        t0, part = time.time(), tmp_dir / f"part{n}.mp4"
        try:
            how, err = merge_group(g, part, tmp_dir, name)
        except Interrupted:
            for x in tmp_dir.glob("part*.mp4"):
                x.unlink()
            raise
        if how:
            ready.append((g, part, name, how, time.time() - t0))
            continue
        log(f"✗ Gộp lỗi {u}: {err}")
        for x in g:
            to_failed(x["file"])
    for n, (g, part, name, how, took) in enumerate(ready, 1):
        out, i = out_dir / f"{name}.mp4", 2
        while out.exists():
            out, i = out_dir / f"{name} ({i}).mp4", i + 1
        shutil.move(str(part), str(out))
        secs, vid = sum(x["dur"] for x in g), None
        if not shorts_only:
            vid = store.add_video(out, u, nick, f"{local:%Y-%m-%d}", started, secs, live_title, part=n)
        elif n == 1:
            store.count_video()
        for x in g:
            for f in (x["file"], os.path.splitext(x["file"])[0] + ".jpg"):
                if os.path.exists(f):
                    os.remove(f)
        log(f"✓ Gộp {out.name} ({len(g)} đoạn, {how}, {secs / 60:.1f}p, {took:.0f}s)")
        on_done(out, f"{local:%Y-%m-%d}", vid)
    return bool(ready)


def media_info(f: str) -> tuple[str, float, bool]:
    p = subprocess.run(
        [
            "ffprobe", "-v", "error",
            "-show_entries", "stream=codec_type,codec_name,width,height:format=duration",
            "-of", "json", f,
        ],
        capture_output=True, text=True,
    )
    try:
        j = json.loads(p.stdout)
        ss = j.get("streams", [])
        v = next(s for s in ss if s.get("codec_type") == "video")
        return (
            f'{v["codec_name"]} {v["width"]}x{v["height"]}',
            float(j["format"].get("duration") or 0),
            any(s.get("codec_type") == "audio" for s in ss),
        )
    except (ValueError, KeyError, StopIteration):
        return "?", 0.0, False


def _norm_series(vals: list[float]) -> list[float]:
    if not vals:
        return []
    s = sorted(vals)
    p95 = s[min(len(s) - 1, int(len(s) * 0.95))]
    if p95 <= 1e-6:
        return [0.0] * len(vals)
    return [min(1.0, v / p95) for v in vals]


def _audio_rms_per_sec(mp4_path: str) -> list[float]:
    rms = []
    p = FFMPEG.popen(
        [*LOW_PRIO, "ffmpeg", "-nostdin", "-v", "error", "-threads", "1", "-i", mp4_path, "-vn", "-ac", "1", "-ar", "8000", "-f", "s16le", "pipe:1"],
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
    )
    chunk_bytes = 8000 * 2
    try:
        while True:
            buf = p.stdout.read(chunk_bytes)
            if len(buf) < chunk_bytes:
                break
            samples = array.array("h")
            samples.frombytes(buf)
            rms.append(math.sqrt(sum(x * x for x in samples) / len(samples)))
    finally:
        p.stdout.close()
        p.wait()
    return rms


def _motion_per_sec(mp4_path: str) -> list[float]:
    motion = []
    p = FFMPEG.popen(
        [*LOW_PRIO, "ffmpeg", "-nostdin", "-v", "error", "-threads", "1", "-i", mp4_path, "-an", "-vf", "fps=1,scale=64:64,format=gray", "-f", "rawvideo", "pipe:1"],
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
    )
    frame_bytes = 64 * 64
    prev = None
    try:
        while True:
            buf = p.stdout.read(frame_bytes)
            if len(buf) < frame_bytes:
                break
            if prev is None:
                motion.append(0.0)
            else:
                motion.append(sum(abs(a - b) for a, b in zip(buf, prev)) / frame_bytes)
            prev = buf
    finally:
        p.stdout.close()
        p.wait()
    return motion


def find_highlights(mp4_path: str, clip_sec: int = 45, max_clips: int = 3, dance_weight: float = 0.6) -> list[tuple[float, str]]:
    _, dur, has_audio = media_info(mp4_path)
    if dur < clip_sec:
        return []
    rms = _audio_rms_per_sec(mp4_path) if has_audio else []
    mot = _motion_per_sec(mp4_path)
    n = max(len(rms), len(mot))
    if n < clip_sec:
        step = max(clip_sec, (dur - clip_sec) / max(max_clips, 1))
        return [(round(min(dur - clip_sec, i * step), 1), "đều") for i in range(max_clips) if i * step + clip_sec <= dur]

    rms = rms + [0.0] * (n - len(rms))
    mot = mot + [0.0] * (n - len(mot))
    na = _norm_series(rms)
    mot_s = [sorted(mot[max(0, i - 1):min(n, i + 2)])[len(mot[max(0, i - 1):min(n, i + 2)]) // 2] for i in range(n)]
    nm = _norm_series(mot_s)
    w = max(0.0, min(1.0, dance_weight))

    sec_score, active = [], []
    for a, m, raw_a in zip(na, nm, rms):
        dance_bonus = 0.25 if (m >= 0.45 and (a >= 0.25 or not has_audio)) else 0.0
        sec_score.append((1.0 - w) * a + w * m + dance_bonus)
        active.append(1 if (m >= 0.25 or raw_a >= 250) else 0)

    ps_s, ps_n, ps_m = [0.0], [0], [0.0]
    for sc, act, m in zip(sec_score, active, nm):
        ps_s.append(ps_s[-1] + sc)
        ps_n.append(ps_n[-1] + act)
        ps_m.append(ps_m[-1] + m)

    start_min = 10 if n > clip_sec + 20 else 0
    scored = []
    for s in range(start_min, n - clip_sec + 1):
        avg_s = (ps_s[s + clip_sec] - ps_s[s]) / clip_sec
        act_ratio = (ps_n[s + clip_sec] - ps_n[s]) / clip_sec
        avg_m = (ps_m[s + clip_sec] - ps_m[s]) / clip_sec
        tag = "dance" if avg_m >= 0.45 else "sôi nổi"
        scored.append((avg_s * (0.2 + act_ratio), s, tag))
    scored.sort(reverse=True)

    picked = []
    for _, s, tag in scored:
        if all(abs(s - prev_s) >= clip_sec for prev_s, _ in picked):
            picked.append((s, tag))
            if len(picked) >= max_clips:
                break
    return sorted(picked)


class VPSPipeline:
    def __init__(self, args):
        self.args = args
        self.work_dir = Path(args.work_dir)
        self.raw_dir = self.work_dir / "raw"
        self.merged_dir = self.work_dir / "merged"
        self.shorts_dir = self.work_dir / "shorts"
        self.tmp_dir = self.work_dir / "tmp"  # cùng ổ với review/ để đổi chỗ file tức thì
        shutil.rmtree(self.tmp_dir, ignore_errors=True)
        self.disk = rs.DiskGuard()
        for d in (self.raw_dir, self.merged_dir, self.shorts_dir, self.tmp_dir):
            d.mkdir(parents=True, exist_ok=True)

        self.nick_file = self.work_dir / "nicknames.json"
        self.nicks = json.loads(self.nick_file.read_text(encoding="utf-8")) if self.nick_file.exists() else {}
        self.store = rs.ReviewStore(self.work_dir)
        self.max_videos = int(rs.env_limit("MAX_VIDEOS_PER_DAY", 20))
        self.max_gb = rs.env_limit("MAX_GB_PER_DAY", 35)
        self.job_queue: queue.Queue[tuple[Path, str, int | None]] = queue.Queue()
        for v in self.store.recover():
            self.job_queue.put((self.store.path(v), v["day"], v["id"]))
        self.worker = threading.Thread(target=self._worker_loop, daemon=True)
        self.worker.start()

    def cleanup(self):
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def remember_nick(self, u: str, nick: str):
        if nick and self.nicks.get(u.lower()) != nick:
            self.nicks[u.lower()] = nick
            self.nick_file.write_text(json.dumps(self.nicks, ensure_ascii=False), encoding="utf-8")

    def nickname(self, u: str) -> str:
        if u.lower() not in self.nicks:
            try:
                r = requests.get(
                    "https://ta.bigo.tv/official_website/OUserCenter/getUserInfoStudio",
                    params={"bigoId": u}, headers={"User-Agent": "Mozilla/5.0"}, timeout=10,
                )
                self.remember_nick(u, ((r.json().get("data") or {}).get("nickname") or "").strip())
            except Exception:
                pass
        val = self.nicks.get(u.lower())
        return clean_name(val, 50) if val else u

    def sessions_by_user(self):
        segs = {}
        for f in rs.raw_segments(self.raw_dir):
            m = SEG.match(os.path.basename(f))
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
                if end is None or st.timestamp() - end > self.args.gap_sec:
                    ss.append([])
                ss[-1].append((st, f, title))
                end = max(end or 0, mtime)
            res[u] = ss
        return res

    def upload_file(self, local_path: Path, day: str, subdir: str = "") -> bool:
        if not self.args.remote or not local_path.exists():
            return False
        remote_dir = f"{self.args.remote.rstrip('/')}/{day}" + (f"/{subdir}" if subdir else "")
        cmd = [
            "rclone", "move", str(local_path), remote_dir,
            "--retries", "5", "--low-level-retries", "10", "--transfers", "2",
        ]
        if self.args.rclone_config:
            cmd += ["--config", self.args.rclone_config]
        p = subprocess.run(cmd, capture_output=True, text=True)
        if p.returncode == 0:
            print(f"    ☁ OneDrive: {remote_dir}/{local_path.name}", flush=True)
            return True
        print(f"    ⚠ lỗi rclone ({local_path.name}): {p.stderr[-250:]}", flush=True)
        return False

    def _worker_loop(self):
        while True:
            mp4_path, day, vid = self.job_queue.get()
            interrupted = False
            try:
                if not self.args.no_shorts and mp4_path.exists():
                    _, dur, has_audio = media_info(str(mp4_path))
                    if dur >= max(self.args.min_video_min * 60, self.args.clip_sec):
                        with FFMPEG.run(f"Tìm đoạn hay {mp4_path.name}"):
                            picks = find_highlights(
                                str(mp4_path),
                                clip_sec=self.args.clip_sec,
                                max_clips=self.args.max_clips,
                                dance_weight=self.args.dance_weight,
                            )
                        for idx, (st, tag) in enumerate(picks, 1):
                            short_out = self.shorts_dir / f"{mp4_path.stem}_clip{idx}.mp4"
                            t0 = time.time()
                            ok, err = cut_short_9_16(mp4_path, st, self.args.clip_sec, short_out, has_audio, self.tmp_dir)
                            if ok:
                                print(
                                    f"    ✂ clip {idx}/{len(picks)} [{tag}] (@{int(st // 60):02d}:{int(st % 60):02d}) -> {short_out.name} ({time.time() - t0:.0f}s)",
                                    flush=True,
                                )
                                self.upload_file(short_out, day, subdir="shorts")
                            else:
                                print(f"    ✗ lỗi cắt clip {idx}: {err}", flush=True)
                if vid is None:  # chế độ chỉ giữ clip ngắn
                    mp4_path.unlink(missing_ok=True)
            except Interrupted:
                interrupted = True
            except Exception as e:
                print(f"    ⚠ lỗi luồng nền ({mp4_path.name}): {e!r}", flush=True)
            finally:
                if vid is not None and not interrupted:
                    self.store.finish_clips(vid)
                self.job_queue.task_done()

    def hold_reason(self) -> tuple[str, int]:
        """(lý do ngừng bắt đầu phiên mới hoặc '', số luồng ghi tối đa hiện tại)."""
        self.store.track_downloads(self.raw_dir)
        videos, size = self.store.usage()
        sessions = self.sessions_by_user()
        n_open = sum(len(ss) for ss in sessions.values())
        cap = rs.concurrency_cap(self.args.max_concurrent, videos, n_open, len(recording_names(self.raw_dir)), self.max_videos)
        free = shutil.disk_usage(self.work_dir).free / 1e9
        paused = self.disk.update(free, waiting_flv(sessions, self.args.session_end_min)[0], self.args.min_free_gb)
        return rs.hold_reason(videos, n_open, size / 1e9, self.max_videos, self.max_gb, paused, free), cap

    def merge_ready(self, final: bool = False):
        now = time.time()
        self.store.track_downloads(self.raw_dir)
        for u, ss in sorted(self.sessions_by_user().items()):
            for s in ss:
                if not final and now - max(os.path.getmtime(f) for _, f, _ in s) < self.args.session_end_min * 60:
                    continue
                try:
                    merge_session(
                        s, u, self.nickname(u), self.raw_dir,
                        self.merged_dir if self.args.shorts_only else self.store.review_dir, self.tmp_dir, self.store,
                        self.args.shorts_only, lambda m: print(f"  {m}", flush=True),
                        lambda *job: self.job_queue.put(job))
                except Interrupted:
                    return


def api(method: str, path: str, port: int, **kw):
    r = requests.request(method, f"http://127.0.0.1:{port}/api{path}", timeout=15, **kw)
    r.raise_for_status()
    return r.json() if r.content else None


def healthy(port: int) -> bool:
    try:
        return requests.get(f"http://127.0.0.1:{port}/api/health", timeout=3).ok
    except requests.RequestException:
        return False


def streamers(port: int) -> list[dict]:
    items, offset = [], 0
    while True:
        page = api("GET", "/streamers", port, params={"limit": 100, "offset": offset})
        items += page["items"]
        offset += len(page["items"])
        if not page["items"] or offset >= page["total"]:
            return items


def recording_names(raw_dir: Path, within_sec: int = 120) -> set[str]:
    """ID (chữ thường) có file .flv vừa được ghi thêm, tức là phiên đang ghi."""
    out, now = set(), time.time()
    for f in map(Path, rs.raw_segments(raw_dir)):
        m = SEG.match(f.name)
        try:
            if m and now - f.stat().st_mtime < within_sec:
                out.add(m.group(1).lower())
        except FileNotFoundError:
            pass
    return out


VIP_TEMPLATE = "bigo-vps-vip"
VIP_CHECK_MS = 15000  # người thường: 60 giây


def vip_template_id(port: int) -> str:
    """Template rust-srec giúp dò live của VIP nhanh hơn (tạo nếu chưa có)."""
    for t in api("GET", "/templates", port, params={"limit": 100})["items"]:
        if t["name"] == VIP_TEMPLATE:
            return t["id"]
    return api("POST", "/templates", port, json={"name": VIP_TEMPLATE, "streamer_check_delay_ms": VIP_CHECK_MS})["id"]


def srec_priority(prio: str, has_vip: bool) -> str:
    """rust-srec luôn chừa 2 luồng riêng cho HIGH. Có VIP thì chỉ VIP là HIGH, để 2 luồng đó luôn trống chờ VIP."""
    if prio == "VIP":
        return "HIGH"
    return "NORMAL" if has_vip else prio


def sync_streamers(wanted: dict[str, tuple[bool, str]], port: int, hold: bool = False,
                   recording: set[str] = frozenset(), delete_missing: bool = False,
                   hold_normal: bool = False, cut: set[str] = frozenset()):
    """Đồng bộ {ID: (bật, ưu tiên)} sang rust-srec.

    hold: tắt các ID chưa ghi để không có phiên mới; ID trong `recording` để nguyên vì tắt là cắt ngang phiên.
    hold_normal: như hold nhưng chỉ với NORMAL. cut: ID bị cắt ngang để nhường chỗ cho VIP.
    VIP không bao giờ bị tắt bởi giới hạn.
    """
    want = {u.lower(): (u, *v) for u, v in wanted.items()}
    have = {s["name"].lower(): s for s in streamers(port)}
    has_vip = any(e and p == "VIP" for _, e, p in want.values())
    vip_tpl = None
    if has_vip:
        try:
            vip_tpl = vip_template_id(port)
        except (requests.RequestException, KeyError, TypeError) as e:
            print(f"[sync] ⚠ không tạo được template VIP, dò live theo nhịp thường: {e!r}", flush=True)
    for k, (u, enabled, level) in sorted(want.items()):
        s = have.get(k)
        vip, prio = level == "VIP", srec_priority(level, has_vip)
        held = hold or (hold_normal and level == "NORMAL")
        if not vip and (k in cut or (held and not (s and s["enabled"] and k in recording))):
            enabled = False
        body = {"enabled": enabled, "priority": prio}
        if vip and vip_tpl and (not s or s.get("template_id") != vip_tpl):
            body["template_id"] = vip_tpl
        elif not vip and s and s.get("template_id"):  # hết VIP; công cụ này chỉ gán template VIP
            body["template_id"] = None
        if s:
            if s["enabled"] != enabled or s.get("priority") != prio or "template_id" in body:
                api("PUT", f"/streamers/{s['id']}", port, json=body)
        else:
            api("POST", "/streamers", port, json={"name": u, "url": f"https://www.bigo.tv/{u}", **body})
            print(f"[sync] + thêm {u}", flush=True)
    for k, s in have.items():
        if k in want:
            continue
        if delete_missing:
            try:
                api("DELETE", f"/streamers/{s['id']}", port)
                continue
            except requests.RequestException:
                pass
        if s["enabled"]:
            api("PUT", f"/streamers/{s['id']}", port, json={"enabled": False})
            print(f"[sync] - tắt {s['name']}", flush=True)


def start_srec(exe: Path, port: int, home: Path, out_dir: Path, max_concurrent: int) -> subprocess.Popen:
    home.mkdir(parents=True, exist_ok=True)
    out_dir.mkdir(parents=True, exist_ok=True)
    env = dict(
        os.environ,
        AUTH_DISABLED="true",
        API_BIND_ADDRESS="127.0.0.1",
        API_PORT=str(port),
        DATABASE_URL=f"sqlite:{home.as_posix()}/srec.db?mode=rwc",
        LOG_DIR=str(home / "logs"),
        OUTPUT_DIR=str(out_dir),
    )
    proc = subprocess.Popen([str(exe)], cwd=str(home), env=env,
                            stdout=open(home / "server.out", "ab"), stderr=subprocess.STDOUT)
    for _ in range(40):
        if healthy(port):
            break
        time.sleep(1)
    else:
        tail = (home / "server.out").read_text(errors="replace")[-1500:]
        raise SystemExit(f"rust-srec không chạy:\n{tail}")
    api("PATCH", "/config/global", port, json={"max_concurrent_downloads": max_concurrent})
    return proc


def main():
    ap = argparse.ArgumentParser(description="Ghi hình Bigo Live 24/7 cho VPS 2 GB RAM")
    ap.add_argument("--srec", default="/opt/bigo-vps/bin/rust-srec")
    ap.add_argument("--usernames-file", default="/opt/bigo-vps/usernames.txt")
    ap.add_argument("--work-dir", default="/opt/bigo-vps/data")
    ap.add_argument("--srec-home", default="/opt/bigo-vps/srec_home")
    ap.add_argument("--remote", default="onedrive:bigo_records", help="Đích rclone (để trống = chỉ lưu cục bộ)")
    ap.add_argument("--rclone-config", default="", help="Đường dẫn rclone.conf (để trống = dùng mặc định)")
    ap.add_argument("--port", type=int, default=12555)
    ap.add_argument("--max-concurrent", type=int, default=30)
    ap.add_argument("--gap-sec", type=int, default=120)
    ap.add_argument("--session-end-min", type=int, default=5)
    ap.add_argument("--check-every", type=int, default=180)
    ap.add_argument("--min-free-gb", type=float, default=2.0)
    ap.add_argument("--no-shorts", action="store_true", help="Tắt cắt clip ngắn 9:16")
    ap.add_argument("--shorts-only", action="store_true", help="Chỉ giữ clip ngắn shorts/, xóa video dài sau khi cắt (không vào hàng chờ duyệt)")
    ap.add_argument("--clip-sec", type=int, default=45)
    ap.add_argument("--max-clips", type=int, default=3)
    ap.add_argument("--min-video-min", type=float, default=2.0)
    ap.add_argument("--dance-weight", type=float, default=0.6)
    args = ap.parse_args()

    signal.signal(signal.SIGTERM, _on_signal)
    signal.signal(signal.SIGINT, _on_signal)

    usernames_file = Path(args.usernames_file)
    srec_exe = Path(args.srec)
    srec_home = Path(args.srec_home)
    pipe = VPSPipeline(args)

    # Gộp & đẩy nốt file còn tồn từ lần tắt trước (nếu có)
    leftover_flv = rs.raw_segments(pipe.raw_dir)
    if leftover_flv:
        print(f"[VPS] Phát hiện {len(leftover_flv)} file .flv tồn đọng -> gộp luôn...", flush=True)
        pipe.merge_ready(final=True)

    proc = None
    last_mtime = -1.0
    last_hold, last_cap = None, args.max_concurrent

    def ensure_running(force_sync: bool = False):
        nonlocal proc, last_mtime, last_hold, last_cap
        hold, cap = pipe.hold_reason()
        restarted = False
        if not healthy(args.port):
            if proc is not None:
                print("⚠ rust-srec đã tắt, đang khởi động lại...", flush=True)
            proc = start_srec(srec_exe, args.port, srec_home, pipe.raw_dir, cap)
            last_cap = cap
            restarted = True
        mtime = usernames_file.stat().st_mtime if usernames_file.exists() else 0.0
        if cap != last_cap:
            api("PATCH", "/config/global", args.port, json={"max_concurrent_downloads": cap})
            last_cap = cap
        if hold and not last_hold:
            print(f"[VPS] ⏸ Ngừng bắt đầu phiên ghi mới: {hold}", flush=True)
        elif last_hold and not hold:
            print("[VPS] ▶ Tiếp tục ghi phiên mới.", flush=True)
        if restarted or force_sync or mtime != last_mtime or hold or last_hold:
            ids = load_usernames(usernames_file)
            if ids:
                sync_streamers({u: (True, "HIGH") for u in ids}, args.port, hold=bool(hold),
                               # Ổ đĩa sắp đầy thì cắt cả phiên đang ghi
                               recording=set() if pipe.disk.paused else recording_names(pipe.raw_dir))
                if not hold:
                    print(f"[VPS] Đang theo dõi {len(ids)} streamer (đích: {args.remote or pipe.merged_dir}).", flush=True)
                last_mtime = mtime
        last_hold = hold

    try:
        ensure_running(force_sync=True)
        while not STOP_REQUESTED:
            ensure_running()
            try:
                pipe.merge_ready(final=False)
            except Exception as e:
                print(f"[gộp] lỗi: {e!r}", flush=True)

            free_gb = shutil.disk_usage(pipe.work_dir).free / 1e9
            live = [s["name"] for s in streamers(args.port) if s.get("state") == "LIVE"]
            flv_cnt = len(rs.raw_segments(pipe.raw_dir))
            print(
                f"[{datetime.datetime.now(VN):%H:%M:%S}] LIVE ({len(live)}): {', '.join(live) or '-'} | "
                f"trống: {free_gb:.1f} GB | .flv: {flv_cnt} | hàng đợi xử lý: {pipe.job_queue.qsize()}",
                flush=True,
            )
            if free_gb < args.min_free_gb:
                print(f"⚠ Ổ đĩa VPS còn thấp ({free_gb:.2f} GB < {args.min_free_gb} GB), hãy duyệt hoặc từ chối bớt video trong review/...", flush=True)

            for i in range(1, args.check_every + 1):
                if STOP_REQUESTED:
                    break
                time.sleep(1)
                if i % 15 == 0:
                    try:
                        ensure_running()
                    except Exception as e:
                        print(f"[giới hạn] lỗi: {e!r}", flush=True)
    finally:
        print("[VPS] Dừng rust-srec và xử lý nốt video còn lại...", flush=True)
        if proc and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=15)
            except subprocess.TimeoutExpired:
                proc.kill()
        time.sleep(3)
        pipe.merge_ready(final=True)
        if pipe.job_queue.unfinished_tasks:
            print(f"[VPS] Chờ luồng nền cắt & đẩy nốt {pipe.job_queue.unfinished_tasks} video...", flush=True)
            pipe.job_queue.join()
        pipe.cleanup()
        print("[VPS] Đã dừng gọn gàng.", flush=True)


if __name__ == "__main__":
    main()
