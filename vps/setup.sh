#!/usr/bin/env bash
# Cài đặt môi trường ghi hình Bigo Live 24/7 cho VPS Ubuntu/Debian (2 GB RAM)
# Chạy bằng quyền root: sudo bash vps/setup.sh
set -euo pipefail

APP_DIR="/opt/bigo-vps"
SREC_RELEASE="rust-srec-v0.9.0"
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

echo "=== 2. Cài ffmpeg, python3, requests và rclone ==="
apt-get update -qq
apt-get install -y -qq ffmpeg curl python3 python3-requests ca-certificates
if ! command -v rclone >/dev/null 2>&1; then
  curl -sSL https://rclone.org/install.sh | bash
fi

echo "=== 3. Tải rust-srec (${SREC_RELEASE}) và chép script vào ${APP_DIR} ==="
mkdir -p "${APP_DIR}/bin" "${APP_DIR}/data" "${APP_DIR}/srec_home"
if [ ! -x "${APP_DIR}/bin/rust-srec" ]; then
  curl -sSL -o "${APP_DIR}/bin/rust-srec" \
    "https://github.com/hua0512/rust-srec/releases/download/${SREC_RELEASE}/rust-srec-x86_64-unknown-linux-gnu"
  chmod +x "${APP_DIR}/bin/rust-srec"
fi

cp "${REPO_DIR}/vps/record_vps.py" "${APP_DIR}/record_vps.py"
if [ ! -f "${APP_DIR}/usernames.txt" ]; then
  cp "${REPO_DIR}/usernames.txt" "${APP_DIR}/usernames.txt"
fi

echo "=== 4. Tạo dịch vụ systemd bigo-recorder.service ==="
cat << 'EOF' > /etc/systemd/system/bigo-recorder.service
[Unit]
Description=Bigo Live 24/7 Recorder & OneDrive Uploader
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
WorkingDirectory=/opt/bigo-vps
ExecStart=/usr/bin/python3 -u /opt/bigo-vps/record_vps.py \
  --srec /opt/bigo-vps/bin/rust-srec \
  --usernames-file /opt/bigo-vps/usernames.txt \
  --work-dir /opt/bigo-vps/data \
  --srec-home /opt/bigo-vps/srec_home \
  --remote onedrive:bigo_records \
  --rclone-config /opt/bigo-vps/rclone.conf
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
echo "  1. Chép file rclone.conf từ máy Windows lên VPS tại: /opt/bigo-vps/rclone.conf"
echo "     (ví dụ trên Windows PowerShell: scp C:\\Users\\ADMIN\\AppData\\Roaming\\rclone\\rclone.conf root@<IP_VPS>:/opt/bigo-vps/rclone.conf)"
echo "  2. Kiểm tra OneDrive: rclone --config /opt/bigo-vps/rclone.conf about onedrive:"
echo "  3. Bật chạy 24/7:    systemctl start bigo-recorder"
echo "  4. Xem log trực tiếp: journalctl -u bigo-recorder -f"
echo "  5. Thêm/bớt ID:      nano /opt/bigo-vps/usernames.txt (tự nạp lại, không cần restart!)"
