"""Chạy 1 LẦN trên máy cá nhân (có trình duyệt) để tạo token.json cho VPS đăng video lên YouTube.

    pip install google-auth-oauthlib
    python vps/youtube_auth.py --client-secret client_secret.json --out token.json
"""
import argparse
import os
from pathlib import Path

SCOPES = ["https://www.googleapis.com/auth/youtube.upload"]


def main():
    ap = argparse.ArgumentParser(description="Tạo token.json (có refresh token) cho YouTube Data API v3")
    ap.add_argument("--client-secret", default="client_secret.json", help="File OAuth client loại Desktop app")
    ap.add_argument("--out", default="token.json")
    args = ap.parse_args()
    if not Path(args.client_secret).is_file():
        raise SystemExit(f"Không thấy {args.client_secret}. Tải file này từ Google Cloud Console (OAuth client: Desktop app).")

    from google_auth_oauthlib.flow import InstalledAppFlow

    flow = InstalledAppFlow.from_client_secrets_file(args.client_secret, SCOPES)
    # offline + consent: luôn nhận được refresh token kể cả khi đã cấp quyền trước đó
    creds = flow.run_local_server(port=0, access_type="offline", prompt="consent")
    if not creds.refresh_token:
        raise SystemExit("Google không trả về refresh token, hãy chạy lại.")

    out = Path(args.out)
    out.unlink(missing_ok=True)
    with os.fdopen(os.open(out, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as f:
        f.write(creds.to_json())
    print(f"Đã tạo {out.resolve()}. Chép file này cùng client_secret.json lên VPS: /opt/bigo-vps/secrets/")


if __name__ == "__main__":
    main()
