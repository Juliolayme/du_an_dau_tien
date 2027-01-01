#!/usr/bin/env bash
# Cài đặt môi trường ghi hình Bigo Live 24/7 + Web Dashboard cho VPS Ubuntu/Debian (2 GB RAM)
# Chạy bằng quyền root: sudo ADMIN_PASSWORD="mat_khau_cua_ban" bash vps/setup.sh
set -euo pipefail

APP_DIR="/opt/bigo-vps"
SREC_RELEASE="rust-srec-v0.9.3"
WEB_PORT="${WEB_PORT:-8080}"
ADMIN_PASSWORD="${ADMIN_PASSWORD:-admin123}"
MAX_VIDEOS_PER_DAY="${MAX_VIDEOS_PER_DAY:-20}"
MAX_GB_PER_DAY="${MAX_GB_PER_DAY:-35}"
YT_PRIVACY="${YT_PRIVACY:-public}"
VAPID_SUBJECT="${VAPID_SUBJECT:-https://bigo-live.duckdns.org}"  # địa chỉ liên hệ gửi kèm thông báo đẩy
BANDWIDTH_QUOTA_GB="${BANDWIDTH_QUOTA_GB:-1536}"  # gói Lightsail 12$ ở Sydney, tính cả vào + ra
REPO_DIR="$(cd "$(dirname "$0")/.." && pwd)"

echo "=== 1. Tạo 2 GB Swap (nếu chưa có) để VPS 2 GB RAM không bị OOM khi encode ==="
if ! swapon --show | grep -q '/swapfile'; then
  fallocate -l 2G /swapfile || dd if=/dev/zero of=/swapfile bs=1M count=2048
  chmod 600 /swapfile
  mkswap /swapfile
  swapon /swapfile
  grep -q '/swapfile' /etc/fstab || echo '/swapfile none swap sw 0 0' >> /etc/fstab
  echo "Đã bật 2 GB Swap."
else
  echo "Swap đã có sẵn."
fi

echo "=== 2. Cài ffmpeg, python3, fastapi/uvicorn, thư viện Google và rclone ==="
apt-get update -qq
apt-get install -y -qq ffmpeg curl python3 python3-pip python3-requests ca-certificates
# starlette >= 0.49.1: FileResponse hỗ trợ HTTP Range và đã vá lỗi DoS qua header Range (CVE-2025-62727)
PY_PKGS=("fastapi>=0.120.1" "starlette>=0.49.1" uvicorn google-api-python-client google-auth-httplib2 google-auth-oauthlib typing_extensions pyOpenSSL pywebpush)
# --ignore-installed: typing_extensions/pyOpenSSL do apt cài sẵn thì pip không gỡ được để nâng cấp
python3 -m pip install --break-system-packages --ignore-installed -q "${PY_PKGS[@]}" 2>/dev/null \
  || python3 -m pip install --ignore-installed -q "${PY_PKGS[@]}"
if ! command -v rclone >/dev/null 2>&1; then
  curl -sSL https://rclone.org/install.sh | bash
fi

echo "=== 3. Tải rust-srec (${SREC_RELEASE}) và chép code vào ${APP_DIR} ==="
mkdir -p "${APP_DIR}/bin" "${APP_DIR}/data" "${APP_DIR}/srec_home" "${APP_DIR}/static"
# Nơi để client_secret.json và token.json của YouTube, chỉ root đọc được
install -d -m 700 "${APP_DIR}/secrets"
find "${APP_DIR}/secrets" -type f -exec chmod 600 {} +
if [ ! -x "${APP_DIR}/bin/rust-srec" ]; then
  curl -sSL -o "${APP_DIR}/bin/rust-srec" \
    "https://github.com/hua0512/rust-srec/releases/download/${SREC_RELEASE}/rust-srec-x86_64-unknown-linux-gnu"
  chmod +x "${APP_DIR}/bin/rust-srec"
fi

for f in record_vps.py web_app.py review_store.py youtube_upload.py bandwidth.py push.py; do
  cp "${REPO_DIR}/vps/${f}" "${APP_DIR}/${f}"
done
cp -r "${REPO_DIR}/vps/static/." "${APP_DIR}/static/"
if [ ! -f "${APP_DIR}/usernames.txt" ]; then
  cp "${REPO_DIR}/usernames.txt" "${APP_DIR}/usernames.txt"
fi

echo "=== 4. Tạo dịch vụ systemd bigo-recorder.service (Web Dashboard + Ghi hình 24/7) ==="
cat << EOF > /etc/systemd/system/bigo-recorder.service
[Unit]
Description=Bigo Live 24/7 Web Dashboard & Recorder
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
WorkingDirectory=${APP_DIR}
Environment="ADMIN_PASSWORD=${ADMIN_PASSWORD}"
Environment="SREC_EXE=${APP_DIR}/bin/rust-srec"
Environment="USERNAMES_FILE=${APP_DIR}/usernames.txt"
Environment="WORK_DIR=${APP_DIR}/data"
Environment="SREC_HOME=${APP_DIR}/srec_home"
Environment="RCLONE_CONFIG=${APP_DIR}/rclone.conf"
Environment="YT_SECRETS_DIR=${APP_DIR}/secrets"
Environment="YT_PRIVACY=${YT_PRIVACY}"
Environment="MAX_VIDEOS_PER_DAY=${MAX_VIDEOS_PER_DAY}"
Environment="MAX_GB_PER_DAY=${MAX_GB_PER_DAY}"
Environment="BANDWIDTH_QUOTA_GB=${BANDWIDTH_QUOTA_GB}"
Environment="VAPID_SUBJECT=${VAPID_SUBJECT}"
ExecStart=/usr/bin/python3 -m uvicorn web_app:app --host 0.0.0.0 --port ${WEB_PORT}
Restart=always
RestartSec=10
Nice=10

[Install]
WantedBy=multi-user.target
EOF

systemctl daemon-reload
systemctl enable bigo-recorder.service

echo ""
echo "=== CÀI ĐẶT HOÀN TẤT ==="
echo "Bước tiếp theo:"
echo "  1. Chép file rclone.conf từ máy Windows lên VPS tại: ${APP_DIR}/rclone.conf"
echo "     (PowerShell: scp C:\\Users\\ADMIN\\AppData\\Roaming\\rclone\\rclone.conf root@<IP_VPS>:${APP_DIR}/rclone.conf)"
echo "  2. Kiểm tra OneDrive: rclone --config ${APP_DIR}/rclone.conf about onedrive:"
echo "  3. YouTube: chép client_secret.json + token.json vào ${APP_DIR}/secrets/ (cách tạo: vps/README.md)"
echo "  4. Bật chạy 24/7:    systemctl restart bigo-recorder"
echo "  5. Mở Web Quản Lý qua HTTPS (đăng nhập không chạy trên http://<IP>), hoặc qua SSH tunnel:"
echo "     ssh -L ${WEB_PORT}:localhost:${WEB_PORT} <user>@<IP_VPS>  rồi mở http://localhost:${WEB_PORT}  (mật khẩu: ${ADMIN_PASSWORD})"
echo "  6. Xem log trực tiếp: journalctl -u bigo-recorder -f"
