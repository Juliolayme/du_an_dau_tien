"""Kiểm thử giới hạn mỗi ngày, trạng thái video chờ duyệt (chỉ cần thư viện chuẩn)."""
import datetime
import os
import sys
import threading
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "vps"))
import review_store as rs  # noqa: E402
import youtube_upload as yt  # noqa: E402


def ts(s):
    return datetime.datetime.fromisoformat(s).replace(tzinfo=rs.VN).timestamp()


@pytest.fixture
def store(tmp_path):
    s = rs.ReviewStore(tmp_path)
    yield s
    s.close()


def add(store, name="a.mp4", now=None, clips_done=True):
    (store.review_dir / name).write_bytes(b"x" * 10)
    vid = store.add_video(store.review_dir / name, "tho_pali2", "Thỏ", "2026-01-02",
                          datetime.datetime(2026, 1, 2, 20, 0, tzinfo=rs.VN), 60.0, "hát", now=now)
    if clips_done:
        store.finish_clips(vid)
    return vid


# ---------- Giới hạn mỗi ngày ----------
def test_video_count_resets_at_vietnam_midnight(store):
    add(store, "a.mp4", now=ts("2026-01-02T23:59:59"))
    store.count_video(now=ts("2026-01-02T00:00:00"))
    assert store.usage(ts("2026-01-02T12:00:00"))[0] == 2
    assert store.usage(ts("2026-01-03T00:00:00"))[0] == 0


def test_rejecting_does_not_give_back_daily_quota(store):
    now = ts("2026-01-02T10:00:00")
    store.reject(add(store, now=now))
    assert store.usage(now)[0] == 1


def test_hold_reason():
    ok = dict(open_sessions=0, gb=0, max_videos=20, max_gb=35)
    assert rs.hold_reason(19, **ok) == ""
    assert "20 video" in rs.hold_reason(20, **ok)
    assert rs.hold_reason(15, **{**ok, "open_sessions": 5})  # phiên đang ghi được giữ chỗ
    assert "GB" in rs.hold_reason(0, **{**ok, "gb": 35})
    assert rs.hold_reason(999, 9, 999, 0, 0) == ""  # 0 = không giới hạn
    assert "ổ đĩa" in rs.hold_reason(0, **ok, disk_paused=True, free_gb=1)


def test_disk_guard_waits_for_space_and_queue():
    g = rs.DiskGuard()
    assert not g.update(5, 300)  # hàng đợi dài một mình thì chưa ngừng
    assert g.update(4.9, 300)
    assert g.update(5.5, 0)  # chưa rộng thêm đủ 1 GB
    assert g.update(20, 51)  # hàng đợi chưa giảm
    assert not g.update(6, 50)
    assert rs.DiskGuard().update(7, 0, min_free_gb=8)


def test_extra_part_of_a_session_does_not_use_another_daily_slot(store):
    now = ts("2026-01-02T10:00:00")
    (store.review_dir / "a.mp4").write_bytes(b"x")
    for part in (1, 2):
        vid = store.add_video(store.review_dir / "a.mp4", "u", "N", "2026-01-02", datetime.datetime.now(rs.VN), 1, now=now, part=part)
    assert store.usage(now)[0] == 1 and store.get(vid)["title"].endswith("(phần 2)")


def test_concurrency_cap_reserves_last_slots_for_high():
    assert rs.concurrency_cap(30, 0, 0, 0, 0) == 30
    assert rs.concurrency_cap(10, 0, 0, 0, 20) == 10
    # Còn 5 suất, 3 phiên đang ghi: 6 luồng thường + 2 luồng riêng của HIGH = 8
    assert rs.concurrency_cap(30, 12, 3, 3, 20) == 6
    assert rs.concurrency_cap(30, 20, 0, 0, 20) == 1


def write(raw, name, size, when):
    (raw / name).write_bytes(b"x" * size)
    os.utime(raw / name, (when, when))


def test_download_bytes_tracking(tmp_path, store):
    raw = tmp_path / "raw"
    raw.mkdir()
    t = ts("2026-01-02T23:50:00")
    write(raw, "old.flv", 500, ts("2026-01-01T10:00:00"))  # tồn từ hôm trước: không tính
    write(raw, "a.flv", 100, t)
    store.track_downloads(raw, t)
    store.track_downloads(raw, t)
    assert store.usage(t)[1] == 100

    # Mở lại DB (khởi động lại dịch vụ) không đếm trùng; phần tăng sau 0:00 thuộc ngày mới
    store2 = rs.ReviewStore(tmp_path)
    t2 = ts("2026-01-03T00:10:00")
    write(raw, "a.flv", 130, t2)
    store2.track_downloads(raw, t2)
    assert store2.usage(t)[1] == 100
    assert store2.usage(t2)[1] == 30

    # Gộp xong xoá .flv thì tổng không giảm
    (raw / "a.flv").unlink()
    store2.track_downloads(raw, t2)
    assert store2.usage(t2)[1] == 30
    store2.close()


# ---------- Trạng thái ----------
def approve(store, vid):
    v = store.get(vid)
    return store.approve(vid, v["title"], v["description"], v["tags"])


