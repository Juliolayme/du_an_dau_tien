"""Ghi hình danh sách streamer Bigo Live cố định bằng rust-srec (dùng cho GitHub Actions / Linux).

Đọc danh sách ID từ `usernames.txt` (hoặc `--usernames`), khởi chạy `rust-srec`,
tự gộp các phiên live đã kết thúc thành MP4 `<nickname> - <tiêu đề> - <ngày giờ VN>.mp4`,
và khi kết thúc thì dừng `rust-srec`, gộp nốt `.flv` còn lại rồi nén thành các file `.zip`.
"""
import argparse
import datetime
import glob
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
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
    print(f"\nNhận tín hiệu dừng ({signum}), sẽ dừng ghi và gộp video...", flush=True)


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
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "stream=codec_type,codec_name,width,height:format=duration",
            "-of",
            "json",
            f,
        ],
        capture_output=True,
        text=True,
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
    ):
        self.save_dir = save_dir
        self.raw_dir = save_dir / "raw"
        self.gap_sec = gap_sec
        self.merge_size = merge_size
        self.delete_raw = delete_raw
        self.tmp_dir = Path(tempfile.mkdtemp(prefix="bigo_merge_"))
        self.nick_file = save_dir / "nicknames.json"
        self.nicks = (
            json.loads(self.nick_file.read_text(encoding="utf-8"))
            if self.nick_file.exists()
            else {}
        )

    def cleanup(self):
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def remember_nick(self, u: str, nick: str):
        if nick and self.nicks.get(u.lower()) != nick:
            self.nicks[u.lower()] = nick
            self.nick_file.write_text(
                json.dumps(self.nicks, ensure_ascii=False), encoding="utf-8"
            )

    def nickname(self, u: str) -> str:
        if u.lower() not in self.nicks:
            try:
                r = requests.get(
                    "https://ta.bigo.tv/official_website/OUserCenter/getUserInfoStudio",
                    params={"bigoId": u},
                    headers={"User-Agent": "Mozilla/5.0"},
                    timeout=10,
                )
                nick = ((r.json().get("data") or {}).get("nickname") or "").strip()
                self.remember_nick(u, nick)
            except Exception:
                pass
        val = self.nicks.get(u.lower())
        return clean_name(val, 50) if val else u

    def out_name(self, u: str, title: str, st: datetime.datetime) -> Path:
        base = f"{self.nickname(u)} - {clean_name(title)} - {st.astimezone(VN):%d-%m-%Y %Hh%M}"
        out = self.save_dir / f"{base}.mp4"
        i = 2
        while out.exists():
            out = self.save_dir / f"{base} ({i}).mp4"
            i += 1
        return out

    def sessions_by_user(self):
        segs = {}
        for f in glob.glob(str(self.raw_dir / "*.flv")):
            m = SEG.match(os.path.basename(f))
            if m:
                segs.setdefault(m.group(1).lower(), []).append(
                    (datetime.datetime.strptime(m.group(2), "%Y%m%d-%H%M%S"), f, m.group(3))
                )
        res = {}
        for u, items in segs.items():
            ss, end = [], None
            for st, f, title in sorted(items):
                if end is None or st.timestamp() - end > self.gap_sec:
                    ss.append([])
                ss[-1].append((st, f, title))
                end = max(end or 0, os.path.getmtime(f))
            res[u] = ss
        return res

    def merge_file(self, part, out: Path) -> tuple[str | None, str]:
        tmp = self.tmp_dir / "merging.mp4"
        w, h = self.merge_size
        run = lambda cmd: subprocess.run(cmd, capture_output=True, text=True)
        if len({q for _, _, q, _ in part}) == 1:
            lst = self.tmp_dir / "list.txt"
            lst.write_text(
                "".join("file '" + f.replace("'", "'\\''") + "'\n" for f, *_ in part),
                encoding="utf-8",
            )
            p = run(
                [
                    "ffmpeg",
                    "-v",
                    "error",
                    "-y",
                    "-f",
                    "concat",
                    "-safe",
                    "0",
                    "-i",
                    str(lst),
                    "-c",
                    "copy",
                    *(["-tag:v", "hvc1"] if part[0][2].startswith("hevc") else []),
                    "-movflags",
                    "+faststart",
                    str(tmp),
                ]
            )
            if p.returncode == 0:
                shutil.move(str(tmp), str(out))
                return "giữ nguyên", ""
        n = len(part)
        audio = all(a for *_, a in part)
        fc = "".join(
            f"[{i}:v]scale={w}:{h}:force_original_aspect_ratio=decrease,"
            f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2,setsar=1,fps=30,format=yuv420p[v{i}];"
            for i in range(n)
        )
        if audio:
            fc += "".join(
                f"[{i}:a]aformat=sample_rates=44100:channel_layouts=stereo[a{i}];"
                for i in range(n)
            )
            fc += "".join(f"[v{i}][a{i}]" for i in range(n)) + f"concat=n={n}:v=1:a=1[v][a]"
            maps = ["-map", "[v]", "-map", "[a]", "-c:a", "aac", "-b:a", "128k"]
        else:
            fc += "".join(f"[v{i}]" for i in range(n)) + f"concat=n={n}:v=1:a=0[v]"
            maps = ["-map", "[v]"]
        p = run(
            [
                "ffmpeg",
                "-v",
                "error",
                "-y",
                *sum([["-i", f] for f, *_ in part], []),
                "-filter_complex",
                fc,
                *maps,
                "-c:v",
                "libx264",
                "-preset",
                "veryfast",
                "-crf",
                "22",
                "-movflags",
                "+faststart",
                str(tmp),
            ]
        )
        if p.returncode == 0:
            shutil.move(str(tmp), str(out))
            return "encode lại", ""
        return None, p.stderr[-400:]

    def merge_ready(self, final: bool = False, quiet_min: int = 5) -> dict[str, float]:
        done, now = {}, time.time()
        for u, ss in sorted(self.sessions_by_user().items()):
            for s in ss:
                if not final and now - max(os.path.getmtime(f) for _, f, _ in s) < quiet_min * 60:
                    continue
                part = []
                for st, f, title in s:
                    q, dur, a = media_info(f)
                    if q != "?" and dur >= 1:
                        part.append((f, dur, q, a))
                        continue
                    print(f"  bỏ đoạn hỏng/rỗng: {os.path.basename(f)}", flush=True)
                    if os.path.getsize(f) < 1e6:
                        os.remove(f)
                    else:
                        failed_dir = self.raw_dir / "failed"
                        failed_dir.mkdir(parents=True, exist_ok=True)
                        shutil.move(f, str(failed_dir / os.path.basename(f)))
                if not part:
                    continue
                out = self.out_name(u, next((t for *_, t in s if t.strip()), ""), s[0][0])
                t0 = time.time()
                how, err = self.merge_file(part, out)
                if how:
                    mins = sum(d for _, d, _, _ in part) / 60
                    done[u] = done.get(u, 0.0) + mins
                    print(
                        f"  ✓ {out.name}  ({len(part)} đoạn, {how}, {mins:.1f} phút, {time.time() - t0:.0f}s)",
                        flush=True,
                    )
                    dest = None if self.delete_raw else (self.raw_dir / "merged")
                else:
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
            p = os.path.join(root, name)
            try:
                total += os.path.getsize(p)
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
        "POST",
        "/streamers",
        port,
        json={
            "name": u,
            "url": f"https://www.bigo.tv/{u}",
            "enabled": True,
            "priority": priority,
        },
    )


