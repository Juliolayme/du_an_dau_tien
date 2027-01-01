"""record_gha.py không được chạy trống nhiều giờ rồi báo thành công: có người live mà không ghi được thì dừng và báo lỗi."""
import subprocess
import shutil
import sys
import types
from pathlib import Path

import pytest

pytest.importorskip("requests")
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))


@pytest.fixture
def rg(monkeypatch):
    sys.modules.pop("record_gha", None)
    import record_gha
    clock = [1_000_000.0]
    monkeypatch.setattr(record_gha, "time", types.SimpleNamespace(
        time=lambda: clock[0], sleep=lambda s: clock.__setitem__(0, clock[0] + s)))
    for k in ("PROXY_URL", "CF_PROXY_HOST", "BIGO_COOKIE"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    record_gha.clock = clock
    monkeypatch.setattr(record_gha.signal, "signal", lambda *_: None)
    yield record_gha
    sys.modules.pop("record_gha", None)


def record(rg, monkeypatch, tmp_path, alive, errors=None, state="NOT_LIVE", hours="5", write=False, extra=()):
    """Chạy main() với rust-srec giả; trả về (mã thoát, số phút đã chạy)."""
    errors = errors or {}
    raw = tmp_path / "r" / "raw"

    def start(*_a, **_k):
        (tmp_path / "h").mkdir(exist_ok=True)
        (tmp_path / "h" / "server.out").write_text(
            "WARN bigo native stream unavailable room_id=1 reason=room lookup failed: bị chặn\n")
        if write:
            (raw / "a-20270101-100000-x.flv").write_bytes(b"x" * 20_000)

    monkeypatch.setattr(rg, "start_srec", start)
    monkeypatch.setattr(rg, "healthy", lambda _p: (tmp_path / "h").exists())
    monkeypatch.setattr(rg, "add_streamer", lambda *a, **k: None)
    monkeypatch.setattr(rg, "streamers", lambda _p: [
        {"name": u, "enabled": True, "state": state, "last_error": errors.get(u)} for u in "abcd"])
    monkeypatch.setattr(rg, "alive_ids", lambda ids: alive)
    monkeypatch.setattr(sys, "argv", ["x", "--mode", "record", "--srec", "x", "--usernames", "a,b,c,d", "--save-dir", str(tmp_path / "r"),
                                      "--srec-home", str(tmp_path / "h"), "--record-hours", hours, *extra])
    t0 = rg.clock[0]
    with pytest.raises(SystemExit) as e:
        rg.main()
    return e.value.code, (rg.clock[0] - t0) / 60


@pytest.mark.parametrize("state,error", [("LIVE", None), ("NOT_LIVE", "Extraction failed (http)")])
def test_stops_early_and_fails_when_live_but_nothing_recorded(rg, monkeypatch, tmp_path, capsys, state, error):
    code, mins = record(rg, monkeypatch, tmp_path, {"a", "b", "c"}, dict.fromkeys("abc", error), state)
    out = capsys.readouterr().out
    assert code == 1 and 12 <= mins < 20
    assert "::error" in out and "bị chặn" in out and "BIGO_COOKIE" in out


def test_nobody_live_runs_full_time_and_is_not_a_failure(rg, monkeypatch, tmp_path, capsys):
    code, mins = record(rg, monkeypatch, tmp_path, set(), hours="1")
    assert code == 0 and mins >= 60 and "không ai trong danh sách live" in capsys.readouterr().out


def test_one_unrecordable_room_does_not_stop_waiting_for_others(rg, monkeypatch, tmp_path):
    code, mins = record(rg, monkeypatch, tmp_path, {"a"}, hours="1")
    assert mins >= 60 and code == 1


def test_recorded_data_is_success(rg, monkeypatch, tmp_path):
    code, mins = record(rg, monkeypatch, tmp_path, {"a", "b", "c"}, hours="1", write=True)
    assert code == 0 and mins >= 60


def test_dead_proxy_stops_immediately(rg, monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(rg, "proxy_works", lambda *a, **k: False)
    code, mins = record(rg, monkeypatch, tmp_path, {"a"}, extra=["--proxy-url", "http://u:matkhau@127.0.0.1:1"])
    out = capsys.readouterr().out
    assert code == 1 and mins < 1 and "Proxy không ra được Bigo" in out and "matkhau" not in out


def test_proxy_dying_midway_keeps_recorded_files(rg, monkeypatch, tmp_path, capsys):
    answers = iter([True, True])
    monkeypatch.setattr(rg, "proxy_works", lambda *a, **k: next(answers, False))
    code, mins = record(rg, monkeypatch, tmp_path, {"a"}, write=True, extra=["--proxy-url", "http://127.0.0.1:1"])
    assert code == 0 and mins < 30 and "giữ lại phần đã ghi" in capsys.readouterr().out


def test_raw_scan_is_recursive_but_skips_processed(rg, tmp_path):
    for d in ("", "a/b/c", "failed", "merged"):
        (tmp_path / d).mkdir(parents=True, exist_ok=True)
        (tmp_path / d / "x.ts").write_bytes(b"x")
    assert rg.find_raw_segments(tmp_path) == sorted([str(tmp_path / "x.ts"), str(tmp_path / "a/b/c/x.ts")])


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="cần ffmpeg")
def test_mixed_flv_and_ts_keep_correct_duration(rg, tmp_path):
    part = []
    for i, ext in enumerate(("flv", "ts", "flv")):
        f = tmp_path / f"{i}.{ext}"
        subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc=s=180x320:r=15:d=3", "-f", "lavfi", "-i", "sine=d=3:r=44100",
                        "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", str(f)], check=True)
        q, dur, a = rg.media_info(str(f))
        part.append((str(f), dur, q, a))
    m = rg.Merger(save_dir=tmp_path / "o", workers=1)
    assert m.merge_file(part, tmp_path / "out.mp4") == ("giữ nguyên", "")
    assert rg.media_info(str(tmp_path / "out.mp4"))[1] == pytest.approx(9, abs=0.6)
    assert not list(Path(m.tmp_dir).glob("remux_*"))
    m.cleanup()


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="cần ffmpeg")
def test_web_frame_reads_one_picture_from_hls(rg, monkeypatch, tmp_path):
    import functools
    import http.server
    import threading
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc=s=180x320:r=10:d=4", "-c:v", "libx264", "-pix_fmt", "yuv420p",
                    "-f", "hls", str(tmp_path / "l.m3u8")], check=True)
    h = functools.partial(http.server.SimpleHTTPRequestHandler, directory=str(tmp_path))
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), h)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    data, sent = {"hls_src": f"http://127.0.0.1:{srv.server_port}/l.m3u8"}, {}
    monkeypatch.setattr(rg.requests, "post", lambda url, **k: sent.update(k) or types.SimpleNamespace(json=lambda: {"data": data}))
    try:
        assert rg.web_frame("a", tmp_path / "a.jpg", "x=1; uniqid=abc; y=2")
        assert sent["headers"]["Cookie"] == "uniqid=abc"  # chỉ gửi đúng phần cần
        data["hls_src"] = ""
        assert not rg.web_frame("b", tmp_path / "b.jpg", "uniqid=abc")
    finally:
        srv.shutdown()