def test_happy_path_deletes_file_and_keeps_link(store):
    vid = add(store)
    v = store.get(vid)
    assert v["status"] == "pending" and v["title"] == "Thỏ - Bigo Live 02/01/2026" and "tho_pali2" in v["tags"]
    approve(store, vid)
    assert store.claim_next()["id"] == vid
    assert store.path(v).exists()
    store.publish(vid, "https://youtu.be/x")
    v = store.get(vid)
    assert (v["status"], v["youtube_url"]) == ("published", "https://youtu.be/x")
    assert not store.path(v).exists()


@pytest.mark.parametrize("src", list(rs.TRANSITIONS))
@pytest.mark.parametrize("dst", list(rs.TRANSITIONS))
def test_transition_matrix(store, src, dst):
    vid = add(store)
    store.db.execute("UPDATE videos SET status=? WHERE id=?", (src, vid))
    if dst in rs.TRANSITIONS[src]:
        assert store.transition(vid, dst)["status"] == dst
    else:
        with pytest.raises(rs.InvalidTransition):
            store.transition(vid, dst)
        assert store.get(vid)["status"] == src


def test_reject_waits_for_clip_cutting_before_deleting(store):
    vid = add(store, clips_done=False)
    store.reject(vid)
    path = store.path(store.get(vid))
    assert path.exists()
    store.finish_clips(vid)
    assert not path.exists()


def test_cannot_reject_while_uploading(store):
    vid = add(store)
    approve(store, vid)
    store.claim_next()
    with pytest.raises(rs.InvalidTransition):
        store.reject(vid)
    assert store.path(store.get(vid)).exists()


def test_quota_wait_pauses_whole_queue_until_next_day(store):
    a, b = add(store, "a.mp4"), add(store, "b.mp4")
    approve(store, a)
    approve(store, b)
    now = ts("2026-01-03T10:00:00")
    store.claim_next(now)
    v = store.wait_quota(a, now)
    assert v["status"] == "approved" and v["retry_at"] == ts("2026-01-03T15:05:00")  # 0:05 PST
    assert store.claim_next(v["retry_at"] - 1) is None
    assert store.claim_next(v["retry_at"] + 1)["id"] == a


def test_recover_after_restart(store):
    vid = add(store, clips_done=False)
    approve(store, vid)
    store.claim_next()
    store.update(vid, upload_uri="https://up/1")
    assert [v["id"] for v in store.recover()] == [vid]
    v = store.get(vid)
    assert (v["status"], v["upload_uri"]) == ("approved", "https://up/1")


def test_editing_metadata_discards_old_upload_session(store):
    vid = add(store)
    approve(store, vid)
    store.claim_next()
    store.transition(vid, "failed", upload_uri="https://up/1")
    assert approve(store, vid)["upload_uri"] == "https://up/1"
    store.claim_next()
    store.transition(vid, "failed")
    assert store.approve(vid, "Tiêu đề mới", "", [])["upload_uri"] == ""


@pytest.mark.parametrize("title,desc,tags", [
    ("", "", []), ("x" * 101, "", []), ("a<b", "", []), ("a", "é" * 2501, []), ("a", "", ["x" * 400, "y" * 100]),
])
def test_validate_metadata(title, desc, tags):
    with pytest.raises(ValueError):
        rs.validate_metadata(title, desc, tags)


# ---------- Upload với client Google thật, HTTP giả ----------
def run_upload(store, vid, responses, monkeypatch):
    pytest.importorskip("googleapiclient")
    from googleapiclient.http import HttpMockSequence

    monkeypatch.setattr(yt, "CHUNK", 256 * 1024)
    approve(store, vid)
    stop = threading.Event()
    monkeypatch.setattr(stop, "wait", lambda _t: False)
    http = HttpMockSequence(responses)
    yt.process(store, store.claim_next(), lambda _m: None, stop, lambda p, v: yt.build_request(p, v, http=http))
    return store.get(vid), http


SESSION = ({"status": "200", "location": "https://up/1"}, "")


def test_upload_retries_and_resumes(store, monkeypatch):
    vid = add(store)
    v, http = run_upload(store, vid, [
        SESSION,
        ({"status": "503"}, ""),
        ({"status": "308"}, ""),  # hỏi lại: server chưa nhận gì
        ({"status": "200"}, '{"id": "abc", "status": {"privacyStatus": "public"}}'),
    ], monkeypatch)
    assert (v["status"], v["youtube_url"]) == ("published", "https://youtu.be/abc")
    assert '"privacyStatus": "public"' in str(http.request_sequence[0][2])


@pytest.mark.parametrize("code,reason,status", [
    ("403", "quotaExceeded", "approved"), ("400", "invalidTitle", "failed"),
])
def test_upload_errors(store, monkeypatch, code, reason, status):
    body = '{"error": {"message": "m", "errors": [{"reason": "%s"}]}}' % reason
    v, _ = run_upload(store, add(store), [({"status": code}, body)], monkeypatch)
    assert v["status"] == status
    assert bool(v["retry_at"]) == (status == "approved")
    assert store.path(v).exists()
