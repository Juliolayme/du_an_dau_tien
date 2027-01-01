"""Kiểm thử ghép FLV trên VPS bằng ffmpeg thật: ghép copy, tách theo độ phân giải, chịu lỗi và bị dừng giữa chừng."""
import datetime
import json
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

pytest.importorskip("requests")
if not shutil.which("ffmpeg"):
    pytest.skip("cần ffmpeg", allow_module_level=True)
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "vps"))
import record_vps as rv  # noqa: E402
import review_store as rs  # noqa: E402


def flv(path, size="180x320", fps=15, dur=2, extra=(), audio=True):
    subprocess.run([
        "ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", f"testsrc=s={size}:r={fps}:d={dur}",
        *(["-f", "lavfi", "-i", f"sine=d={dur}:r=44100", "-c:a", "aac"] if audio else []),
        "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", *extra, str(path)], check=True)


class Env:
    def __init__(self, tmp):
        self.raw, self.tmp = tmp / "raw", tmp / "tmp"
        self.raw.mkdir()
        self.tmp.mkdir()
        self.store = rs.ReviewStore(tmp)
        self.done, self.logs, self.session = [], [], []

    def add(self, i, ext="flv", **kw):
        f = self.raw / f"u-20260102-1000{i:02d}-it's live.{ext}"
        flv(f, **kw)
        self.session.append((datetime.datetime(2026, 1, 2, 10, 0, i), str(f), "it's live"))

    def merge(self):
        return rv.merge_session(self.session, "u", "Nick", self.raw, self.store.review_dir, self.tmp, self.store, False,
                                self.logs.append, lambda *a: self.done.append(a))

    def left(self):
        return len(rs.raw_segments(self.raw))


@pytest.fixture
def env(tmp_path):
    return Env(tmp_path)


@pytest.fixture
def calls(monkeypatch):
    out, real = [], rv._run_ffmpeg
    monkeypatch.setattr(rv, "_run_ffmpeg", lambda args, low: out.append((args, low)) or real(args, low))
    return out


def decode_check(path):
    """Giải mã hết file: không lỗi, trả về (số khung hình, thời lượng)."""
    p = subprocess.run(["ffmpeg", "-v", "error", "-i", str(path), "-fps_mode", "passthrough", "-enc_time_base", "1/90000", "-f", "null", "-"], capture_output=True, text=True)
    assert p.returncode == 0 and not p.stderr, p.stderr
    j = json.loads(subprocess.run(["ffprobe", "-v", "error", "-count_frames", "-select_streams", "v", "-show_entries",
                                   "stream=nb_read_frames:format=duration", "-of", "json", str(path)],
                                  capture_output=True, text=True).stdout)
    return int(j["streams"][0]["nb_read_frames"]), float(j["format"]["duration"])


def test_same_format_is_copied_even_with_different_fps_and_encoder_settings(env, calls):
    env.add(0, fps=15)
    env.add(1, fps=30)
    env.add(2, fps=15, extra=["-preset", "medium", "-profile:v", "high", "-bf", "0"])
    assert env.merge()
    assert len(calls) == 1 and "copy" in calls[0][0] and "libx264" not in calls[0][0]
    frames, dur = decode_check(env.done[0][0])
    assert frames == 30 + 60 + 30 and dur == pytest.approx(6, abs=0.4)
    assert env.left() == 0 and env.store.usage()[0] == 1


def test_mixed_resolutions_are_split_and_copied_without_encoding(env, calls):
    for i, (size, dur) in enumerate([("180x320", 2), ("320x180", 1), ("180x320", 3), ("320x180", 1)]):
        env.add(i, size=size, dur=dur)
    assert env.merge()
    assert len(calls) == 2 and all("copy" in c[0] for c in calls)
    main, other = [d[0] for d in env.done]
    assert "[180x320]" in main.name and "[320x180]" in other.name
    assert decode_check(main)[0] == 75 and decode_check(other)[0] == 30
    videos = {v["id"]: v for v in env.store.list_videos()}
    assert [("phần 2" in videos[d[2]]["title"]) for d in env.done] == [False, True]
    assert env.store.usage()[0] == 1  # 1 phiên = 1 suất


