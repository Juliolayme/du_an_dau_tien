# Ghi hình Bigo Live 24/7 + Web Dashboard trên VPS Linux (2 GB RAM)

Bộ công cụ siêu nhẹ (~40–150 MB RAM, không dùng PyTorch/Playwright), chạy nền 24/7 bằng `systemd` kèm **Web Dashboard quản lý trực tiếp trên điện thoại & máy tính**:
- **Tổng quan realtime:** số phòng đang `LIVE`, RAM/CPU/ổ đĩa VPS, dung lượng trống OneDrive 1 TB, nút Restart `rust-srec` & Gộp ngay.
- **Quản lý Streamer trực tiếp:** dán thêm 1 hoặc nhiều ID cùng lúc, bật/tắt ghi, đổi ưu tiên (`HIGH`/`NORMAL`), gắn ghi chú/tag, xóa ID.
- **Cấu hình trực tiếp trên web:** bật/tắt tự cắt clip ngắn **9:16 (`720x1280` nền mờ blur)** bắt khúc **dance + âm thanh sôi nổi**, chỉnh thời lượng clip, số clip tối đa, chế độ đẩy cả video dài hay chỉ shorts lên OneDrive.
- **Duyệt kho OneDrive:** xem file video dài và `shorts/` theo từng ngày, tải về hoặc xóa trực tiếp.
- **Nhật ký realtime & đăng nhập bảo mật** bằng mật khẩu (`ADMIN_PASSWORD`).

## Cài đặt nhanh (Ubuntu / Debian)
```bash
git clone https://github.com/tamanhluxury/du_an_dau_tien.git bigo_live
cd bigo_live
sudo ADMIN_PASSWORD="mat_khau_cua_ban" bash vps/setup.sh
```

Chép file `rclone.conf` từ máy Windows lên VPS:
```powershell
scp C:\Users\ADMIN\AppData\Roaming\rclone\rclone.conf root@<IP_VPS>:/opt/bigo-vps/rclone.conf
```

Bật dịch vụ 24/7 và mở cổng web (nếu VPS có bật UFW):
```bash
rclone --config /opt/bigo-vps/rclone.conf about onedrive:
sudo ufw allow 8080/tcp 2>/dev/null || true
sudo systemctl start bigo-recorder
```

Mở trình duyệt truy cập: **`http://<IP_VPS>:8080`** và đăng nhập bằng mật khẩu bạn đã đặt ở `ADMIN_PASSWORD`.
