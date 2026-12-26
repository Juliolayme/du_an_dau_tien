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