def test_failed_copy_falls_back_to_low_priority_encode(env, monkeypatch):
    env.add(0)
    real, calls = rv._run_ffmpeg, []

    def run(args, low):
        calls.append((args, low))
        return (False, "lỗi copy") if "copy" in args else real(args, low)

    monkeypatch.setattr(rv, "_run_ffmpeg", run)
    assert env.merge()
    args, low = calls[1]
    assert low and "ultrafast" in args and args[args.index("libx264"):].count("-threads") == 1
    decode_check(env.done[0][0])


def test_service_stop_between_groups_keeps_whole_session(env, monkeypatch):
    env.add(0)
    env.add(1, size="320x180")
    real, n = rv.FFMPEG.popen, []

    def popen(cmd, **kw):
        n.append(1)
        return real(["sh", "-c", "exit 255"] if len(n) == 2 else cmd, **kw)

    monkeypatch.setattr(rv.FFMPEG, "popen", popen)
    with pytest.raises(rv.Interrupted):
        env.merge()
    assert env.left() == 2 and not env.done and not env.store.list_videos() and not list(env.tmp.glob("*.mp4"))
    assert not (env.raw / "failed").exists() and rv.FFMPEG.job is None
    monkeypatch.setattr(rv.FFMPEG, "popen", real)
    assert env.merge() and len(env.done) == 2 and env.store.usage()[0] == 1


def test_not_enough_disk_leaves_session_in_queue(env, monkeypatch, calls):
    env.add(0)
    monkeypatch.setattr(rv.shutil, "disk_usage", lambda _p: shutil._ntuple_diskusage(10**9, 10**9, 10**6))
    assert not env.merge()
    assert not calls and env.left() == 1 and "cần trống" in env.logs[0]


def test_broken_segments_do_not_block_the_rest(env):
    env.add(0)
    bad = env.raw / "u-20260102-100001-x.flv"
    bad.write_bytes(b"rac")
    env.session.append((datetime.datetime(2026, 1, 2, 10, 0, 1), str(bad), ""))
    assert env.merge() and env.left() == 0


def test_merge_pauses_running_clip_job_then_resumes_it():
    slot, codes = rv.FfmpegSlot(), []
    started = threading.Event()

    def state():
        return Path(f"/proc/{slot.proc.pid}/stat").read_text().rsplit(")", 1)[1].split()[0]

    def clip():
        with slot.run("clip"):
            p = slot.popen(["sleep", "0.5"])
            started.set()
            codes.append(p.wait())
            codes.append(slot.popen(["true"]).wait())  # tiến trình thứ hai của cùng việc

    t = threading.Thread(target=clip)
    t.start()
    started.wait(2)
    with slot.run("merge", urgent=True):
        time.sleep(0.1)
        assert slot.job[0] == "merge" and state() == "T"
        assert slot.popen(["true"]).wait() == 0
        time.sleep(0.7)
        assert codes == []
    t.join(5)
    assert codes == [0, 0] and slot.job is None


def test_clip_jobs_run_one_at_a_time():
    slot, running, peak = rv.FfmpegSlot(), [], []

    def job():
        with slot.run("clip"):
            running.append(1)
            peak.append(len(running))
            time.sleep(0.05)
            running.pop()

    ts = [threading.Thread(target=job) for _ in range(4)]
    [t.start() for t in ts]
    [t.join(5) for t in ts]
    assert peak == [1] * 4


def test_waiting_flv_ignores_live_sessions(env):
    env.add(0, dur=1)
    env.add(1, dur=1)
    import os
    os.utime(env.session[0][1], (0, 0))
    os.utime(env.session[1][1], (0, 0))
    live = env.raw / "v-20260102-100000-x.flv"
    live.write_bytes(b"x")
    assert rv.waiting_flv({"u": [env.session], "v": [[(None, str(live), "")]]}, 5) == (2, 1)


def test_ts_and_flv_are_merged_separately_with_correct_duration(env, calls):
    for i, ext in enumerate(("flv", "ts", "flv", "ts", "ts")):
        env.add(i, ext=ext)
    assert rv.recording_names(env.raw) == {"u"} and env.left() == 5
    assert env.merge() and env.left() == 0
    assert all("copy" in c[0] for c in calls)
    assert [decode_check(d[0])[1] for d in env.done] == [pytest.approx(6, abs=0.5), pytest.approx(4, abs=0.5)]
