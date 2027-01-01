"""Kiểm thử phần chọn acc theo khán giả trong bigo_colab.ipynb (không cần mạng, không cần model AI)."""
import json
import time
from pathlib import Path

import pytest

NB = Path(__file__).resolve().parents[1] / "bigo_colab.ipynb"
T = 1_000_000


@pytest.fixture
def g():
    cells = ["".join(c["source"]) for c in json.loads(NB.read_text(encoding="utf-8"))["cells"]]
    ns = {"time": time, "API_PORT": 1}
    exec(cells[1], ns)
    src = cells[3]
    exec(src[src.index("VIEW_HISTORY = {}"):src.index("def grab_probe_frames(")], ns)
    exec(src[src.index("def scan_and_topup("):src.index("# Rà lại thư mục raw/")], ns)
    added, probed = [], []

    def probe(rooms):
        probed.append([r["bigo_id"] for r in rooms])
        for r in rooms:
            r["frame"] = "x.jpg"

    def classify(rooms):
        for r in rooms:
            r.update(ai=ns["LABEL"], conf=0.9)

    ns.update(
        LABEL="hát", added=added, probed=probed, MANUAL_IDS=set(), SCAN_STATE={"checked": {}, "auto": []},
        streamers=lambda *a: [], count_active_live=lambda: 0, remember_nick=lambda *a: None,
        grab_probe_frames=probe, classify_rooms=classify, is_frame_safe=lambda p: (True, 0.0),
        show_approved_thumbnails=lambda a: None, api=lambda m, p, port, json: added.append(json["name"]),
    )
    return ns


def room(i, viewers, gender="1"):
    return {"bigo_id": str(i), "nickname": f"n{i}", "title": "", "viewers": viewers, "gender": gender}


def feed(g, series):
    """series: {id: (số người xem 20 phút trước, hiện tại)}; trả về danh sách phòng hiện tại."""
    now = time.time()
    g["track_viewers"]([room(i, a) for i, (a, _) in series.items()], now - 1200)
    rooms = [room(i, b) for i, (_, b) in series.items()]
    g["track_viewers"](rooms, now)
    return rooms


def test_score_needs_enough_history(g):
    assert g["audience_score"]([]) is None
    assert g["audience_score"]([(T, 100)]) is None
    assert g["audience_score"]([(T, 100), (T + 60, 200)]) is None


def test_growing_beats_steady_beats_falling(g):
    s = lambda *v: g["audience_score"]([(T + i * 600, x) for i, x in enumerate(v)])[0]
    assert s(100, 130, 160) > s(100, 100, 100) > s(160, 130, 100)
    # phòng nhỏ đang tăng thắng phòng rất đông nhưng đang mất người xem
    assert s(80, 100, 120) > s(500, 420, 350)
    assert 0 <= s(500, 0) <= s(1, 5000) <= 100


def test_long_absence_restarts_history(g):
    g["track_viewers"]([room(1, 100)], T)
    g["track_viewers"]([room(1, 300)], T + 3000)
    assert g["VIEW_HISTORY"]["1"] == [(T + 3000, 300)]


def test_no_pick_before_enough_data(g):
    rooms = [room(1, 100)]
    g["track_viewers"](rooms, time.time())
    assert g["scan_and_topup"](rooms) is False
    assert g["probed"] == []


def test_picks_by_audience_not_by_size(g):
    g["TARGET_LIVE"] = 1
    rooms = feed(g, {1: (500, 350), 2: (100, 160), 3: (100, 120), 4: (5, 20)})
    assert g["scan_and_topup"](rooms) is True
    assert g["added"] == ["2"]
    assert "4" not in g["probed"][0]                 # dưới MIN_VIEWERS
    assert "3" in g["probed"][0]
    assert "3" not in g["SCAN_STATE"]["checked"]     # chưa tới lượt thì lần sau vẫn được xét


def test_rejected_rooms_do_not_block_next_scan(g):
    g["LABEL"] = "game"
    rooms = feed(g, {i: (100, 150 + i) for i in range(60)})
    for _ in range(3):
        g["scan_and_topup"](rooms)
    assert [len(p) for p in g["probed"]] == [25, 25, 10]
    assert g["added"] == []


def test_unsafe_frame_is_not_added(g):
    g["is_frame_safe"] = lambda p: (False, 0.9)
    g["scan_and_topup"](feed(g, {1: (100, 160)}))
    assert g["added"] == []
