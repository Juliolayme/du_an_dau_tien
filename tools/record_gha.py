"""Ghi hình & gộp video Bigo Live cho GitHub Actions (hỗ trợ tách 2 job: --mode record và --mode merge).

- `--mode record`: chỉ chạy `rust-srec` ghi `.flv` vào `<save-dir>/raw`, dừng sạch khi hết giờ / đầy ổ.
- `--mode merge`: gộp song song các `.flv` trong `<save-dir>/raw` thành `<nickname> - <tiêu đề> - <ngày giờ VN>.mp4`
  (gom phiên bằng `start_time + duration` từ ffprobe nên không phụ thuộc `mtime` khi chuyển qua Artifact;
  cùng chất lượng dùng `-c copy` tức thì, khác độ phân giải dùng `-preset ultrafast` song song nhiều luồng).
- `--mode all`: chạy gộp cả hai trong 1 bước.
"""
import argparse
import concurrent.futures
import datetime
import glob
import json
import os
import re
import shutil
import signal
import subprocess
import tempfile
import threading
import time
import zipfile
from pathlib import Path
from zoneinfo import ZoneInfo

import requests

VN = ZoneInfo("Asia/Ho_Chi_Minh")
SEG = re.compile(r"(.+?)-(\d{8}-\d{6})-(.*)\.flv$", re.S)
STOP_REQUESTED = False


def _on_signal(signum, _frame):
    global STOP_REQUESTED
    STOP_REQUESTED = True
    print(f"\nNhận tín hiệu dừng ({signum}), đang dừng ghi...", flush=True)


def load_usernames(usernames_arg: str, usernames_file: Path) -> list[str]:
    if usernames_arg.strip():
        raw = re.split(r"[\s,;]+", usernames_arg.strip())
    else:
        raw = [
            line.strip()
            for line in usernames_file.read_text(encoding="utf-8").splitlines()
            if line.strip() and not line.lstrip().startswith("#")
        ]
    seen, out = set(), []
    for u in raw:
        u = u.strip()
        if not u:
            continue
        if not re.fullmatch(r"[A-Za-z0-9._-]+", u):
            raise SystemExit(f"ID không hợp lệ: {u!r}")
        key = u.lower()
        if key not in seen:
            seen.add(key)
            out.append(u)
    if not out:
        raise SystemExit("Danh sách ID trống.")
    return out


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


def clean_name(s: str | None, n: int = 80) -> str:
    s = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', " ", s or "")
    s = re.sub(r"\s+", " ", s).strip(" .")
    return s[:n].strip(" .") or "khong tieu de"


