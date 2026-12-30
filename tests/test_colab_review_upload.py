"""Kiểm thử ô 6 (xem lại, xoá) và ô 7 (đăng YouTube) của bigo_colab.ipynb với rclone và YouTube giả lập."""
import datetime
import glob
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import types
from pathlib import Path

import pytest

NB = Path(__file__).resolve().parents[1] / "bigo_colab.ipynb"
CELLS = ["".join(c["source"]) for c in json.loads(NB.read_text(encoding="utf-8"))["cells"]]
DAY = "2026-12-30"

FAKE_RCLONE = f"""#!{sys.executable}
import json, os, shutil, sys
a = sys.argv[1:]
a = a[:a.index("--config")]
if a[0] == "lsjson":
    if not os.path.isdir(a[1]): sys.exit(3)
    print(json.dumps([dict(Name=n, Size=os.path.getsize(a[1] + "/" + n)) for n in os.listdir(a[1]) if os.path.isfile(a[1] + "/" + n)]))
elif a[0] == "cat": shutil.copyfileobj(open(a[1], "rb"), sys.stdout.buffer)
elif a[0] == "deletefile": os.remove(a[1])
elif a[0] == "copyto": shutil.copy(a[1], a[2])
else: sys.exit(1)
"""


class Widget:
    def __init__(self, *children, **kw):
        self.children, self.value, self.disabled = (children[0] if children else ()), None, False
        self.__dict__.update(kw)
        self.cbs = []

    def observe(self, cb, names=None):
        self.cbs.append(cb)

    def on_click(self, cb):
        self.click = lambda: cb(self)

    def set(self, val):
        self.value = val
        for cb in self.cbs:
            cb({"new": val})


class YouTube:
    def __init__(self):
        self.titles, self.privacy, self.fail = [], "public", {}

    def videos(self):
        return self

    def insert(self, part, body, media_body):
        assert os.path.getsize(media_body) > 0
        self.body = body
        return self

    def next_chunk(self, num_retries=0):
        title = self.body["snippet"]["title"]
        if title in self.fail:
            e = Exception("lỗi")
            e.content = json.dumps({"error": {"errors": [{"reason": self.fail[title]}]}}).encode()
            raise e
        self.titles.append(title)
        return None, {"id": f"id{len(self.titles)}", "status": {"privacyStatus": self.privacy}}


@pytest.fixture
def env(tmp_path, monkeypatch):
    (tmp_path / "bin").mkdir()
    exe = tmp_path / "bin" / "rclone"
    exe.write_text(FAKE_RCLONE)
    exe.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path / 'bin'}:{os.environ['PATH']}")
    ipw = types.ModuleType("ipywidgets")
    for n in ("Checkbox", "Image", "HTML", "VBox", "HBox", "Button", "Layout"):
        setattr(ipw, n, Widget)
    disp = types.ModuleType("IPython.display")
    disp.display = lambda *a: None
    http = types.ModuleType("googleapiclient.http")
    http.MediaFileUpload = lambda path, **kw: path
    for name, mod in {"ipywidgets": ipw, "IPython": types.ModuleType("IPython"), "IPython.display": disp,
                      "googleapiclient": types.ModuleType("googleapiclient"), "googleapiclient.http": http}.items():
        monkeypatch.setitem(sys.modules, name, mod)
    remote, root = tmp_path / "od", tmp_path / "content"
    (remote / DAY / "shorts").mkdir(parents=True)
    (root / DAY / "shorts").mkdir(parents=True)

    def video(path):
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc=s=64x96:d=1", "-c:v", "libx264",
                        "-preset", "ultrafast", "-movflags", "+faststart", str(path)], check=True)

    video(remote / DAY / "A - hát.mp4")
    shutil.copy(remote / DAY / "A - hát.mp4", remote / DAY / "shorts" / "A - hát_clip1.mp4")
    shutil.copy(remote / DAY / "A - hát.mp4", root / DAY / "B <3.mp4")      # chưa đẩy được lên OneDrive
    ns = dict(datetime=datetime, glob=glob, json=json, os=os, re=re, shutil=shutil, subprocess=subprocess, tempfile=tempfile,
              RUN_DAY=DAY, ROOT_DIR=str(root), USE_ONEDRIVE=True, ONEDRIVE_REMOTE=str(remote), RCLONE_CONF_ACTIVE="x")
    ns["remote"], ns["root"] = remote, root
    exec(CELLS[6], ns)
    return ns


@pytest.fixture
def yt(env):
    exec(CELLS[7], env)
    fake = YouTube()
    env["yt_client"] = lambda: fake
    return fake


def by_name(env, name):
    return next(v for v in env["REVIEW"] if v["name"] == name)


def test_lists_remote_and_local_with_thumbnails(env):
    assert [v["name"] for v in env["REVIEW"]] == ["A - hát.mp4", "B <3.mp4", "A - hát_clip1.mp4"]
    for v in env["REVIEW"]:
        assert v["card"].children[0].value[:2] == b"\xff\xd8", v["name"]


def test_delete_needs_two_clicks_and_only_removes_ticked(env):
    by_name(env, "A - hát.mp4")["tick"].set(True)
    env["DEL_BTN"].click()
    assert (env["remote"] / DAY / "A - hát.mp4").exists()
    by_name(env, "B <3.mp4")["tick"].set(True)       # đổi lựa chọn thì phải xác nhận lại
    env["DEL_BTN"].click()
    assert len(env["REVIEW"]) == 3
    env["DEL_BTN"].click()
    assert not (env["remote"] / DAY / "A - hát.mp4").exists()
    assert not (env["root"] / DAY / "B <3.mp4").exists()
    assert [v["name"] for v in env["REVIEW"]] == ["A - hát_clip1.mp4"]
    assert (env["remote"] / DAY / "shorts" / "A - hát_clip1.mp4").exists()


def test_upload_requires_confirmation(env, yt):
    assert env["YT_BTN"].disabled
    env["YT_BTN"].click()
    assert yt.titles == []


def test_upload_public_once_and_skips_deleted(env, yt):
    by_name(env, "B <3.mp4")["tick"].set(True)
    env["DEL_BTN"].click()
    env["DEL_BTN"].click()
    env["YT_OK"].set(True)
    env["YT_BTN"].click()
    assert yt.titles == ["A - hát", "A - hát - clip 1"]
    assert yt.body["status"]["privacyStatus"] == "public"
    os.remove(env["YT_LOG"])                          # máy Colab mới: danh sách đã đăng lấy từ OneDrive
    env["YT_BTN"].click()
    assert len(yt.titles) == 2
    assert not glob.glob(str(env["root"] / "yt_*"))   # đã dọn file tạm


def test_reports_when_youtube_forces_private(env, yt):
    yt.privacy = "private"
    env["YT_OK"].set(True)
    env["YT_BTN"].click()
    assert "YouTube đặt thành private" in env["YT_OUT"].value


def test_quota_stops_but_other_errors_continue(env, yt):
    yt.fail = {"A - hát": "invalidTitle", "B 3": "quotaExceeded"}
    env["YT_OK"].set(True)
    env["YT_BTN"].click()
    assert yt.titles == []
    assert "invalidTitle" in env["YT_OUT"].value and "quotaExceeded" in env["YT_OUT"].value
    yt.fail = {}
    env["YT_BTN"].click()
    assert len(yt.titles) == 3


def test_title_limit(env, yt):
    t = env["yt_title"]("🌸" * 90 + "_clip2.mp4")
    assert len(t.encode("utf-16-le")) // 2 <= 100 and t.endswith(" - clip 2")
