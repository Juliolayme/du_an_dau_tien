# Ghi hình Bigo Live 24/7 trên VPS Linux (2 GB RAM) + OneDrive 1 TB

Bộ script siêu nhẹ (~150–300 MB RAM, không dùng PyTorch/Playwright), chạy nền 24/7 bằng `systemd`:
- Ghi đồng thời danh sách ID trong `/opt/bigo-vps/usernames.txt` bằng `rust-srec`.
- Tự nạp lại `usernames.txt` khi bạn sửa file (không cần restart).
- Tự gộp phiên live thành `<nickname> - <tiêu đề> - <ngày giờ VN>.mp4`.
- Tự cắt tối đa 3 clip ngắn **9:16 (`720x1280` nền mờ blur)** bắt khúc **dance + âm thanh sôi nổi** bằng thuần `ffmpeg`.
- Dùng `rclone move` đẩy thẳng sang `OneDrive/bigo_records/<YYYY-MM-DD>/` (và `shorts/`) rồi xóa file tạm trên VPS.

## Cài đặt nhanh (Ubuntu / Debian)
```bash
git clone <link_repo_cua_ban> bigo_live
cd bigo_live
sudo bash vps/setup.sh
```

Chép file `rclone.conf` từ máy Windows lên VPS:
```powershell
scp C:\Users\ADMIN\AppData\Roaming\rclone\rclone.conf root@<IP_VPS>:/opt/bigo-vps/rclone.conf
```

Kiểm tra và bật chạy 24/7 trên VPS:
```bash
rclone --config /opt/bigo-vps/rclone.conf about onedrive:
sudo systemctl start bigo-recorder
journalctl -u bigo-recorder -f
```

## Tùy chọn thêm (sửa trong `/etc/systemd/system/bigo-recorder.service`)
- Thêm `--no-shorts` nếu chỉ muốn ghi & gộp video dài (nhẹ CPU nhất).
- Thêm `--shorts-only` nếu chỉ muốn giữ clip ngắn 9:16 trên OneDrive.
- Sửa xong nhớ chạy: `sudo systemctl daemon-reload && sudo systemctl restart bigo-recorder`.