class Merger:
    def __init__(
        self,
        save_dir: Path,
        gap_sec: int = 120,
        merge_size: tuple[int, int] = (540, 900),
        delete_raw: bool = True,
        workers: int = 4,
    ):
        self.save_dir = save_dir
        self.raw_dir = save_dir / "raw"
        self.gap_sec = gap_sec
        self.merge_size = merge_size
        self.delete_raw = delete_raw
        self.workers = max(1, workers)
        self.tmp_dir = Path(tempfile.mkdtemp(prefix="bigo_merge_"))
        self.nick_file = save_dir / "nicknames.json"
        self._lock = threading.Lock()
        self.nicks = (
            json.loads(self.nick_file.read_text(encoding="utf-8"))
            if self.nick_file.exists()
            else {}
        )

    def cleanup(self):
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def remember_nick(self, u: str, nick: str):
        with self._lock:
            if nick and self.nicks.get(u.lower()) != nick:
                self.nicks[u.lower()] = nick
                self.nick_file.write_text(
                    json.dumps(self.nicks, ensure_ascii=False), encoding="utf-8"
                )

    def nickname(self, u: str) -> str:
        k = u.lower()
        with self._lock:
            cached = self.nicks.get(k)
        if cached is None:
            try:
                r = requests.get(
                    "https://ta.bigo.tv/official_website/OUserCenter/getUserInfoStudio",
                    params={"bigoId": u},
                    headers={"User-Agent": "Mozilla/5.0"},
                    timeout=10,
                )
                nick = ((r.json().get("data") or {}).get("nickname") or "").strip()
                if nick:
                    self.remember_nick(u, nick)
                    cached = nick
            except Exception:
                pass
        return clean_name(cached, 50) if cached else u

    def out_name(self, u: str, title: str, st: datetime.datetime) -> Path:
        base = f"{self.nickname(u)} - {clean_name(title)} - {st.astimezone(VN):%d-%m-%Y %Hh%M}"
        with self._lock:
            out = self.save_dir / f"{base}.mp4"
            i = 2
            while out.exists():
                out = self.save_dir / f"{base} ({i}).mp4"
                i += 1
            out.touch()  # giữ chỗ tên file khi nhiều luồng gộp song song
        return out

    def sessions_by_user(self, use_duration: bool = True):
        """Gom các đoạn .flv thành từng phiên live.
        Khi `use_duration=True`, tính thời điểm kết thúc bằng `start_time + ffprobe_duration`
        nên hoạt động chính xác ngay cả sau khi chuyển `.flv` qua GitHub Actions Artifact (bị reset mtime)."""
        raw_files = sorted(glob.glob(str(self.raw_dir / "*.flv")))
        info_map = {}
        if use_duration and raw_files:
            with concurrent.futures.ThreadPoolExecutor(max_workers=self.workers) as ex:
                for f, info in zip(raw_files, ex.map(media_info, raw_files)):
                    info_map[f] = info

        segs = {}
        for f in raw_files:
            m = SEG.match(os.path.basename(f))
            if not m:
                continue
            st = datetime.datetime.strptime(m.group(2), "%Y%m%d-%H%M%S")
            segs.setdefault(m.group(1).lower(), []).append((st, f, m.group(3)))

        res = {}
        for u, items in segs.items():
            ss, end_ts = [], None
            for st, f, title in sorted(items):
                info = info_map.get(f) if use_duration else None
                dur = info[1] if info else 0.0
                if end_ts is None or st.timestamp() - end_ts > self.gap_sec:
                    ss.append([])
                ss[-1].append((st, f, title, info))
                seg_end = (st.timestamp() + dur) if (use_duration and dur > 0) else os.path.getmtime(f)
                end_ts = max(end_ts or 0.0, seg_end)
            res[u] = ss
        return res

    def merge_file(self, part, out: Path) -> tuple[str | None, str]:
        tid = threading.get_ident()
        tmp = self.tmp_dir / f"merging_{tid}.mp4"
        w, h = self.merge_size
        run = lambda cmd: subprocess.run(cmd, capture_output=True, text=True)

        # Trường hợp 1: cùng codec & độ phân giải -> nối thẳng -c copy (nhanh nhất, < 1 giây)
        if len({q for _, _, q, _ in part}) == 1:
            if len(part) == 1:
                cmd = [
                    "ffmpeg", "-v", "error", "-y", "-i", part[0][0], "-c", "copy",
                    *(["-tag:v", "hvc1"] if part[0][2].startswith("hevc") else []),
                    "-movflags", "+faststart", str(tmp),
                ]
            else:
                lst = self.tmp_dir / f"list_{tid}.txt"
                lst.write_text(
                    "".join("file '" + f.replace("'", "'\\''") + "'\n" for f, *_ in part),
                    encoding="utf-8",
                )
                cmd = [
                    "ffmpeg", "-v", "error", "-y", "-f", "concat", "-safe", "0", "-i", str(lst),
                    "-c", "copy", *(["-tag:v", "hvc1"] if part[0][2].startswith("hevc") else []),
                    "-movflags", "+faststart", str(tmp),
                ]
            p = run(cmd)
            if p.returncode == 0:
                shutil.move(str(tmp), str(out))
                return "giữ nguyên", ""

        # Trường hợp 2: khác độ phân giải/codec -> encode lại với preset ultrafast cho nhanh
        n = len(part)
        audio = all(a for *_, a in part)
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
            "ffmpeg", "-v", "error", "-y",
            *sum([["-i", f] for f, *_ in part], []),
            "-filter_complex", fc, *maps,
            "-c:v", "libx264", "-preset", "ultrafast", "-crf", "23",
            "-threads", "2", "-movflags", "+faststart", str(tmp),
        ])
        if p.returncode == 0:
            shutil.move(str(tmp), str(out))
            return "encode nhanh", ""
        return None, p.stderr[-400:]

    def _merge_one_session(self, u: str, s: list) -> tuple[str, float]:
        part = []
        for st, f, title, cached_info in s:
            q, dur, a = cached_info if cached_info is not None else media_info(f)
            if q != "?" and dur >= 1:
                part.append((f, dur, q, a))
                continue
            print(f"  bỏ đoạn hỏng/rỗng: {os.path.basename(f)}", flush=True)
            if os.path.exists(f):
                if os.path.getsize(f) < 1e6:
                    os.remove(f)
                else:
                    failed_dir = self.raw_dir / "failed"
                    failed_dir.mkdir(parents=True, exist_ok=True)
                    shutil.move(f, str(failed_dir / os.path.basename(f)))
        if not part:
            return u, 0.0

        title = next((t for _, _, t, _ in s if t.strip()), "")
        out = self.out_name(u, title, s[0][0])
        t0 = time.time()
        how, err = self.merge_file(part, out)
        mins = 0.0
        if how:
            mins = sum(d for _, d, _, _ in part) / 60
            print(
                f"  ✓ {out.name} ({len(part)} đoạn, {how}, {mins:.1f} phút, {time.time() - t0:.1f}s)",
                flush=True,
            )
            dest = None if self.delete_raw else (self.raw_dir / "merged")
        else:
            if out.exists() and out.stat().st_size == 0:
                out.unlink(missing_ok=True)
            print(f"  ✗ gộp lỗi {u}, giữ .flv gốc trong raw/failed: {err}", flush=True)
            dest = self.raw_dir / "failed"

        for f, *_ in part:
            for x in (f, f[:-4] + ".jpg"):
                if not os.path.exists(x):
                    continue
                if dest:
                    dest.mkdir(parents=True, exist_ok=True)
                    shutil.move(x, str(dest / os.path.basename(x)))
                else:
                    os.remove(x)
        return u, mins

    def merge_ready(self, final: bool = False, quiet_min: int = 5) -> dict[str, float]:
        now = time.time()
        tasks = []
        for u, ss in sorted(self.sessions_by_user(use_duration=final).items()):
            for s in ss:
                if not final and now - max(os.path.getmtime(f) for _, f, _, _ in s) < quiet_min * 60:
                    continue
                tasks.append((u, s))
        if not tasks:
            return {}

        done: dict[str, float] = {}
        if final and self.workers > 1 and len(tasks) > 1:
            print(f"Gộp song song {len(tasks)} phiên bằng {min(self.workers, len(tasks))} luồng...", flush=True)
            with concurrent.futures.ThreadPoolExecutor(max_workers=min(self.workers, len(tasks))) as ex:
                futs = [ex.submit(self._merge_one_session, u, s) for u, s in tasks]
                for fut in concurrent.futures.as_completed(futs):
                    u, mins = fut.result()
                    if mins > 0:
                        done[u] = done.get(u, 0.0) + mins
        else:
            for u, s in tasks:
                u, mins = self._merge_one_session(u, s)
                if mins > 0:
                    done[u] = done.get(u, 0.0) + mins
        return done

    def make_zips(self, zip_dir: Path, part_gb: float = 1.8, delete_after: bool = True) -> list[Path]:
        files = sorted(glob.glob(str(self.save_dir / "*.mp4"))) + sorted(
            glob.glob(str(self.raw_dir / "failed" / "*.flv"))
        )
        if not files:
            return []
        zip_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.datetime.now(VN).strftime("%d-%m-%Y_%Hh%M")
        parts, cur, size = [], [], 0
        for f in files:
            s = os.path.getsize(f)
            if cur and size + s > part_gb * 1e9:
                parts.append(cur)
                cur, size = [], 0
            cur.append(f)
            size += s
        if cur:
            parts.append(cur)
        zips = []
        for i, part in enumerate(parts, 1):
            z = zip_dir / f"bigo_videos_{stamp}_{i}.zip"
            with zipfile.ZipFile(z, "w", zipfile.ZIP_STORED, allowZip64=True) as zf:
                for f in part:
                    zf.write(f, os.path.relpath(f, self.save_dir))
            zips.append(z)
            if delete_after:
                for f in part:
                    if f.endswith((".mp4", ".flv")) and os.path.exists(f):
                        os.remove(f)
        return zips


