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
    monkeypatch.setenv("RCLONE_CONFIG", str(tmp_path / "no_rclone.conf"))

    sys.modules.pop("web_app", None)
    sys.path.insert(0, str(tmp_path.parent))
    import vps.web_app as web_app

    importlib.reload(web_app)

    with TestClient(web_app.app) as client:
        # Chưa đăng nhập -> bị chặn 401
        assert client.get("/api/status").status_code == 401
        assert client.get("/api/me").json()["authenticated"] is False

        # Sai mật khẩu -> 401
        assert client.post("/api/login", json={"password": "wrong"}).status_code == 401

        # Đúng mật khẩu -> 200
        assert client.post("/api/login", json={"password": "secret123"}).status_code == 200
        assert client.get("/api/me").json()["authenticated"] is True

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