def main():
    ap = argparse.ArgumentParser(description="Ghi hình danh sách Bigo Live cố định bằng rust-srec")
    ap.add_argument("--srec", required=True, help="Đường dẫn tới binary rust-srec")
    ap.add_argument("--usernames-file", default="usernames.txt", help="File danh sách ID")
    ap.add_argument("--usernames", default="", help="Ghi đè danh sách ID (cách nhau bằng dấu phẩy hoặc khoảng trắng)")
    ap.add_argument("--save-dir", required=True, help="Thư mục lưu raw/ và MP4")
    ap.add_argument("--zip-dir", required=True, help="Thư mục xuất file .zip")
    ap.add_argument("--srec-home", required=True, help="Thư mục DB & log của rust-srec")
    ap.add_argument("--record-hours", type=float, default=5.0, help="Số giờ ghi trước khi dừng để gộp + nén")
    ap.add_argument("--max-output-gb", type=float, default=10.0, help="Dừng ghi khi thư mục lưu đạt ngưỡng GB")
    ap.add_argument("--min-free-gb", type=float, default=2.0, help="Dừng ghi khi ổ đĩa còn dưới ngưỡng GB")
    ap.add_argument("--zip-part-gb", type=float, default=1.8, help="Kích thước tối đa mỗi file zip (GB)")
    ap.add_argument("--session-end-min", type=int, default=5, help="Số phút im lặng để coi phiên live đã kết thúc")
    ap.add_argument("--check-every", type=int, default=180, help="Chu kỳ kiểm tra & gộp (giây)")
    ap.add_argument("--port", type=int, default=12555)
    ap.add_argument("--max-concurrent", type=int, default=30)
    args = ap.parse_args()

    signal.signal(signal.SIGTERM, _on_signal)
    signal.signal(signal.SIGINT, _on_signal)

    ids = load_usernames(args.usernames, Path(args.usernames_file))
    save_dir = Path(args.save_dir)
    zip_dir = Path(args.zip_dir)
    srec_home = Path(args.srec_home)
    raw_dir = save_dir / "raw"
    raw_dir.mkdir(parents=True, exist_ok=True)
    zip_dir.mkdir(parents=True, exist_ok=True)

    print(f"Bắt đầu phiên ghi {args.record_hours:.2f} giờ cho {len(ids)} streamer: {', '.join(ids)}", flush=True)
    merger = Merger(save_dir=save_dir)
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
            try:
                merger.merge_ready(final=False, quiet_min=args.session_end_min)
            except Exception as e:
                print(f"[gộp] lỗi: {e!r}", flush=True)

            used = dir_size_gb(save_dir)
            free_gb = shutil.disk_usage(save_dir).free / 1e9
            left = max(int(deadline - time.time()), 0)
            mp4_cnt = len(glob.glob(str(save_dir / "*.mp4")))
            flv_cnt = len(glob.glob(str(raw_dir / "*.flv")))
            print(
                f"[{datetime.datetime.now(VN):%H:%M:%S}] còn {left // 3600}g{left % 3600 // 60:02d}p"
                f" | dữ liệu {used:.2f}/{args.max_output_gb:.1f} GB"
                f" | trống {free_gb:.2f} GB | {flv_cnt} .flv | {mp4_cnt} .mp4",
                flush=True,
            )
            try:
                active = [s for s in streamers(args.port) if s.get("state") not in ("NOT_LIVE", "OUT_OF_SCHEDULE", None)]
                if active:
                    summary = ", ".join(f"{s['name']}({s['state']})" for s in active)
                    print(f"  đang hoạt động: {summary}", flush=True)
            except Exception as e:
                print(f"[trạng thái] lỗi: {e!r}", flush=True)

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
        print("\nDừng rust-srec để gộp các đoạn .flv còn lại...", flush=True)
        stop_srec(proc)
        time.sleep(3)
        print(f"Còn {len(glob.glob(str(raw_dir / '*.flv')))} đoạn .flv chưa gộp.", flush=True)
        try:
            merger.merge_ready(final=True)
            zips = merger.make_zips(zip_dir, part_gb=args.zip_part_gb, delete_after=True)
        finally:
            merger.cleanup()

        if zips:
            print(f"\nĐã tạo {len(zips)} file zip:", flush=True)
            for z in zips:
                print(f"  {z.name}  {z.stat().st_size / 1e9:.2f} GB", flush=True)
        else:
            print("\nKhông có video nào được ghi trong phiên này.", flush=True)


if __name__ == "__main__":
    main()
