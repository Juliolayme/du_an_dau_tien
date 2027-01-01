"""Chạy thật các ô của bigo_artifacts_youtube.ipynb với GitHub, Colab và YouTube giả lập."""
import io
import json
import shutil
import subprocess
import sys
import types
import zipfile
from pathlib import Path

import pytest

requests = pytest.importorskip("requests")
pytest.importorskip("ipywidgets")
pytest.importorskip("googleapiclient")
if not shutil.which("ffmpeg"):
    pytest.skip("cần ffmpeg", allow_module_level=True)

NB = Path(__file__).resolve().parents[1] / "bigo_artifacts_youtube.ipynb"
CELLS = ["".join(c["source"]) for c in json.loads(NB.read_text(encoding="utf-8"))["cells"]]
NAMES = ["Lan - hát - 01-01-2027 20h00.mp4", "Mai - <pk> - 01-01-2027 21h00.mp4", "Thu - nhảy - 01-01-2027 22h00.mp4"]


class Resp:
    def __init__(self, status, body=b"", js=None, cut=None):
        self.status_code, self.body, self.js, self.cut = status, body, js, cut

    def json(self):
        return self.js

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(str(self.status_code))

    def iter_content(self, _n):
        yield self.body[:self.cut]
        if self.cut:
            raise requests.ConnectionError("đứt mạng")

    def __enter__(self):
        return self

    def __exit__(self, *_):
        pass


class GitHub:
    def __init__(self, zip_bytes):
        self.zip, self.ranges, self.status = zip_bytes, [], "completed"
        self.arts = [self.art(7, 100), self.art(8, 99), dict(self.art(9, 101), name="bigo-raw-101-part1")]

    def art(self, i, run, expired=False):
        return {"id": i, "name": f"bigo-mp4-{run}-part1", "size_in_bytes": len(self.zip), "expired": expired, "workflow_run": {"id": run}}

    def get(self, url, headers=None, params=None, **_kw):
        assert headers["Authorization"] == "Bearer gh"
        if url.endswith("/zip"):
            start = int(headers.get("Range", "bytes=0-")[6:-1])
            self.ranges.append(start)
            first = len(self.ranges) == 1
            return Resp(206 if start else 200, self.zip[start:], cut=len(self.zip) // 2 if first else None)
        if url.endswith("/actions/artifacts"):
            return Resp(200, js={"artifacts": self.arts})
        run = url.split("/runs/")[1].split("/")[0]
        if url.endswith("/artifacts"):
            return Resp(200, js={"artifacts": [a for a in self.arts if str(a["workflow_run"]["id"]) == run]})
        return Resp(200, js={"status": self.status})


@pytest.fixture(scope="module")
def zip_bytes(tmp_path_factory):
    d = tmp_path_factory.mktemp("v")
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc=s=180x320:r=5:d=4", "-c:v", "libx264",
                    "-pix_fmt", "yuv420p", str(d / "a.mp4")], check=True)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for n in NAMES:
            z.write(d / "a.mp4", n)
        z.writestr("../../thoat.mp4", b"x")  # tên độc hại không được thoát khỏi thư mục
        z.writestr("u-20270101-100000-x.flv", b"hong")
    return buf.getvalue()


@pytest.fixture
def nb(tmp_path, monkeypatch, zip_bytes):
    secrets = {"GH_TOKEN": "gh", "YT_TOKEN": '{"refresh_token": "r"}',
               "YT_CLIENT_SECRET": '{"installed": {"client_id": "c", "client_secret": "s"}}'}
    colab = types.ModuleType("google.colab")
    colab.userdata = types.SimpleNamespace(get=secrets.get)
    monkeypatch.setitem(sys.modules, "google.colab", colab)
    gh = GitHub(zip_bytes)
    monkeypatch.setattr(requests, "get", gh.get)
    monkeypatch.setattr("time.sleep", lambda _s: None)
    g = {}

    def run(*cells, **cfg):
        for i in cells:
            exec(CELLS[i], g)
            if i == 1:
                g.update(SAVE_STATE_TO_DRIVE=False, WORK_DIR=str(tmp_path / "w"), **cfg)
        return g

    return types.SimpleNamespace(run=run, g=g, gh=gh, tmp=tmp_path)


