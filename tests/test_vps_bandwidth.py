"""Kiểm thử đếm băng thông: reboot, qua ngày/tháng, dự báo (chỉ cần thư viện chuẩn)."""
import datetime
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "vps"))
import bandwidth as bw  # noqa: E402

GB = 10**9


def ts(s):
    return datetime.datetime.fromisoformat(s).replace(tzinfo=bw.VN).timestamp()


class Kernel:
    def __init__(self):
        self.v = {"iface": "ens5", "rx": 50 * GB, "tx": 5 * GB, "boot": "a", "boot_ts": ts("2025-12-01T00:00:00")}

    def __call__(self):
        return dict(self.v)

    def set(self, rx, tx, **kw):
        self.v.update(rx=rx * GB, tx=tx * GB, **kw)


@pytest.fixture
def k():
    return Kernel()


def make(tmp_path, k, quota=1536):
    return bw.BandwidthMeter(tmp_path / "bandwidth.json", quota, read=k)


def test_first_sample_is_baseline_then_counts_deltas(tmp_path, k):
    m = make(tmp_path, k)
    t = ts("2026-01-10T10:00:00")
    m.sample(t)
    k.set(52, 6)
    s = m.summary(t + 60)
    assert s["today"] == {"in_gb": 2.0, "out_gb": 1.0, "total_gb": 3.0}
    assert s["month"] == s["today"]
    assert s["days"][-1]["total_gb"] == 3.0 and s["days"][0]["total_gb"] is None and len(s["days"]) == 30


@pytest.mark.parametrize("rx,tx", [(1, 1), (90, 20)])  # sau reboot, bộ đếm có thể đã vượt cả số cũ
def test_reboot_continues_from_saved_file(tmp_path, k, rx, tx):
    m = make(tmp_path, k)
    t = ts("2026-01-10T10:00:00")
    m.sample(t)
    k.set(52, 6)
    m.sample(t + 300, save=True)
    k.set(rx, tx, boot="b", boot_ts=t + 400)
    s = make(tmp_path, k).summary(t + 500)
    assert (s["today"]["in_gb"], s["today"]["out_gb"]) == (2 + rx, 1 + tx)


def test_service_restart_without_reboot_does_not_lose_or_double_count(tmp_path, k):
    m = make(tmp_path, k)
    t = ts("2026-01-10T10:00:00")
    m.sample(t, save=True)
    k.set(51, 5)
    m.sample(t + 30)  # chưa kịp ghi đĩa
    k.set(53, 5)
    assert make(tmp_path, k).summary(t + 60)["today"]["in_gb"] == 3.0


def test_interval_across_midnight_and_month_is_split(tmp_path, k):
    m = make(tmp_path, k)
    m.sample(ts("2026-01-31T23:00:00"))
    k.set(54, 5)
    s = m.summary(ts("2026-02-01T03:00:00"))
    assert s["days"][-2]["in_gb"] == 1.0 and s["today"]["in_gb"] == 3.0
    assert s["month"]["in_gb"] == 3.0  # tháng mới chỉ tính phần sau 0:00 giờ VN


def test_interface_change_takes_new_baseline(tmp_path, k):
    m = make(tmp_path, k)
    t = ts("2026-01-10T10:00:00")
    m.sample(t)
    k.set(900, 900, iface="wg0")
    assert m.summary(t + 60)["today"]["total_gb"] == 0


def test_percent_and_forecast(tmp_path, k):
    m = make(tmp_path, k, quota=1000)
    m.sample(ts("2025-12-31T00:00:00"))
    m.sample(ts("2026-01-01T00:00:00"))
    k.set(130, 25)  # 100 GB trong 10 ngày đầu của tháng 31 ngày
    s = m.summary(ts("2026-01-11T00:00:00"))
    assert (s["percent"], s["forecast_gb"], s["forecast_percent"]) == (10.0, 310.0, 31.0)


def test_forecast_starts_from_first_measurement(tmp_path, k):
    m = make(tmp_path, k)
    t = ts("2026-01-30T00:00:00")
    m.sample(t)
    assert m.summary(t + 60)["forecast_gb"] is None  # chưa đủ dữ liệu
    k.set(60, 5)
    assert m.summary(ts("2026-01-31T00:00:00"))["forecast_gb"] == 20.0


def test_no_quota_and_corrupt_file(tmp_path, k):
    (tmp_path / "bandwidth.json").write_text("{hỏng")
    m = make(tmp_path, k, quota=0)
    m.sample(ts("2026-01-10T10:00:00"), save=True)
    assert m.summary(ts("2026-01-10T12:00:00"))["percent"] is None
    assert json.loads((tmp_path / "bandwidth.json").read_text())["last"]["iface"] == "ens5"


def test_default_interface_picks_lowest_metric(tmp_path):
    f = tmp_path / "route"
    f.write_text("Iface Destination Gateway Flags RefCnt Use Metric Mask MTU Window IRTT\n"
                 "docker0 000011AC 0 1 0 0 0 0000FFFF 0 0 0\n"
                 "wlan0 00000000 0 3 0 0 600 00000000 0 0 0\n"
                 "ens5 00000000 0 3 0 0 100 00000000 0 0 0\n")
    assert bw.default_interface(str(f)) == "ens5"