def dir_size_gb(path: Path) -> float:
    total = 0
    for root, _, files in os.walk(path):
        for name in files:
            try:
                total += os.path.getsize(os.path.join(root, name))
            except OSError:
                pass
    return total / 1e9


def api(method: str, path: str, port: int, **kw):
    r = requests.request(method, f"http://127.0.0.1:{port}/api{path}", timeout=15, **kw)
    r.raise_for_status()
    return r.json() if r.content else None


def healthy(port: int) -> bool:
    try:
        return requests.get(f"http://127.0.0.1:{port}/api/health", timeout=3).ok
    except requests.RequestException:
        return False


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
    log_fh = open(home / "server.out", "ab")
    proc = subprocess.Popen([str(exe)], cwd=str(home), env=env, stdout=log_fh, stderr=subprocess.STDOUT)
    for _ in range(40):
        if healthy(port):
            break
        time.sleep(1)
    else:
        tail = (home / "server.out").read_text(errors="replace")[-2000:]
        raise SystemExit(f"rust-srec không khởi động được:\n{tail}")
    api("PATCH", "/config/global", port, json={"max_concurrent_downloads": max_concurrent})
    return proc


def stop_srec(proc: subprocess.Popen | None):
    if proc is None or proc.poll() is not None:
        return
    proc.terminate()
    try:
        proc.wait(timeout=15)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=5)