def files(g):
    return sorted(Path(p).name for p in g["pending_videos"]())


def test_downloads_newest_run_and_resumes_after_disconnect(nb):
    g = nb.run(1, 2, 3, 4)
    assert g["RUN_ID"] == "100"  # run mới nhất có MP4, không lấy gói raw
    assert nb.gh.ranges[0] == 0 and nb.gh.ranges[1] == len(nb.gh.zip) // 2
    assert files(g) == sorted([*NAMES, "thoat.mp4"])
    assert not list(nb.tmp.rglob("*.zip")) and not (nb.tmp / "thoat.mp4").exists()
    n = len(nb.gh.ranges)
    nb.run(3)
    assert len(nb.gh.ranges) == n  # chạy lại không tải lại


def test_run_link_and_clear_messages(nb):
    nb.run(1, 2, 3, RUN="https://github.com/a/b/actions/runs/99/job/5")
    assert nb.g["RUN_ID"] == "99"
    nb.g["RUN"], nb.gh.status = "555", "in_progress"
    with pytest.raises(SystemExit, match="chưa xong"):
        nb.run(3)
    nb.gh.arts = [nb.gh.art(1, 555, expired=True)]
    with pytest.raises(SystemExit, match="hết hạn"):
        nb.run(3)


def test_nothing_is_uploaded_before_confirm(nb, capsys):
    nb.run(1, 2, 3, 4)
    nb.g["yt_service"] = None
    nb.run(5)
    assert "Chưa đăng gì" in capsys.readouterr().out
    next(iter(nb.g["CARDS"].values()))[1].value = True
    nb.g["on_confirm"](None)
    assert nb.g["CONFIRMED"] is None  # còn tick thì không cho chốt


def test_delete_then_publish_then_skip_next_time(nb, monkeypatch, capsys):
    from googleapiclient.errors import HttpError
    g = nb.run(1, 2, 3, 4)
    cards = {Path(p).name: c for p, c in g["CARDS"].items()}
    assert cards[NAMES[0]][0].children[0].value[:2] == b"\xff\xd8"  # có ảnh thumbnail
    for n in (NAMES[0], "thoat.mp4"):
        cards[n][1].value = True
    g["on_delete"](None)
    assert files(g) == [NAMES[1], NAMES[2]]
    g["on_confirm"](None)
    assert [t for _, t in g["CONFIRMED"]] == ["Mai - pk - 01-01-2027 21h00", "Thu - nhảy - 01-01-2027 22h00"]

    bodies, quota = [], [False]

    class Req:
        def next_chunk(self, num_retries):
            if quota[0]:
                raise HttpError(types.SimpleNamespace(status=403, reason="x"),
                                b'{"error": {"message": "q", "errors": [{"reason": "quotaExceeded"}]}}')
            quota[0] = True
            return None, {"id": "ID1", "status": {"privacyStatus": "private"}}

    yt = types.SimpleNamespace(videos=lambda: types.SimpleNamespace(insert=lambda part, body, media_body: bodies.append(body) or Req()))
    monkeypatch.setattr("googleapiclient.discovery.build", lambda *a, **k: yt)
    nb.run(5)
    out = capsys.readouterr().out
    assert "youtu.be/ID1" in out and "chế độ private" in out and "Hết quota" in out and "còn 1 video" in out
    assert bodies[0]["status"]["privacyStatus"] == "public" and bodies[0]["snippet"]["tags"][0] == "Mai"

    # Phiên Colab mới (ổ trống, chỉ còn file trạng thái): không tải lại video đã đăng/đã xoá
    shutil.rmtree(g["VIDEO_DIR"])
    g.clear()
    nb.run(1, 2, 3, 4)
    assert files(nb.g) == [NAMES[2]]
