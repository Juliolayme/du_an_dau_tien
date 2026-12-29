"""Kiểm thử thông báo đẩy: chống spam, lưu/xoá subscription, khoá VAPID."""
import base64
import json
import os
import sys
import threading
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "vps"))
import push  # noqa: E402
import review_store as rs  # noqa: E402
import youtube_upload as yt  # noqa: E402

EP = "https://web.push.apple.com/abc"
P256 = base64.urlsafe_b64encode(b"\x04" + b"k" * 64).decode().rstrip("=")
AUTH = base64.urlsafe_b64encode(b"a" * 16).decode().rstrip("=")
H = 3600


class Env:
    def __init__(self, tmp_path):
        self.store = push.PushStore(tmp_path / "push.db")
        self.percent, self.month, self.free, self.min_free = 10, "2026-01", 50, 2
        self.waiting, self.job = 0, None
        self.codes, self.sent, self.logs = {}, [], []
        self.n = push.Notifier(self.store, tmp_path / "vapid.json", "https://x.example",
                               lambda: (self.percent, self.month, self.free, self.min_free, self.waiting, self.job), self.logs.append, self.send)
        self.n._vapid = {"private_key": "x", "public_key": "y"}

    def send(self, sub, payload, _vapid, _subject):
        code = self.codes.get(sub["endpoint"], 201)
        code = code.pop(0) if isinstance(code, list) else code
        if code < 300:
            self.sent.append(json.loads(payload))
        return code

    def check(self, now):
        self.sent.clear()
        self.n.check(now)
        return [m["title"] for m in self.sent]


@pytest.fixture
def env(tmp_path):
    e = Env(tmp_path)
    e.store.subscribe(EP, P256, AUTH)
    return e


# ---------- Chống spam ----------
def test_bandwidth_each_level_once_per_month(env):
    assert env.check(0) == []
    env.percent = 70
    assert "70%" in env.check(1)[0] and env.sent[0]["tab"] == "bandwidth"
    assert env.check(100 * H) == []
    env.percent = 95
    assert "90%" in env.check(101 * H)[0]
    assert env.check(300 * H) == []
    env.month = "2026-02"
    env.percent = 71
    assert "70%" in env.check(301 * H)[0]


def test_jump_straight_past_90_sends_only_one(env):
    env.percent = 92
    assert len(env.check(0)) == 1
    env.percent = 89  # đổi hạn mức làm % tụt xuống: không báo lại mốc 70
    assert env.check(1) == []


def test_no_quota_never_alerts(env):
    env.percent = None
    assert env.check(0) == []


def test_disk_at_most_once_per_6_hours(env):
    env.free = 4
    assert "sắp đầy" in env.check(0)[0]
    env.free = 6
    assert env.check(1) == []
    env.free = 4  # dao động quanh ngưỡng
    assert env.check(6 * H - 1) == []
    assert len(env.check(6 * H)) == 1


def test_disk_critical_is_not_blocked_by_earlier_warning(env):
    env.free = 4
    env.check(0)
    env.free = 1
    assert "gần đầy" in env.check(60)[0]
    env.free = 3
    assert env.check(120) == []
    env.free = 1
    assert env.check(5 * H) == []


def test_limits_survive_restart(env, tmp_path):
    env.percent = 75
    env.check(0)
    again = Env(tmp_path)
    again.percent = 75
    assert again.check(H) == []


def test_alert_not_consumed_until_a_device_receives_it(env):
    env.percent = 75
    env.codes[EP] = 500
    assert env.check(0) == []
    env.store.unsubscribe(EP)
    assert env.check(1) == []
    env.codes.clear()
    env.store.subscribe(EP, P256, AUTH)
    assert len(env.check(2)) == 1


def test_long_queue_alerts_over_50_once_per_6_hours(env):
    env.waiting = 50
    assert env.check(0) == []
    env.waiting = 51
    assert "Hàng đợi" in env.check(1)[0]
    env.waiting = 292
    assert env.check(5 * H) == []
    assert len(env.check(6 * H + 1)) == 1


def test_slow_job_alerts_once_per_job(env):
    env.job = ("Ghép a.mp4", 1000)
    assert env.check(1000 + 2 * H) == []
    assert "2 giờ" in env.check(1001 + 2 * H)[0] and env.sent[0]["body"] == "Ghép a.mp4"
    assert env.check(1000 + 20 * H) == []
    env.job = ("Ghép b.mp4", 1000 + 20 * H)
    assert len(env.check(1000 + 23 * H)) == 1


