"""Kiểm thử chế độ gộp song song (`tools/record_gha.py --mode merge`) khi mtime các file .flv bị reset (như tải từ Artifact Job 2)."""
import datetime
import json
import os
import shutil
import subprocess
import sys
import time
import types
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

ROOT = Path(__file__).resolve().parents[1]
VN = ZoneInfo("Asia/Ho_Chi_Minh")
pytestmark = pytest.mark.skipif(not (shutil.which("ffmpeg") and shutil.which("ffprobe")), reason="cần ffmpeg")


def _make_flv(path: Path, size: str, secs: int = 2):
    subprocess.run(
        [
            "ffmpeg", "-v", "error", "-y",
            "-f", "lavfi", "-i", f"testsrc=size={size}:rate=15",
            "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=44100",
            "-t", str(secs), "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-f", "flv", str(path),
        ],
        check=True,
    )


def test_parallel_merge_ignores_reset_mtime(tmp_path, monkeypatch):
    fake = types.ModuleType("requests")
    def offline(*a, **k):
        raise OSError("offline")
    fake.get = offline
    fake.RequestException = Exception
    monkeypatch.setitem(sys.modules, "requests", fake)
    sys.modules.pop("record_gha", None)
    sys.path.insert(0, str(ROOT / "tools"))
    import record_gha

    save = tmp_path / "records"
    raw = save / "raw"
    raw.mkdir(parents=True)
    (save / "nicknames.json").write_text(json.dumps({"u1": "Thu Hương"}, ensure_ascii=False), encoding="utf-8")

    t = datetime.datetime(2026, 12, 29, 20, 0, 0)
    f1 = raw / f"u1-{t:%Y%m%d-%H%M%S}-Live tối.flv"
    f2 = raw / f"u1-{(t + datetime.timedelta(seconds=5)):%Y%m%d-%H%M%S}-Live tối.flv"
    f3 = raw / f"u1-{(t + datetime.timedelta(hours=1)):%Y%m%d-%H%M%S}-Ca 2.flv"
    f4 = raw / f"u2-{t:%Y%m%d-%H%M%S}-Dance.flv"
    f5 = raw / f"u2-{(t + datetime.timedelta(seconds=5)):%Y%m%d-%H%M%S}-Dance.flv"

    _make_flv(f1, "320x240")
    _make_flv(f2, "320x240")
    _make_flv(f3, "320x240")
    _make_flv(f4, "320x240")
    _make_flv(f5, "640x360")

    # Giả lập tải từ Artifact Job 2: toàn bộ file có cùng 1 mtime hiện tại
    now = time.time()
    for f in (f1, f2, f3, f4, f5):
        os.utime(f, (now, now))

    merger = record_gha.Merger(save_dir=save, workers=3)
    try:
        done = merger.merge_ready(final=True)
    finally:
        merger.cleanup()

    assert set(done.keys()) == {"u1", "u2"}
    mp4s = sorted(p.name for p in save.glob("*.mp4"))
    assert len(mp4s) == 3
    assert any(n.startswith("Thu Hương - Live tối - ") for n in mp4s)
    assert any(n.startswith("Thu Hương - Ca 2 - ") for n in mp4s)
    assert any(n.startswith("u2 - Dance - ") for n in mp4s)
    assert not list(raw.glob("*.flv"))
