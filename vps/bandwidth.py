"""Đếm băng thông của cả máy từ bộ đếm kernel, cộng dồn theo ngày (giờ Việt Nam) và bền qua reboot.

Số đo gồm mọi thứ chạy trên máy (kể cả proxy Squid), không riêng phần ghi hình. 1 GB = 10^9 byte.
"""
import datetime
import json
import os
import threading
import time
from pathlib import Path
from zoneinfo import ZoneInfo

VN = ZoneInfo("Asia/Ho_Chi_Minh")
KEEP_DAYS = 400
MIN_FORECAST_SEC = 3600  # đo chưa đủ 1 giờ thì chưa dự báo


def default_interface(route_file: str = "/proc/net/route") -> str | None:
    """Interface của default route (metric nhỏ nhất)."""
    best = None
    try:
        for line in Path(route_file).read_text().splitlines()[1:]:
            f = line.split()
            if len(f) >= 8 and f[1] == "00000000" and f[7] == "00000000":
                best = min(best or (int(f[6]), f[0]), (int(f[6]), f[0]))
    except OSError:
        pass
    return best[1] if best else None


def read_kernel() -> dict | None:
    """Số hiện tại: interface, rx, tx, mã lần boot và thời điểm boot."""
    iface = default_interface()
    if not iface:
        return None
    try:
        stats = Path("/sys/class/net") / iface / "statistics"
        return {
            "iface": iface,
            "rx": int((stats / "rx_bytes").read_text()),
            "tx": int((stats / "tx_bytes").read_text()),
            "boot": Path("/proc/sys/kernel/random/boot_id").read_text().strip(),
            "boot_ts": time.time() - float(Path("/proc/uptime").read_text().split()[0]),
        }
    except (OSError, ValueError):
        return None


def _day_start(d: datetime.date) -> float:
    return datetime.datetime.combine(d, datetime.time(), VN).timestamp()


def _day(ts: float) -> datetime.date:
    return datetime.datetime.fromtimestamp(ts, VN).date()


class BandwidthMeter:
    def __init__(self, path: Path, quota_gb: float, read=read_kernel):
        self.path, self.quota_gb, self.read = Path(path), quota_gb, read
        self.lock = threading.Lock()
        self.state = {"since": None, "last": None, "days": {}}
        if self.path.exists():
            try:
                s = json.loads(self.path.read_text(encoding="utf-8"))
                self.state = {"since": s["since"], "last": s["last"], "days": dict(s["days"])}
            except (OSError, ValueError, KeyError, TypeError):
                self.path.replace(self.path.with_suffix(".json.bad"))
                print(f"⚠ {self.path} bị hỏng, đếm băng thông lại từ đầu", flush=True)

    def sample(self, now: float | None = None, save: bool = False):
        """Cộng phần tăng từ lần đọc trước; save=True thì ghi xuống đĩa."""
        now = time.time() if now is None else now
        with self.lock:
            cur = self.read()
            if cur:
                last = self.state["last"]
                if last is None:
                    self.state["since"] = now  # lần đầu chỉ lấy mốc: không rõ số cũ thuộc ngày nào
                else:
                    start = last["ts"]
                    if cur["boot"] != last["boot"]:
                        base, start = (0, 0), max(start, cur["boot_ts"])  # reboot: bộ đếm chạy lại từ 0
                    elif cur["iface"] != last["iface"]:
                        base = (cur["rx"], cur["tx"])  # đổi card mạng: lấy mốc mới
                    elif cur["rx"] < last["rx"] or cur["tx"] < last["tx"]:
                        base = (0, 0)  # card được tạo lại
                    else:
                        base = (last["rx"], last["tx"])
                    self._add(start, now, cur["rx"] - base[0], cur["tx"] - base[1])
                self.state["last"] = {k: cur[k] for k in ("iface", "rx", "tx", "boot")} | {"ts": now}
            if save and self.state["last"]:
                tmp = self.path.with_suffix(".json.tmp")
                tmp.write_text(json.dumps(self.state), encoding="utf-8")
                os.replace(tmp, self.path)  # mất điện giữa chừng không làm hỏng file

    def _add(self, start: float, end: float, rx: int, tx: int):
        """Chia theo tỉ lệ thời gian nếu khoảng đo vắt qua 0:00 (vd dịch vụ tắt vài ngày)."""
        days, first, last = self.state["days"], _day(min(start, end)), _day(end)
        n = (last - first).days
        left_rx, left_tx, span = rx, tx, end - start
        for i in range(n + 1):
            d = first + datetime.timedelta(days=i)
            if i == n:
                part_rx, part_tx = left_rx, left_tx
            else:
                ratio = (_day_start(d + datetime.timedelta(days=1)) - max(start, _day_start(d))) / span
                part_rx, part_tx = int(rx * ratio), int(tx * ratio)
            v = days.setdefault(d.isoformat(), [0, 0])
            v[0] += part_rx
            v[1] += part_tx
            left_rx -= part_rx
            left_tx -= part_tx
        for k in sorted(days)[:-KEEP_DAYS]:
            del days[k]

    def summary(self, now: float | None = None) -> dict:
        now = time.time() if now is None else now
        self.sample(now)
        with self.lock:
            days = {k: tuple(v) for k, v in self.state["days"].items()}
            since = self.state["since"]
            iface = (self.state["last"] or {}).get("iface")
        today = _day(now)
        month_start = today.replace(day=1)
        month_end = (month_start + datetime.timedelta(days=32)).replace(day=1)

        def gb(rx, tx):
            return {"in_gb": round(rx / 1e9, 2), "out_gb": round(tx / 1e9, 2), "total_gb": round((rx + tx) / 1e9, 2)}

        in_month = [v for k, v in days.items() if month_start.isoformat() <= k < month_end.isoformat()]
        rx, tx = sum(v[0] for v in in_month), sum(v[1] for v in in_month)
        used = (rx + tx) / 1e9
        forecast = None
        if since is not None:
            elapsed = now - max(since, _day_start(month_start))
            if elapsed >= MIN_FORECAST_SEC:
                forecast = used + used / elapsed * (_day_start(month_end) - now)

        def pct(x):
            return round(x / self.quota_gb * 100, 1) if self.quota_gb > 0 and x is not None else None

        history = []
        for i in range(29, -1, -1):
            d = today - datetime.timedelta(days=i)
            measured = since is not None and d >= _day(since)
            history.append({"day": d.isoformat(), **(gb(*days.get(d.isoformat(), (0, 0))) if measured else
                                                     {"in_gb": None, "out_gb": None, "total_gb": None})})
        return {
            "interface": iface, "since": since, "scope": "whole_machine",
            "today": gb(*days.get(today.isoformat(), (0, 0))), "month": gb(rx, tx),
            "quota_gb": self.quota_gb, "percent": pct(used),
            "forecast_gb": None if forecast is None else round(forecast, 1), "forecast_percent": pct(forecast),
            "days": history,
        }

    def run(self, stop: threading.Event, log):
        """Đọc mỗi 30 giây, ghi đĩa mỗi 5 phút và khi dừng."""
        n, failing = 0, False
        while True:
            stopping = stop.is_set()
            try:
                self.sample(save=stopping or n % 10 == 0)
                failing = False
            except Exception as e:
                if not failing:
                    log(f"⚠ Lỗi đo băng thông: {e!r}")
                failing = True
            if stopping:
                return
            n += 1
            stop.wait(30)