# ---------- Subscription ----------
def test_subscribe_is_idempotent_and_persistent(env, tmp_path):
    other = base64.urlsafe_b64encode(b"b" * 16).decode()
    env.store.subscribe(EP, P256, other)
    assert push.PushStore(tmp_path / "push.db").subscriptions() == [{"endpoint": EP, "keys": {"p256dh": P256, "auth": other}}]
    env.store.unsubscribe(EP)
    env.store.unsubscribe(EP)
    assert env.store.subscriptions() == []


@pytest.mark.parametrize("endpoint,p256dh,auth", [
    ("http://web.push.apple.com/x", P256, AUTH), ("https://127.0.0.1/x", P256, AUTH),
    ("https://evilpush.apple.com.example/x", P256, AUTH), ("https://evilfcm.googleapis.com/x", P256, AUTH),
    (EP, "abc", AUTH), (EP, P256, ""),
])
def test_invalid_subscription_rejected(env, endpoint, p256dh, auth):
    with pytest.raises(ValueError):
        env.store.subscribe(endpoint, p256dh, auth)


@pytest.mark.parametrize("code,kept", [(404, False), (410, False), (403, True), (429, True), (500, True), (0, True)])
def test_only_expired_subscriptions_are_removed(env, code, kept):
    good = "https://fcm.googleapis.com/ok"
    env.store.subscribe(good, P256, AUTH)
    env.codes[EP] = code
    assert env.n.deliver("t", "b", "review", "x") == (1, 2)
    assert (EP in [s["endpoint"] for s in env.store.subscriptions()]) is kept
    assert good in [s["endpoint"] for s in env.store.subscriptions()]


def test_one_broken_device_does_not_block_others(env):
    good = "https://fcm.googleapis.com/ok"
    env.store.subscribe(good, P256, AUTH)
    env.codes[EP] = "hỏng"  # so sánh với số sẽ ném TypeError
    assert env.n.deliver("t", "b", "review", "x") == (1, 2)


def test_temporary_error_is_retried(env, monkeypatch):
    stop = threading.Event()
    monkeypatch.setattr(stop, "wait", lambda _t: False)
    env.codes[EP] = [503, 0, 201]
    assert env.n.deliver("t", "b", "review", "x", stop=stop) == (1, 1)


# ---------- Kết quả đăng YouTube ----------
@pytest.mark.parametrize("error,word", [(None, "https://youtu.be/abc"), (yt.QuotaExceeded(), "hôm sau"), (yt.UploadFailed("hỏng"), "hỏng")])
def test_youtube_result_notifies_once(tmp_path, monkeypatch, error, word):
    import datetime

    store = rs.ReviewStore(tmp_path)
    f = store.review_dir / "a.mp4"
    f.write_bytes(b"x")
    vid = store.add_video(f, "u", "Nick", "2026-01-01", datetime.datetime.now(rs.VN), 1)
    store.approve(vid, "T", "", [])

    def upload(*_a, **_k):
        if error:
            raise error
        return {"id": "abc"}

    monkeypatch.setattr(yt, "upload", upload)
    got = []
    yt.process(store, store.claim_next(), lambda _m: None, threading.Event(), lambda *_: None, notify=lambda *a: got.append(a))
    assert len(got) == 1 and word in got[0][1]


# ---------- Khoá VAPID & pywebpush thật ----------
def test_vapid_created_once_with_private_permissions(tmp_path):
    pytest.importorskip("cryptography")
    f = tmp_path / "secrets" / "vapid.json"
    first = push.load_vapid(f)
    assert f.stat().st_mode & 0o777 == 0o600
    os.chmod(f, 0o644)
    assert push.load_vapid(f) == first
    assert f.stat().st_mode & 0o777 == 0o600
    f.write_text("{hỏng")
    with pytest.raises(ValueError):
        push.load_vapid(f)


def test_real_pywebpush_request(tmp_path, monkeypatch):
    pytest.importorskip("pywebpush")
    import requests

    device = push.load_vapid(tmp_path / "device.json")  # khoá P-256 hợp lệ thay cho điện thoại
    sub = {"endpoint": EP, "keys": {"p256dh": device["public_key"], "auth": AUTH}}
    calls, resp = [], requests.Response()
    monkeypatch.setattr(requests, "post", lambda url, **kw: calls.append((url, kw)) or resp)
    vapid = push.load_vapid(tmp_path / "vapid.json")
    for code in (201, 410):
        resp.status_code = code
        assert push.send_webpush(sub, "bí mật", vapid, "https://x.example") == code
    url, kw = calls[0]
    token = kw["headers"]["authorization"].split("t=")[1].split(",")[0].split(".")[1]
    claims = json.loads(base64.urlsafe_b64decode(token + "=="))
    assert (url, claims["aud"], claims["sub"]) == (EP, "https://web.push.apple.com", "https://x.example")
    assert "bí mật".encode() not in kw["data"]
