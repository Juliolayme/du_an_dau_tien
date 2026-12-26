"""Upload video đã duyệt lên YouTube (Data API v3, resumable theo chunk, tự thử lại khi lỗi mạng).

Thư viện Google chỉ được nạp khi thật sự upload để dashboard nhẹ RAM.
"""
import http.client
import json
import os
import random
from pathlib import Path

CHUNK = 8 * 1024 * 1024  # bội số của 256 KB; mỗi chunk nằm trọn trong RAM nên giữ nhỏ
MAX_RETRIES = 10
SCOPES = ["https://www.googleapis.com/auth/youtube.upload"]
QUOTA_REASONS = {"quotaExceeded", "dailyLimitExceeded", "uploadLimitExceeded"}
RATE_REASONS = {"rateLimitExceeded", "userRateLimitExceeded", "backendError", "internalError"}


class QuotaExceeded(Exception):
    pass


class UploadFailed(Exception):
    pass


class UploadStopped(Exception):
    pass


def secrets_dir() -> Path:
    return Path(os.environ.get("YT_SECRETS_DIR", "/opt/bigo-vps/secrets"))


def privacy_status() -> str:
    p = (os.environ.get("YT_PRIVACY") or "public").strip().lower()
    if p not in ("public", "unlisted", "private"):
        # Không đoán "public" khi cấu hình gõ sai
        print(f"⚠ YT_PRIVACY={p!r} không hợp lệ, dùng 'private'", flush=True)
        return "private"
    return p


def configured() -> bool:
    d = secrets_dir()
    return (d / "client_secret.json").is_file() and (d / "token.json").is_file()


def load_credentials():
    from google.oauth2.credentials import Credentials

    data = {}
    for name in ("client_secret.json", "token.json"):
        f = secrets_dir() / name
        try:
            if f.stat().st_mode & 0o077:
                f.chmod(0o600)
            data[name] = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError) as e:
            raise UploadFailed(f"Không đọc được {f}: {type(e).__name__}") from None
    client = data["client_secret.json"].get("installed") or {}
    token = data["token.json"]
    if not client.get("client_id") or not client.get("client_secret"):
        raise UploadFailed("client_secret.json không phải loại Desktop app")
    if not token.get("refresh_token"):
        raise UploadFailed("token.json không có refresh token, hãy chạy lại youtube_auth.py")
    if token.get("client_id") != client["client_id"]:
        raise UploadFailed("token.json và client_secret.json không cùng một OAuth client")
    return Credentials(
        None, refresh_token=token["refresh_token"], client_id=client["client_id"],
        client_secret=client["client_secret"],
        token_uri=client.get("token_uri") or "https://oauth2.googleapis.com/token", scopes=SCOPES,
    )


def build_request(path: Path, video: dict, http=None):
    from google_auth_httplib2 import AuthorizedHttp
    from googleapiclient.discovery import build
    from googleapiclient.http import MediaFileUpload, build_http

    if http is None:
        http = AuthorizedHttp(load_credentials(), http=build_http())
    yt = build("youtube", "v3", http=http, cache_discovery=False, static_discovery=True)
    return yt.videos().insert(
        part="snippet,status",
        body={
            "snippet": {"title": video["title"], "description": video["description"],
                        "tags": video["tags"], "categoryId": "22"},
            "status": {"privacyStatus": privacy_status(), "selfDeclaredMadeForKids": False},
        },
        media_body=MediaFileUpload(str(path), mimetype="video/mp4", chunksize=CHUNK, resumable=True),
    )


def _http_error(e) -> tuple[int, set[str], str]:
    status = int(getattr(e.resp, "status", 0) or 0)
    try:
        err = json.loads(e.content)["error"]
        return status, {x.get("reason", "") for x in err.get("errors", [])}, err.get("message", "")
    except (ValueError, KeyError, TypeError, AttributeError):
        return status, set(), str(e)