def streamers(port: int) -> list[dict]:
    items, offset = [], 0
    while True:
        page = api("GET", "/streamers", port, params={"limit": 100, "offset": offset})
        items += page["items"]
        offset += len(page["items"])
        if not page["items"] or offset >= page["total"]:
            return items


def add_streamer(u: str, port: int, priority: str = "HIGH"):
    have = {s["name"].lower(): s for s in streamers(port)}
    if u.lower() in have:
        s = have[u.lower()]
        if not s["enabled"] or s.get("priority") != priority:
            api("PUT", f"/streamers/{s['id']}", port, json={"enabled": True, "priority": priority})
        return s
    return api(
        "POST", "/streamers", port,
        json={"name": u, "url": f"https://www.bigo.tv/{u}", "enabled": True, "priority": priority},
    )


def run_record(args, merge_during: bool = False):
    ids = load_usernames(args.usernames, Path(args.usernames_file))
    save_dir = Path(args.save_dir)
    srec_home = Path(args.srec_home)
    raw_dir = save_dir / "raw"
    raw_dir.mkdir(parents=True, exist_ok=True)

    print(f"[RECORD] Bắt đầu ghi {args.record_hours:.2f} giờ cho {len(ids)} streamer...", flush=True)
    merger = Merger(save_dir=save_dir, workers=args.workers) if merge_during else None
    t0 = time.time()
    deadline = t0 + max(args.record_hours, 0.01) * 3600
    proc = None

    def ensure_running():
        nonlocal proc
        if healthy(args.port):
            return
        if proc is not None and (srec_home / "server.out").exists():
            tail = (srec_home / "server.out").read_text(errors="replace")[-1200:]
            print(f"⚠ rust-srec đã dừng (mã thoát {proc.poll()}). Log cuối:\n{tail}", flush=True)
        proc = start_srec(Path(args.srec), args.port, srec_home, raw_dir, args.max_concurrent)
        for u in ids:
            add_streamer(u, args.port, priority="HIGH")

    try:
        ensure_running()
        while not STOP_REQUESTED:
            ensure_running()
            if merger:
                try:
                    merger.merge_ready(final=False, quiet_min=args.session_end_min)
                except Exception as e:
                    print(f"[gộp] lỗi: {e!r}", flush=True)

            used = dir_size_gb(save_dir)
            free_gb = shutil.disk_usage(save_dir).free / 1e9
            left = max(int(deadline - time.time()), 0)
            flv_cnt = len(glob.glob(str(raw_dir / "*.flv")))
            live = []
            try:
                live = [s["name"] for s in streamers(args.port) if s.get("state") == "LIVE"]
            except Exception as e:
                print(f"[trạng thái] lỗi: {e!r}", flush=True)
            print(
                f"[{datetime.datetime.now(VN):%H:%M:%S}] còn {left // 3600}g{left % 3600 // 60:02d}p"
                f" | dữ liệu {used:.2f}/{args.max_output_gb:.1f} GB | trống {free_gb:.1f} GB"
                f" | {flv_cnt} .flv | LIVE ({len(live)}): {', '.join(live) or '-'}",
                flush=True,
            )
            if time.time() >= deadline:
                print("Hết thời gian ghi (record_hours).", flush=True)
                break
            if used >= args.max_output_gb:
                print(f"Đạt giới hạn dung lượng ({used:.2f} GB >= {args.max_output_gb:.1f} GB), dừng ghi.", flush=True)
                break
            if free_gb < args.min_free_gb:
                print(f"Ổ đĩa còn thấp ({free_gb:.2f} GB < {args.min_free_gb:.1f} GB), dừng ghi.", flush=True)
                break

            sleep_sec = min(args.check_every, max(1, int(deadline - time.time())))
            for _ in range(sleep_sec):
                if STOP_REQUESTED:
                    break
                time.sleep(1)
    finally:
        print("\n[RECORD] Dừng rust-srec...", flush=True)
        stop_srec(proc)
        time.sleep(3)
        # Xóa file .flv rỗng < 10 KB trước khi đóng gói chuyển sang job merge
        kept = 0
        for f in glob.glob(str(raw_dir / "*.flv")):
            if os.path.getsize(f) < 10_000:
                os.remove(f)
            else:
                kept += 1
        print(f"[RECORD] Hoàn tất: còn {kept} file .flv hợp lệ ({dir_size_gb(raw_dir):.2f} GB).", flush=True)
        if merger:
            merger.cleanup()


