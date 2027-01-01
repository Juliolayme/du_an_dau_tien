"""Ghi hình & gộp video Bigo Live cho GitHub Actions (hỗ trợ tách 2 job: --mode record và --mode merge).

- `--mode record`: chỉ chạy `rust-srec` ghi `.flv` vào `<save-dir>/raw`, dừng sạch khi hết giờ / đầy ổ.
- `--mode merge`: gộp song song các `.flv` trong `<save-dir>/raw` thành `<nickname> - <tiêu đề> - <ngày giờ VN>.mp4`
  (gom phiên bằng `start_time + duration` từ ffprobe nên không phụ thuộc `mtime` khi chuyển qua Artifact;
  cùng chất lượng dùng `-c copy` tức thì, khác độ phân giải dùng `-preset ultrafast` song song nhiều luồng).
- `--mode all`: chạy gộp cả hai trong 1 bước.
"""
import argparse
import collections
import concurrent.futures
import datetime
import glob
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import zipfile
from pathlib import Path
from zoneinfo import ZoneInfo

import requests

VN = ZoneInfo("Asia/Ho_Chi_Minh")
SEG = re.compile(r"(.+?)-(\d{8}-\d{6})-(.*)\.(flv|ts)$", re.S | re.I)


def find_raw_segments(raw_dir: Path) -> list[str]:
    """Mọi đoạn .flv/.ts trong raw/ (kể cả thư mục con), trừ failed/ và merged/ để không gộp lại file đã xử lý."""
    raw_dir = Path(raw_dir)
    return sorted(
        str(p) for p in raw_dir.rglob("*")
        if p.suffix.lower() in (".flv", ".ts") and p.is_file()
        and p.relative_to(raw_dir).parts[0] not in ("failed", "merged")
    )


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
        raw_files = find_raw_segments(self.raw_dir)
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

        # .flv và .ts có mốc thời gian khác nhau, nối thẳng sẽ ra video sai thời lượng -> đưa hết về .ts trước
        remuxed = []
        if len({os.path.splitext(f)[1].lower() for f, *_ in part}) > 1:
            conv = []
            for i, (f, dur, q, a) in enumerate(part):
                if not f.lower().endswith(".ts"):
                    ts = self.tmp_dir / f"remux_{tid}_{i}.ts"
                    p = run(["ffmpeg", "-v", "error", "-y", "-i", f, "-c", "copy", "-f", "mpegts", str(ts)])
                    if p.returncode:
                        return None, p.stderr[-400:]
                    remuxed.append(ts)
                    f = str(ts)
                conv.append((f, dur, q, a))
            part = conv
        try:
            return self._merge_parts(part, out, tmp, w, h, run, tid)
        finally:
            for ts in remuxed:
                ts.unlink(missing_ok=True)

    def _merge_parts(self, part, out: Path, tmp: Path, w: int, h: int, run, tid: int) -> tuple[str | None, str]:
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
            for x in (f, os.path.splitext(f)[0] + ".jpg"):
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
        files = (
            sorted(glob.glob(str(self.save_dir / "*.mp4")))
            + sorted(glob.glob(str(self.raw_dir / "failed" / "*.flv")))
            + sorted(glob.glob(str(self.raw_dir / "failed" / "*.ts")))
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
                    if f.endswith((".mp4", ".flv", ".ts")) and os.path.exists(f):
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


def _parse_proxy_config(proxy_url: str) -> dict | None:
    if not proxy_url or not proxy_url.strip():
        return None
    u = urllib.parse.urlparse(proxy_url.strip())
    if not u.scheme or not u.hostname:
        return None
    base = f"{u.scheme}://{u.hostname}" + (f":{u.port}" if u.port else "")
    cfg: dict = {"enabled": True, "url": base}
    if u.username:
        cfg["username"] = urllib.parse.unquote(u.username)
    if u.password:
        cfg["password"] = urllib.parse.unquote(u.password)
    return cfg


PROFILE_API = "https://ta.bigo.tv/official_website/OUserCenter/getUserInfoStudio"
SIGNED_OUT_CODE = 700001  # mã Bigo trả về khi cookie không còn đăng nhập
STUDIO_API = "https://ta.bigo.tv/official_website/studio/getInternalStudioInfo"
ACCOUNT_API = "https://ta.bigo.tv/official_website/usercenter/getUserInfo"


def annotate(level: str, msg: str):
    """In ra log; trên GitHub Actions thì hiện luôn ở đầu trang Summary của lần chạy."""
    print(f"::{level} title=Ghi hình Bigo::{msg}" if os.environ.get("GITHUB_ACTIONS") else msg, flush=True)


def alive_ids(ids: list[str]) -> set[str] | None:
    """Các ID đang live theo hồ sơ công khai của Bigo (hỏi thẳng, không qua rust-srec). None = không hỏi được."""
    def ask(u):
        try:
            d = requests.get(PROFILE_API, params={"bigoId": u}, headers={"User-Agent": "Mozilla/5.0"}, timeout=15).json()
            return (d.get("data") or {}).get("alive") == 1 if d.get("code") == 0 else None
        except Exception:
            return None

    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as ex:
        res = dict(zip(ids, ex.map(ask, ids)))
    if all(v is None for v in res.values()):
        return None
    return {u for u, v in res.items() if v}


def proxy_works(proxy_url: str, tries: int = 3) -> bool:
    """Proxy có ra được Bigo không."""
    for i in range(tries):
        if i:
            time.sleep(5)
        try:
            r = requests.get(PROFILE_API, params={"bigoId": "1110178289"}, timeout=20,
                             proxies={"http": proxy_url, "https": proxy_url})
            if r.status_code == 200 and "code" in r.json():
                return True
        except Exception:
            pass
    return False


def _proxies(proxy_url: str) -> dict | None:
    return {"http": proxy_url, "https": proxy_url} if proxy_url else None


def _web_headers(cookie: str) -> dict:
    m = re.search(r"uniqid=([^;\s]+)", cookie)
    value = f"uniqid={m.group(1)}" if m else cookie if "=" in cookie else f"uniqid={cookie}"
    return {"User-Agent": "Mozilla/5.0", "Origin": "https://www.bigo.tv", "Referer": "https://www.bigo.tv/", "Cookie": value}


def web_frame(bigo_id: str, img: Path, cookie: str, proxy_url: str = "") -> bool:
    """Lấy 1 khung hình đang live thẳng từ luồng web (cần cookie còn đăng nhập), nhanh hơn ghi thử bằng rust-srec."""
    try:
        d = requests.post(STUDIO_API, data={"siteId": bigo_id, "verify": ""}, timeout=15,
                          headers=_web_headers(cookie), proxies=_proxies(proxy_url)).json().get("data") or {}
        url = d.get("hls_src") or ""
        if not url.startswith("http"):
            return False
        subprocess.run(
            ["ffmpeg", "-nostdin", "-v", "error", "-y", "-user_agent", "Mozilla/5.0", "-referer", "https://www.bigo.tv/",
             *(["-http_proxy", proxy_url] if proxy_url else []),
             "-i", url, "-frames:v", "1", "-vf", "scale=360:-2", str(img)], capture_output=True, timeout=40)
    except Exception:
        return False
    return img.exists() and img.stat().st_size > 0


def cookie_signed_in(cookie: str, proxy_url: str = "") -> bool | None:
    """True/False: cookie còn/hết đăng nhập; None: không kiểm tra được."""
    try:
        r = requests.get(ACCOUNT_API, timeout=20, proxies=_proxies(proxy_url), headers=_web_headers(cookie))
        code = r.json().get("code")
    except Exception:
        return None
    return True if code == 0 else False if code == SIGNED_OUT_CODE else None


def srec_reasons(log_file: Path, top: int = 6) -> list[tuple[str, int]]:
    """Gom các lý do không ghi được trong log rust-srec, nhiều nhất đứng đầu."""
    if not log_file.exists():
        return []
    cnt = collections.Counter()
    for line in log_file.read_text(errors="replace").splitlines():
        m = re.search(r"(?:unavailable .*?reason=|login failed .*?error=|probe failed .*?error=)(.+)$", re.sub(r"\x1b\[[0-9;]*m", "", line))
        if m and "a moment ago" not in m.group(1):  # câu này chỉ nhắc lại lỗi ngay trước đó
            cnt[m.group(1).strip()[:160]] += 1
    return cnt.most_common(top)


def start_cf_proxy_tunnel(cf_host: str, local_port: int = 8888) -> subprocess.Popen | None:
    if not cf_host or not cf_host.strip():
        return None
    cf_bin = shutil.which("cloudflared")
    if not cf_bin:
        cf_bin = "/tmp/cloudflared"
        if not os.path.exists(cf_bin):
            print("Đang tải cloudflared để mở kết nối tới proxy...", flush=True)
            subprocess.run(
                ["curl", "-sSL", "-o", cf_bin,
                 "https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-amd64"],
                check=True,
            )
            os.chmod(cf_bin, 0o755)
    proc = subprocess.Popen(
        [cf_bin, "access", "tcp", "--hostname", cf_host.strip(), "--url", f"127.0.0.1:{local_port}"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    for _ in range(30):
        with socket.socket() as s:
            if s.connect_ex(("127.0.0.1", local_port)) == 0:
                print(f"[PROXY] Đã mở Cloudflare TCP tunnel: {cf_host} -> 127.0.0.1:{local_port}", flush=True)
                return proc
        time.sleep(0.5)
    proc.terminate()
    raise SystemExit(f"Không mở được Cloudflare TCP tunnel tới {cf_host} trên cổng {local_port}")


def start_srec(exe: Path, port: int, home: Path, out_dir: Path, max_concurrent: int, proxy_url: str = "", bigo_cookie: str = "", web_only: bool = False) -> subprocess.Popen:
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
        NO_PROXY="127.0.0.1,localhost",
    )
    if proxy_url and proxy_url.strip():
        env["HTTP_PROXY"] = proxy_url.strip()
        env["HTTPS_PROXY"] = proxy_url.strip()
        env["ALL_PROXY"] = proxy_url.strip()
    log_fh = open(home / "server.out", "ab")
    proc = subprocess.Popen([str(exe)], cwd=str(home), env=env, stdout=log_fh, stderr=subprocess.STDOUT)
    for _ in range(40):
        if healthy(port):
            break
        time.sleep(1)
    else:
        tail = (home / "server.out").read_text(errors="replace")[-2000:]
        raise SystemExit(f"rust-srec không khởi động được:\n{tail}")
    patch_cfg: dict = {"max_concurrent_downloads": max_concurrent}
    pcfg = _parse_proxy_config(proxy_url)
    if pcfg:
        create_body = {"name": "lenovo-proxy", "url": pcfg["url"]}
        if pcfg.get("username") and pcfg.get("password"):
            create_body["username"] = pcfg["username"]
            create_body["password"] = pcfg["password"]
        saved = api("POST", "/proxies", port, json=create_body)
        patch_cfg["proxy_route"] = {"kind": "proxy", "id": saved["id"]}
        try:
            t_res = api("POST", "/proxies/test", port, json={
                "proxy_id": saved["id"],
                "target_url": "https://ta.bigo.tv/official_website/OUserCenter/getUserInfoStudio?bigoId=1110178289",
            })
            print(f"[PROXY TEST] {t_res}", flush=True)
        except Exception as e:
            print(f"[PROXY TEST] lỗi: {e!r}", flush=True)
    api("PATCH", "/config/global", port, json=patch_cfg)
    if bigo_cookie and bigo_cookie.strip():
        prof = api("POST", "/credentials/profiles", port, json={
            "platform_id": "platform-bigo",
            "label": "bigo-account",
            "enabled": True,
            "material": {"cookies": bigo_cookie.strip()},
        })
        plat = api("GET", "/config/platforms/platform-bigo", port)
        plat["credential_selection"] = json.dumps({"mode": "fixed", "credential_id": prof["id"]})
        if web_only:  # bỏ luồng kiểu app: trên máy GitHub nó chỉ làm mỗi lần bắt đầu ghi phải chờ hết giờ
            plat["platform_specific_config"] = json.dumps({"native_stream": False})
        plat.pop("cookies", None)
        plat.pop("proxy_config", None)
        api("PUT", "/config/platforms/platform-bigo", port, json=plat)
        print("[AUTH] Đã nạp BIGO_COOKIE (credential profile) cho platform-bigo.", flush=True)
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


def run_record(args, merge_during: bool = False) -> int:
    """Trả về mã thoát: 1 nếu đáng ra phải có video mà không ghi được gì."""
    ids = load_usernames(args.usernames, Path(args.usernames_file))
    save_dir = Path(args.save_dir)
    srec_home = Path(args.srec_home)
    raw_dir = save_dir / "raw"
    raw_dir.mkdir(parents=True, exist_ok=True)
    manual_ids = {u.lower() for u in ids}

    print(
        f"[RECORD] Bắt đầu ghi {args.record_hours:.2f} giờ cho {len(ids)} streamer cố định"
        + (f" + tự quét bù theo điểm khán giả (TARGET_LIVE={args.target_live})" if args.auto_pick else "")
        + "...",
        flush=True,
    )
    merger = Merger(save_dir=save_dir, workers=args.workers) if merge_during else None
    t0 = time.time()
    deadline = t0 + max(args.record_hours, 0.01) * 3600
    proc = None
    cf_host = (args.cf_proxy_host or os.environ.get("CF_PROXY_HOST") or "").strip()
    proxy_url = (args.proxy_url or os.environ.get("PROXY_URL") or "").strip()
    bigo_cookie = (args.bigo_cookie or os.environ.get("BIGO_COOKIE") or "").strip()
    if cf_host and not proxy_url:
        proxy_url = f"http://127.0.0.1:{args.cf_proxy_port}"
    cf_proc = start_cf_proxy_tunnel(cf_host, args.cf_proxy_port) if cf_host else None
    if proxy_url:
        pu = urllib.parse.urlparse(proxy_url)
        print(f"[PROXY] Đang định tuyến rust-srec qua {pu.scheme}://{pu.hostname}:{pu.port}", flush=True)

    if proxy_url and not proxy_works(proxy_url):
        stop_srec(cf_proc)
        annotate("error", "Proxy không ra được Bigo (máy Lenovo tắt/ngủ, chưa chạy lenovo_proxy.py, cloudflared tắt, hoặc PROXY_URL sai "
                          "mật khẩu). Dừng ngay, chưa ghi gì.")
        return 1
    signed_in = cookie_signed_in(bigo_cookie, proxy_url) if bigo_cookie else None
    if signed_in is False:
        annotate("warning", "BIGO_COOKIE đã hết đăng nhập. Hãy đăng nhập lại bigo.tv, lấy uniqid mới và cập nhật secret.")
    elif signed_in:
        print("[AUTH] BIGO_COOKIE còn đăng nhập.", flush=True)
    web_only = bool(signed_in and not proxy_url and os.environ.get("GITHUB_ACTIONS"))

    # --- Theo dõi khán giả & tự tìm acc bù (khi --auto-pick) ---
    view_history: dict[str, list[tuple[float, int]]] = {}
    view_window = 60 * 60
    min_view_span = 8 * 60
    scan_state: dict = {"checked": {}, "auto": []}
    siglip = {"model": None, "proc": None}
    nsfw_pipe = {"pipe": None}
    probe_port = args.port + 2
    pick_activities = {"trò chuyện", "nhảy", "hát"}
    activity_prompts = {
        "trò chuyện":       "a photo of a woman sitting and talking to the camera",
        "hát":              "a photo of a woman singing into a microphone",
        "nhảy":             "a photo of a woman dancing",
        "ngoài trời":       "a photo of a woman outdoors on the street",
        "ăn uống":          "a photo of a woman eating food",
        "chơi nhạc cụ":     "a photo of a woman playing a musical instrument",
        "game":             "a screenshot of a video game",
        "PK/nhiều người":   "a split screen video call with several people",
        "vắng/không người": "an empty room with nobody in it",
    }

    def list_vn_rooms() -> list[dict]:
        from playwright.sync_api import sync_playwright
        tab = '.first-few-list button.country-item[title="Việt Nam"]'
        items = {}
        with sync_playwright() as p:
            b = p.chromium.launch()
            page = b.new_page(viewport={"width": 1366, "height": 900}, locale="vi-VN")

            def on_resp(r):
                if "vedioList" in r.url and "tabType=VN" in r.url:
                    try:
                        for it in r.json()["data"]["data"]:
                            items[str(it["bigo_id"])] = it
                    except Exception:
                        pass

            page.on("response", on_resp)
            page.goto("https://www.bigo.tv/vi/show/", wait_until="domcontentloaded", timeout=60000)
            page.wait_for_selector(tab, timeout=30000)
            page.wait_for_timeout(2000)
            page.locator(tab).click()
            page.wait_for_timeout(4000)
            for _ in range(8):
                page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
                page.wait_for_timeout(2500)
            b.close()
        return [{
            "bigo_id": str(it["bigo_id"]),
            "nickname": (it.get("nick_name") or "").strip(),
            "title": (it.get("room_topic") or "").strip(),
            "viewers": int(it.get("user_count") or 0),
            "gender": str((it.get("data2") or {}).get("gender")),
        } for it in items.values()]

    def track_viewers(rooms: list[dict], now: float):
        max_gap = max(25, args.track_every_min * 2.5) * 60
        for r in rooms:
            h = view_history.get(r["bigo_id"], [])
            if h and now - h[-1][0] > max_gap:
                h = []
            view_history[r["bigo_id"]] = [x for x in h if now - x[0] <= view_window] + [(now, int(r["viewers"]))]
        for k in [k for k, h in view_history.items() if now - h[-1][0] > view_window]:
            del view_history[k]

    def audience_score(history: list[tuple[float, int]]):
        if len(history) < 2 or history[-1][0] - history[0][0] < min_view_span:
            return None
        (t_a, first), (t_b, last) = history[0], history[-1]
        growth = (last - first) / max(first, args.min_viewers, 1) * 1800 / (t_b - t_a)
        keep = last / max(max(v for _, v in history), 1)
        size = min(1.0, last / 500)
        wg, wk, ws = 0.50, 0.35, 0.15
        score = 100 * (wg * min(1.0, max(0.0, growth / 0.5)) + wk * keep + ws * size) / (wg + wk + ws)
        return round(score, 1), round(growth * 100), round(keep * 100)

    def grab_probe_frames(rooms: list[dict], seconds: int = 25, batch: int = 8):
        frame_dir = srec_home.parent / "scan_frames"
        shutil.rmtree(frame_dir, ignore_errors=True)
        frame_dir.mkdir(parents=True, exist_ok=True)
        if signed_in:
            def grab(r):
                img = frame_dir / f"{r['bigo_id']}.jpg"
                return str(img) if web_frame(r["bigo_id"], img, bigo_cookie, proxy_url) else None

            with concurrent.futures.ThreadPoolExecutor(max_workers=4) as ex:
                for r, frame in zip(rooms, ex.map(grab, rooms)):
                    r["frame"] = frame
            return
        home = srec_home.parent / "probe"
        shutil.rmtree(home, ignore_errors=True)
        p_probe = start_srec(Path(args.srec), probe_port, home, home / "out", batch, proxy_url=proxy_url, bigo_cookie=bigo_cookie, web_only=web_only)
        try:
            for i in range(0, len(rooms), batch):
                sids = []
                for r in rooms[i:i + batch]:
                    res = api("POST", "/streamers", probe_port, json={
                        "name": r["bigo_id"], "url": f"https://www.bigo.tv/{r['bigo_id']}", "enabled": True
                    })
                    sids.append(res["id"])
                time.sleep(seconds)
                for sid in sids:
                    api("PUT", f"/streamers/{sid}", probe_port, json={"enabled": False})
                time.sleep(4)
        finally:
            stop_srec(p_probe)
        for r in rooms:
            r["frame"] = None
            pat = f"{r['bigo_id']}-*"
            fl = sorted(
                [f for f in find_raw_segments(home / "out") if os.path.basename(f).lower().startswith(f"{r['bigo_id'].lower()}-")],
                key=os.path.getsize,
            )
            if not fl:
                continue
            dur = media_info(fl[-1])[1]
            img = frame_dir / f"{r['bigo_id']}.jpg"
            subprocess.run(
                ["ffmpeg", "-v", "error", "-y", "-ss", f"{dur / 2:.1f}", "-i", fl[-1],
                 "-frames:v", "1", "-vf", "scale=360:-2", str(img)],
                capture_output=True,
            )
            if img.exists():
                r["frame"] = str(img)
        if not any(r.get("frame") for r in rooms) and (home / "server.out").exists():
            tail = (home / "server.out").read_text(errors="replace")[-800:]
            print(f"[quét bù] ⚠ Không cắt được khung hình nào từ rust-srec probe. Log cuối:\n{tail}", flush=True)
        shutil.rmtree(home, ignore_errors=True)

    def classify_and_filter(rooms: list[dict]):
        import torch
        from PIL import Image
        from transformers import AutoModel, AutoProcessor, pipeline
        if siglip["model"] is None or siglip["proc"] is None:
            siglip["model"] = AutoModel.from_pretrained("google/siglip-base-patch16-224").eval()
            siglip["proc"] = AutoProcessor.from_pretrained("google/siglip-base-patch16-224")
        if nsfw_pipe["pipe"] is None:
            nsfw_pipe["pipe"] = pipeline("image-classification", model="Falconsai/nsfw_image_detection", device=-1)
        keys = list(activity_prompts)
        todo = [r for r in rooms if r.get("frame")]
        print(f"[quét bù] Cắt được khung hình live: {len(todo)}/{len(rooms)} phòng.", flush=True)
        with torch.no_grad():
            for i in range(0, len(todo), 16):
                b = todo[i:i + 16]
                imgs = [Image.open(r["frame"]).convert("RGB") for r in b]
                inp = siglip["proc"](text=list(activity_prompts.values()), images=imgs, return_tensors="pt", padding="max_length")
                for r, img, pr in zip(b, imgs, siglip["model"](**inp).logits_per_image.softmax(-1)):
                    k = int(pr.argmax())
                    r["ai"], r["conf"] = keys[k], round(float(pr[k]), 2)
                    preds = nsfw_pipe["pipe"](img)
                    r["nsfw"] = round(next((float(x["score"]) for x in preds if x["label"].lower() == "nsfw"), 0.0), 2)

    def scan_and_topup(rooms: list[dict]) -> bool:
        live_now = sum(1 for s in streamers(args.port) if s["enabled"] and s.get("state") == "LIVE")
        need = args.target_live - live_now
        slots = args.max_auto - len(scan_state["auto"])
        if need <= 0:
            print(f"[quét bù] Đang ghi {live_now}/{args.target_live} luồng -> đã đủ.", flush=True)
            return True
        if slots <= 0:
            print(f"[quét bù] Đã đạt giới hạn MAX_AUTO ({args.max_auto}).", flush=True)
            return True
        take = min(need, slots)
        now = time.time()
        have_ids = {s["name"].lower() for s in streamers(args.port)}
        fem = [r for r in rooms if r["gender"] == "1"]
        scored, cand = 0, []
        for r in fem:
            res = audience_score(view_history.get(r["bigo_id"], []))
            if res is None:
                continue
            scored += 1
            r["score"], r["growth"], r["keep"] = res
            if (r["viewers"] >= args.min_viewers and r["score"] >= args.min_audience
                    and r["bigo_id"].lower() not in have_ids
                    and r["bigo_id"].lower() not in manual_ids
                    and now - scan_state["checked"].get(r["bigo_id"], 0) > args.recheck_hours * 3600):
                cand.append(r)
        if fem and not scored:
            print(f"[quét bù] Đang ghi {live_now}/{args.target_live} | chưa đủ số liệu 8 phút, sẽ chọn ở lần kế tiếp.", flush=True)
            return False
        cand = sorted(cand, key=lambda r: -r["score"])[:args.top_check]
        print(f"[quét bù] Đang ghi {live_now}/{args.target_live} (thiếu {need}) | xét {len(cand)} phòng điểm khán giả cao nhất...", flush=True)
        if not cand:
            return True
        grab_probe_frames(cand)
        classify_and_filter(cand)
        added = 0
        for r in sorted(cand, key=lambda x: -x["score"]):
            if added >= take:
                break
            scan_state["checked"][r["bigo_id"]] = now
            if not r.get("frame"):
                continue
            if r.get("ai") not in pick_activities or r.get("conf", 0) < args.min_conf:
                continue
            if r.get("nsfw", 0) >= 0.50:
                print(f"   🛡 bỏ qua {r['bigo_id']}: nguy cơ vi phạm chính sách ({r['nsfw']:.2f})", flush=True)
                continue
            add_streamer(r["bigo_id"], args.port, priority="NORMAL")
            scan_state["auto"].append(r["bigo_id"])
            added += 1
            print(
                f"   + DUYỆT {r['bigo_id']:<12} điểm {r['score']:>5} | {r['viewers']:>4} xem, "
                f"tăng {r['growth']:+d}%/30p, giữ {r['keep']}% | {r['ai']} ({r['conf']:.2f}) | {r['nickname'][:24]}",
                flush=True,
            )
        return True

    def ensure_running():
        nonlocal proc
        if healthy(args.port):
            return
        if proc is not None and (srec_home / "server.out").exists():
            tail = (srec_home / "server.out").read_text(errors="replace")[-1200:]
            print(f"⚠ rust-srec đã dừng (mã thoát {proc.poll()}). Log cuối:\n{tail}", flush=True)
        proc = start_srec(Path(args.srec), args.port, srec_home, raw_dir, args.max_concurrent, proxy_url=proxy_url, bigo_cookie=bigo_cookie, web_only=web_only)
        for u in ids:
            add_streamer(u, args.port, priority="HIGH")
        for u in scan_state["auto"]:
            add_streamer(u, args.port, priority="NORMAL")

    next_track = 0.0
    next_scan = 0.0
    blocked_since: float | None = None
    proxy_bad_since: float | None = None
    seen_alive: set[str] = set()
    stop_reason = ""
    kept = 0
    try:
        ensure_running()
        while not STOP_REQUESTED:
            ensure_running()
            if args.auto_pick and time.time() >= next_track:
                try:
                    rooms = list_vn_rooms()
                    track_viewers(rooms, time.time())
                    print(f"[khán giả] Đã ghi nhận {len(rooms)} phòng tab VN (lịch sử {len(view_history)} phòng).", flush=True)
                    next_track = time.time() + args.track_every_min * 60
                    if time.time() >= next_scan and scan_and_topup(rooms):
                        next_scan = time.time() + args.scan_every_min * 60
                except Exception as e:
                    print(f"[quét bù] lỗi: {e!r}", flush=True)
                    next_track = time.time() + args.track_every_min * 60

            if merger:
                try:
                    merger.merge_ready(final=False, quiet_min=args.session_end_min)
                except Exception as e:
                    print(f"[gộp] lỗi: {e!r}", flush=True)

            used = dir_size_gb(save_dir)
            free_gb = shutil.disk_usage(save_dir).free / 1e9
            left = max(int(deadline - time.time()), 0)
            flv_cnt = len(find_raw_segments(raw_dir))
            live, errs, all_s = [], set(), []
            try:
                all_s = streamers(args.port)
                live = [s["name"] for s in all_s if s.get("state") == "LIVE"]
                errs = {s.get("last_error") for s in all_s if s.get("last_error")}
            except Exception as e:
                print(f"[trạng thái] lỗi: {e!r}", flush=True)
            err_txt = f" | lỗi: {next(iter(errs))[:120]}" if errs else ""
            print(
                f"[{datetime.datetime.now(VN):%H:%M:%S}] còn {left // 3600}g{left % 3600 // 60:02d}p"
                f" | dữ liệu {used:.2f}/{args.max_output_gb:.1f} GB | trống {free_gb:.1f} GB"
                f" | {flv_cnt} .flv | LIVE ({len(live)}): {', '.join(live) or '-'}{err_txt}",
                flush=True,
            )
            if time.time() >= deadline:
                print("Hết thời gian ghi (record_hours).", flush=True)
                break
            if proxy_url and not proxy_works(proxy_url, tries=1):
                proxy_bad_since = proxy_bad_since or time.time()
                print("⚠ Proxy không ra được Bigo.", flush=True)
                if args.fail_fast_min > 0 and time.time() - proxy_bad_since >= args.fail_fast_min * 60:
                    stop_reason = f"Proxy mất kết nối hơn {args.fail_fast_min:.0f} phút"
                    break
            else:
                proxy_bad_since = None
            # Chưa có dữ liệu nào: hỏi thẳng Bigo xem có ai live, không dựa vào trạng thái của rust-srec
            is_blocked = False
            if flv_cnt == 0:
                watching = [s["name"] for s in all_s if s["enabled"]] or ids
                on_air = alive_ids(watching)
                if on_air is None:
                    is_blocked = not live and any(("authentication" in e.lower() or "rate_limited" in e.lower()) for e in errs)
                elif on_air:
                    seen_alive |= on_air
                    failing = {s["name"] for s in all_s if s.get("last_error")}
                    # 1-2 người live mà chưa có lỗi thì chờ thêm: có thể vừa lên live hoặc phòng riêng
                    is_blocked = len(on_air) >= 3 or on_air <= failing
                    print(f"⚠ Bigo báo {len(on_air)} người đang live nhưng chưa ghi được file nào: {', '.join(sorted(on_air))}", flush=True)
            if is_blocked:
                blocked_since = blocked_since or time.time()
                if args.fail_fast_min > 0 and time.time() - blocked_since >= args.fail_fast_min * 60:
                    stop_reason = f"Có người live nhưng không ghi được gì suốt {args.fail_fast_min:.0f} phút"
                    break
            else:
                blocked_since = None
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
        reasons = srec_reasons(srec_home / "server.out")
        if reasons:
            print("=== Lý do rust-srec không ghi được (số lần) ===", flush=True)
            for msg, n in reasons:
                print(f"  {n:>4} x {msg}", flush=True)
        stop_srec(proc)
        stop_srec(cf_proc)
        time.sleep(3)
        # Xóa file đoạn rỗng < 10 KB trước khi đóng gói chuyển sang job merge
        for f in find_raw_segments(raw_dir):
            if os.path.getsize(f) < 10_000:
                os.remove(f)
            else:
                kept += 1
        print(f"[RECORD] Hoàn tất: còn {kept} file video thô (.flv/.ts) hợp lệ ({dir_size_gb(raw_dir):.2f} GB).", flush=True)
        if merger:
            merger.cleanup()

    if kept or glob.glob(str(save_dir / "*.mp4")):
        if stop_reason:
            annotate("warning", f"{stop_reason}: dừng sớm, giữ lại phần đã ghi.")
        return 0
    if STOP_REQUESTED:
        return 0
    if not (stop_reason or seen_alive):
        annotate("warning", "Không có video: không ai trong danh sách live trong lúc ghi.")
        return 0
    why = f" Lỗi chính: {reasons[0][0]}." if reasons else ""
    if not proxy_url and not bigo_cookie:
        hint = " Máy GitHub bị Bigo từ chối nếu thiếu cả hai secret BIGO_COOKIE và CF_PROXY_HOST/PROXY_URL."
    elif signed_in is False:
        hint = " BIGO_COOKIE đã hết đăng nhập, hãy cập nhật secret."
    else:
        hint = " Kiểm tra lại BIGO_COOKIE và proxy."
    who = f" ({len(seen_alive)} người live: {', '.join(sorted(seen_alive))})" if seen_alive else ""
    annotate("error", f"{stop_reason or 'Có người live nhưng không ghi được video nào'}{who}.{why}{hint}")
    return 1


def run_merge(args):
    save_dir = Path(args.save_dir)
    raw_dir = save_dir / "raw"
    flvs = find_raw_segments(raw_dir)
    print(f"[MERGE] Tìm thấy {len(flvs)} đoạn video thô (.flv/.ts) cần gộp (workers={args.workers})...", flush=True)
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
    ap.add_argument("--max-output-gb", type=float, default=14.0)
    ap.add_argument("--min-free-gb", type=float, default=2.0)
    ap.add_argument("--zip-part-gb", type=float, default=1.8)
    ap.add_argument("--session-end-min", type=int, default=5)
    ap.add_argument("--check-every", type=int, default=180)
    ap.add_argument("--port", type=int, default=12555)
    ap.add_argument("--max-concurrent", type=int, default=40)
    ap.add_argument("--workers", type=int, default=min(4, os.cpu_count() or 2))
    ap.add_argument("--auto-pick", action="store_true", help="Tự quét tab VN chọn acc bù theo điểm khán giả khi thiếu luồng")
    ap.add_argument("--target-live", type=int, default=20)
    ap.add_argument("--scan-every-min", type=int, default=30)
    ap.add_argument("--track-every-min", type=int, default=10)
    ap.add_argument("--top-check", type=int, default=35)
    ap.add_argument("--max-auto", type=int, default=50)
    ap.add_argument("--min-viewers", type=int, default=30)
    ap.add_argument("--min-audience", type=float, default=40.0)
    ap.add_argument("--min-conf", type=float, default=0.45)
    ap.add_argument("--recheck-hours", type=float, default=3.0)
    ap.add_argument("--fail-fast-min", type=float, default=12.0, help="Tự dừng sớm nếu có người live mà không ghi được gì, hoặc proxy chết, liên tục N phút (0 = tắt)")
    ap.add_argument("--proxy-url", default="", help="Proxy URL (vd http://user:pass@127.0.0.1:8888; mặc định đọc từ env PROXY_URL)")
    ap.add_argument("--cf-proxy-host", default="", help="Cloudflare Tunnel TCP hostname (vd proxy.tamanhluxury.com; đọc từ env CF_PROXY_HOST)")
    ap.add_argument("--cf-proxy-port", type=int, default=8888, help="Cổng cục bộ cho cloudflared access tcp")
    ap.add_argument("--bigo-cookie", default="", help="Cookie đăng nhập Bigo (uniqid=...; mặc định đọc từ env BIGO_COOKIE)")
    args = ap.parse_args()

    signal.signal(signal.SIGTERM, _on_signal)
    signal.signal(signal.SIGINT, _on_signal)

    if args.mode == "record":
        if not args.srec:
            raise SystemExit("Thiếu --srec cho --mode record")
        sys.exit(run_record(args, merge_during=False))
    elif args.mode == "merge":
        run_merge(args)
    else:
        if not args.srec:
            raise SystemExit("Thiếu --srec cho --mode all")
        code = run_record(args, merge_during=True)
        args.make_zips = bool(args.zip_dir)
        run_merge(args)
        sys.exit(code)


if __name__ == "__main__":
    main()