def upload(request, uri: str, on_uri, on_progress, stop) -> dict:
    """Chạy upload đến khi xong, trả về resource video.

    uri: phiên resumable đã lưu từ lần trước ('' = mới); on_uri lưu lại phiên mới để có thể nối tiếp
    sau khi khởi động lại mà không đăng trùng. stop: threading.Event.
    """
    import httplib2
    from google.auth.exceptions import RefreshError, TransportError
    from googleapiclient.errors import HttpError

    def set_session(value):
        request.resumable_uri = value or None
        request.resumable_progress = 0
        # True: next_chunk hỏi server đã nhận tới byte nào trước khi gửi tiếp
        request._in_error_state = bool(value)

    set_session(uri)
    retries = restarts = 0
    while True:
        if stop.is_set():
            raise UploadStopped()
        before = request.resumable_progress
        try:
            status, response = request.next_chunk()
        except HttpError as e:
            code, reasons, msg = _http_error(e)
            if reasons & QUOTA_REASONS or (code == 429 and "per day" in msg.lower()):
                raise QuotaExceeded(msg) from e
            if code in (404, 410) and request.resumable_uri and restarts < 2:
                restarts += 1  # phiên resumable hết hạn -> tải lại từ đầu
                set_session("")
                on_uri("")
                continue
            if code < 500 and code not in (408, 429) and not reasons & RATE_REASONS:
                on_uri("")
                raise UploadFailed(f"YouTube từ chối ({code}): {msg}"[:400]) from e
            error = f"HTTP {code}"
        except RefreshError as e:
            raise UploadFailed("Token YouTube hết hạn hoặc bị thu hồi, hãy chạy lại youtube_auth.py") from e
        except (httplib2.HttpLib2Error, http.client.HTTPException, TransportError, OSError) as e:
            error = type(e).__name__
        else:
            if response is not None:
                return response
            if (request.resumable_uri or "") != uri:
                uri = request.resumable_uri or ""
                on_uri(uri)
            if status:
                on_progress(int(status.progress() * 100))
            if request.resumable_progress > before:
                retries = 0
            continue
        # Lưu phiên ngay cả khi chunk đầu lỗi: server có thể đã nhận đủ dữ liệu
        if (request.resumable_uri or "") != uri:
            uri = request.resumable_uri or ""
            on_uri(uri)
        retries += 1
        if retries > MAX_RETRIES:
            raise UploadFailed(f"Lỗi mạng sau {MAX_RETRIES} lần thử ({error})")
        stop.wait(min(120, 2 ** retries) * (0.5 + random.random() / 2))


def process(store, video: dict, log, stop, make_request=build_request, notify=lambda *_: None):
    """Upload 1 video đang ở trạng thái uploading và ghi kết quả vào store. notify(title, body) báo kết quả."""
    vid, path = video["id"], store.path(video)
    try:
        if not path.exists():
            raise UploadFailed("File video không còn trên VPS")
        res = upload(
            make_request(path, video), video["upload_uri"],
            on_uri=lambda u: store.update(vid, upload_uri=u),
            on_progress=lambda p: store.update(vid, progress=p), stop=stop,
        )
        url = f"https://youtu.be/{res['id']}"
        store.publish(vid, url)
        log(f"▶ Đã đăng YouTube: {video['title']} -> {url}")
        notify("✅ Đã đăng YouTube", f"{video['title']}\n{url}")
        want, got = privacy_status(), (res.get("status") or {}).get("privacyStatus")
        if got and got != want:
            log(f"⚠ YouTube đặt video ở chế độ {got} thay vì {want} (project chưa qua audit?)")
    except UploadStopped:
        store.transition(vid, "approved")
    except QuotaExceeded:
        store.wait_quota(vid)
        log(f"⏳ Hết quota YouTube, sẽ tự đăng lại hôm sau: {video['title']}")
        notify("⏳ Hết quota YouTube", f"{video['title']} sẽ tự đăng lại hôm sau.")
    except Exception as e:
        msg = str(e) if isinstance(e, UploadFailed) else f"Lỗi không mong đợi: {e!r}"[:400]
        store.transition(vid, "failed", error=msg)
        log(f"✗ Đăng YouTube lỗi ({video['title']}): {msg}")
        notify("❌ Đăng YouTube lỗi", f"{video['title']}\n{msg}")