def run_merge(args):
    save_dir = Path(args.save_dir)
    raw_dir = save_dir / "raw"
    flvs = sorted(glob.glob(str(raw_dir / "*.flv")))
    print(f"[MERGE] Tìm thấy {len(flvs)} đoạn .flv cần gộp (workers={args.workers})...", flush=True)
    merger = Merger(save_dir=save_dir, workers=args.workers)
    try:
        t0 = time.time()
        merger.merge_ready(final=True)
        mp4s = sorted(glob.glob(str(save_dir / "*.mp4")))
        print(f"[MERGE] Hoàn tất sau {time.time() - t0:.1f}s -> tạo được {len(mp4s)} file MP4:", flush=True)
        for m in mp4s:
            print(f"  {os.path.basename(m)}  ({os.path.getsize(m) / 1e6:.1f} MB)", flush=True)
        if args.make_zips and args.zip_dir:
            zips = merger.make_zips(Path(args.zip_dir), part_gb=args.zip_part_gb, delete_after=True)
            print(f"[MERGE] Đã nén {len(zips)} file zip.", flush=True)
            for z in zips:
                print(f"  {z.name}  ({z.stat().st_size / 1e9:.2f} GB)", flush=True)
    finally:
        merger.cleanup()


def main():
    ap = argparse.ArgumentParser(description="Ghi hình & gộp video Bigo Live trên GitHub Actions")
    ap.add_argument("--mode", choices=("record", "merge", "all"), default="all")
    ap.add_argument("--srec", default="", help="Đường dẫn tới binary rust-srec (bắt buộc khi mode=record/all)")
    ap.add_argument("--usernames-file", default="usernames.txt")
    ap.add_argument("--usernames", default="")
    ap.add_argument("--save-dir", required=True)
    ap.add_argument("--zip-dir", default="")
    ap.add_argument("--make-zips", action="store_true", help="Nén các MP4 thành zip (khi upload Release)")
    ap.add_argument("--srec-home", default="/tmp/bigo_srec_home")
    ap.add_argument("--record-hours", type=float, default=5.0)
    ap.add_argument("--max-output-gb", type=float, default=10.0)
    ap.add_argument("--min-free-gb", type=float, default=2.0)
    ap.add_argument("--zip-part-gb", type=float, default=1.8)
    ap.add_argument("--session-end-min", type=int, default=5)
    ap.add_argument("--check-every", type=int, default=180)
    ap.add_argument("--port", type=int, default=12555)
    ap.add_argument("--max-concurrent", type=int, default=30)
    ap.add_argument("--workers", type=int, default=min(4, os.cpu_count() or 2))
    args = ap.parse_args()

    signal.signal(signal.SIGTERM, _on_signal)
    signal.signal(signal.SIGINT, _on_signal)

    if args.mode == "record":
        if not args.srec:
            raise SystemExit("Thiếu --srec cho --mode record")
        run_record(args, merge_during=False)
    elif args.mode == "merge":
        run_merge(args)
    else:
        if not args.srec:
            raise SystemExit("Thiếu --srec cho --mode all")
        run_record(args, merge_during=True)
        args.make_zips = bool(args.zip_dir)
        run_merge(args)


if __name__ == "__main__":
    main()
