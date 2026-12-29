"""Kiểm thử API của VPS Web Dashboard (đăng nhập, quản lý streamer, cấu hình) ở chế độ offline."""
import importlib
import sys

import pytest

fastapi = pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402


def test_web_dashboard_auth_crud_and_settings(tmp_path, monkeypatch):
    monkeypatch.setenv("ADMIN_PASSWORD", "secret123")
    monkeypatch.setenv("WORK_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("USERNAMES_FILE", str(tmp_path / "usernames.txt"))
    monkeypatch.setenv("SREC_HOME", str(tmp_path / "srec"))
    monkeypatch.setenv("DISABLE_SREC", "1")
    monkeypatch.setenv("YT_SECRETS_DIR", str(tmp_path / "secrets"))
    monkeypatch.setenv("RCLONE_CONFIG", str(tmp_path / "no_rclone.conf"))

    sys.modules.pop("web_app", None)
    sys.path.insert(0, str(tmp_path.parent))
    import vps.web_app as web_app

    importlib.reload(web_app)

    with TestClient(web_app.app, base_url="https://testserver") as client:  # cookie Secure cần HTTPS
        # Chưa đăng nhập -> bị chặn 401
        assert client.get("/api/status").status_code == 401
        assert client.get("/api/me").json()["authenticated"] is False
        assert client.get("/api/bandwidth").status_code == 401

        # File PWA mở không cần đăng nhập, API thông báo thì cần
        for path, kind in [("/manifest.webmanifest", "application/manifest+json"), ("/sw.js", "text/javascript"),
                           ("/offline.html", "text/html"), ("/icons/icon-180.png", "image/png"),
                           ("/icons/icon-192.png", "image/png"), ("/icons/icon-512.png", "image/png"),
                           ("/apple-touch-icon.png", "image/png")]:
            r = client.get(path)
            assert r.status_code == 200 and r.headers["content-type"].startswith(kind), path
        assert "bigo-__VERSION__" not in client.get("/sw.js").text
        for method, path in [("GET", "key"), ("POST", "subscribe"), ("POST", "unsubscribe"), ("POST", "test")]:
            assert client.request(method, f"/api/push/{path}", json={"endpoint": "x", "keys": {"p256dh": "", "auth": ""}}).status_code == 401

        # Sai mật khẩu -> 401
        assert client.post("/api/login", json={"password": "wrong"}).status_code == 401

        # Đúng mật khẩu -> 200
        r = client.post("/api/login", json={"password": "secret123"})
        assert r.status_code == 200 and "secure" in r.headers["set-cookie"].lower()
        r = client.get("/api/bandwidth")
        assert r.status_code == 200 and r.json()["quota_gb"] == 1536 and len(r.json()["days"]) == 30
        assert client.get("/api/me").json()["authenticated"] is True

        bad = {"endpoint": "https://127.0.0.1/x", "keys": {"p256dh": "a", "auth": "b"}}
        assert client.post("/api/push/subscribe", json=bad).status_code == 400
        assert client.post("/api/push/test").json() == {"sent": 0, "total": 0}

        # Trang chủ HTML tải được
        r = client.get("/")
        assert r.status_code == 200 and "Bigo Live VPS Dashboard" in r.text

        # Thêm nhiều streamer (kể cả URL và trùng lặp)
        r = client.post(
            "/api/streamers",
            json={"usernames": "tho_pali2\nhttps://www.bigo.tv/1148833092\ntho_pali2", "priority": "HIGH", "note": "dance"},
        )
        assert r.status_code == 200
        assert r.json()["added"] == ["tho_pali2", "1148833092"]

        items = client.get("/api/streamers").json()["items"]
        assert {x["id"] for x in items} == {"tho_pali2", "1148833092"}
        assert items[0]["note"] == "dance"

        # Tắt 1 streamer & cập nhật ghi chú
        assert client.patch("/api/streamers/tho_pali2", json={"enabled": False, "note": "tạm nghỉ"}).status_code == 200
        items = {x["id"]: x for x in client.get("/api/streamers").json()["items"]}
        assert items["tho_pali2"]["enabled"] is False
        assert items["tho_pali2"]["note"] == "tạm nghỉ"

        # Xóa streamer
        assert client.delete("/api/streamers/tho_pali2").status_code == 200
        assert [x["id"] for x in client.get("/api/streamers").json()["items"]] == ["1148833092"]

        # Đọc & cập nhật cấu hình
        r = client.put("/api/settings", json={"clip_sec": 60, "dance_weight": 0.8, "shorts_only": True})
        assert r.status_code == 200
        assert r.json()["clip_sec"] == 60
        assert r.json()["dance_weight"] == 0.8
        assert r.json()["shorts_only"] is True

        # Video duyệt: mọi endpoint mới đều cần đăng nhập, xem trước hỗ trợ Range
        monkeypatch.setenv("YT_SECRETS_DIR", str(tmp_path / "secrets"))
        f = web_app.mgr.store.review_dir / "v.mp4"
        f.write_bytes(bytes(range(100)))
        import datetime
        vid = web_app.mgr.store.add_video(f, "u1", "Nick", "2026-01-02", datetime.datetime.now(web_app.VN), 60)
        web_app.mgr.store.finish_clips(vid)
        assert client.get("/api/status").json()["today"]["videos"] == 1
        item = client.get("/api/review").json()["items"][0]
        assert item["status"] == "pending" and "upload_uri" not in item
        r = client.get(f"/api/review/{vid}/video", headers={"Range": "bytes=10-19"})
        assert r.status_code == 206 and r.content == bytes(range(10, 20))
        body = {"title": "T", "description": "", "tags": []}
        assert client.post(f"/api/review/{vid}/approve", json=body).status_code == 409  # chưa có secrets
        assert client.post("/api/review/999/reject").status_code == 404

        client.post("/api/logout")
        for method, path in [("GET", "/api/review"), ("GET", f"/api/review/{vid}/video"),
                             ("POST", f"/api/review/{vid}/approve"), ("POST", f"/api/review/{vid}/reject")]:
            assert client.request(method, path, json=body).status_code == 401
        assert f.exists()

        client.post("/api/login", json={"password": "secret123"})
        assert client.post(f"/api/review/{vid}/reject").json()["status"] == "rejected"
        assert not f.exists()
        assert client.post(f"/api/review/{vid}/reject").status_code == 409


def test_hold_disables_idle_streamers_but_not_recording_ones(monkeypatch):
    import vps.web_app as web_app

    rv, calls = web_app.rv, []
    have = [
        {"id": "1", "name": "Rec", "enabled": True, "priority": "HIGH"},
        {"id": "2", "name": "Idle", "enabled": True, "priority": "HIGH"},
    ]
    monkeypatch.setattr(rv, "streamers", lambda _port: have)
    monkeypatch.setattr(rv, "api", lambda method, path, port, **kw: calls.append((method, path, kw.get("json"))))
    wanted = {"Rec": (True, "HIGH"), "Idle": (True, "HIGH")}
    rv.sync_streamers(wanted, 1, hold=True, recording={"rec"})
    assert calls == [("PUT", "/streamers/2", {"enabled": False, "priority": "HIGH"})]

    # Hết ngày: bật lại
    calls.clear()
    have[1]["enabled"] = False
    rv.sync_streamers(wanted, 1)
    assert calls == [("PUT", "/streamers/2", {"enabled": True, "priority": "HIGH"})]


@pytest.fixture
def vip(tmp_path, monkeypatch):
    """Manager với 1 VIP, 1 HIGH, 1 NORMAL và rust-srec giả."""
    for k, v in {"WORK_DIR": tmp_path / "data", "USERNAMES_FILE": tmp_path / "u.txt", "MAX_VIDEOS_PER_DAY": 0,
                 "YT_SECRETS_DIR": tmp_path / "secrets"}.items():
        monkeypatch.setenv(k, str(v))
    import vps.web_app as web_app

    m = web_app.Manager()
    (tmp_path / "u.txt").write_text("v1\nh1\nn1\n")
    m.meta = {k: {"enabled": True, "priority": p, "note": ""} for k, p in (("v1", "VIP"), ("n1", "NORMAL"))}
    m.disk.update = lambda *_: False
    srec = {k: {"id": k, "name": k, "enabled": True, "priority": "HIGH", "state": "LIVE"} for k in ("v1", "h1", "n1")}

    def api(method, path, port, json=None, **_kw):
        if path == "/templates":
            return {"items": [{"id": "T", "name": web_app.rv.VIP_TEMPLATE}]}
        if method == "PUT":
            srec[path.rsplit("/", 1)[1]].update(json)

    monkeypatch.setattr(web_app.rv, "healthy", lambda _p: True)
    monkeypatch.setattr(web_app.rv, "streamers", lambda _p: list(srec.values()))
    monkeypatch.setattr(web_app.rv, "api", api)

    def record(*names):
        for n in names:
            (m.raw_dir / f"{n}-20260102-100000-x.flv").write_bytes(b"x")

    return m, srec, record


def enabled(srec):
    return {k for k, s in srec.items() if s["enabled"]}


def test_vip_ignores_daily_limit_and_owns_reserved_slots(vip):
    m, srec, _ = vip
    m.max_videos = 1
    m.store.count_video()
    m.apply_limits()
    assert enabled(srec) == {"v1"}
    m.sync_all_streamers()
    assert srec["v1"]["priority"] == "HIGH" and srec["v1"]["template_id"] == "T"
    assert srec["h1"]["priority"] == srec["n1"]["priority"] == "NORMAL"

    m.max_videos = 0
    m.update_streamer("v1", priority="HIGH")  # bỏ VIP: trả lại như cũ
    assert srec["v1"]["template_id"] is None
    assert (srec["h1"]["priority"], srec["n1"]["priority"]) == ("HIGH", "NORMAL")


def test_low_disk_cuts_everyone_except_vip(vip):
    m, srec, record = vip
    record("h1", "n1")
    m.disk.update = lambda *_: True
    m.apply_limits()
    assert enabled(srec) == {"v1"}  # cắt cả phiên đang ghi
    m.meta["v1"]["priority"] = "HIGH"  # không có VIP nào
    m.apply_limits()
    assert enabled(srec) == set()
    m.disk.update = lambda *_: False
    m.apply_limits()
    assert enabled(srec) == {"v1", "h1", "n1"}


def test_full_slots_cut_one_normal_for_waiting_vip(vip):
    m, srec, record = vip
    record("h1", "n1", "x1")
    m.settings["max_concurrent"] = 1  # tổng 3 luồng kể cả 2 luồng riêng, đã đầy
    m.apply_limits()
    assert enabled(srec) == {"v1", "h1"}
    record("v1")
    m.apply_limits()
    assert enabled(srec) == {"v1", "h1", "n1"}  # VIP ghi được rồi thì trả chỗ lại


def test_vip_live_but_unrecordable_does_not_cut_when_slots_free(vip):
    m, srec, record = vip
    record("h1", "n1")
    m.apply_limits()
    assert enabled(srec) == {"v1", "h1", "n1"}


def test_last_daily_slots_go_to_high_when_vip_exists(vip):
    m, srec, _ = vip
    m.max_videos = 2
    m.apply_limits()
    assert enabled(srec) == {"v1", "h1"}
