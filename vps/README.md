# Ghi hình Bigo Live 24/7 + Web Dashboard trên VPS Linux (2 GB RAM)

Bộ công cụ siêu nhẹ (~40–150 MB RAM, không dùng PyTorch/Playwright), chạy nền 24/7 bằng `systemd` kèm **Web Dashboard quản lý trực tiếp trên điện thoại & máy tính**:
- **Tổng quan realtime:** số phòng đang `LIVE`, RAM/CPU/ổ đĩa VPS, dung lượng trống OneDrive 1 TB, nút Restart `rust-srec` & Gộp ngay.
- **Quản lý Streamer trực tiếp:** dán thêm 1 hoặc nhiều ID cùng lúc, bật/tắt ghi, đổi ưu tiên (`HIGH`/`NORMAL`), gắn ghi chú/tag, xóa ID.
- **Cấu hình trực tiếp trên web:** bật/tắt tự cắt clip ngắn **9:16 (`720x1280` nền mờ blur)** bắt khúc **dance + âm thanh sôi nổi**, chỉnh thời lượng clip, số clip tối đa, video full vào hàng chờ duyệt hay xóa đi chỉ giữ shorts.
- **Duyệt video & đăng YouTube:** xem trước video full, sửa tiêu đề/mô tả/tags rồi bấm **Duyệt & đăng YouTube** hoặc **Từ chối**.
- **Giới hạn mỗi ngày:** mặc định 20 video và 35 GB, tính theo giờ Việt Nam.
- **Duyệt kho OneDrive:** xem file `shorts/` (và video dài đã đẩy trước đây) theo từng ngày, tải về hoặc xóa trực tiếp.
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
sudo systemctl restart bigo-recorder
```

Cookie đăng nhập có cờ `Secure`, nên **không đăng nhập được qua `http://<IP_VPS>:8080`**. Dùng một trong hai cách:
- **HTTPS:** đặt dashboard sau reverse proxy có chứng chỉ (Caddy, Nginx, Cloudflare Tunnel...).
- **SSH tunnel** (không cần tên miền), chạy trên máy cá nhân rồi mở `http://localhost:8080` bằng Chrome hoặc Firefox:
  ```bash
  ssh -L 8080:localhost:8080 ubuntu@<IP_VPS>
  ```

Đăng nhập bằng mật khẩu bạn đã đặt ở `ADMIN_PASSWORD`.

## Cập nhật từ bản cũ
Kéo code mới, chạy lại `setup.sh` rồi khởi động lại dịch vụ. **Phải truyền lại `ADMIN_PASSWORD`** và các biến khác bạn đang dùng, vì `setup.sh` ghi lại file service:
```bash
sudo ADMIN_PASSWORD="mat_khau_cua_ban" bash vps/setup.sh
```
```bash
sudo systemctl restart bigo-recorder
```

## Biến môi trường
Truyền khi chạy `setup.sh`, ví dụ `sudo ADMIN_PASSWORD="..." MAX_GB_PER_DAY=50 bash vps/setup.sh`.

| Biến | Mặc định | Ý nghĩa |
|---|---|---|
| `MAX_VIDEOS_PER_DAY` | `20` | Số video full (MP4 đã ghép) mỗi ngày. `0` = không giới hạn |
| `MAX_GB_PER_DAY` | `35` | Tổng dung lượng tải về mỗi ngày (GB). `0` = không giới hạn |
| `BANDWIDTH_QUOTA_GB` | `1536` | Hạn mức băng thông tháng, tính cả vào + ra (gói Lightsail 12$ ở Sydney). `0` = không so hạn mức |
| `VAPID_SUBJECT` | `https://bigo-live.duckdns.org` | Địa chỉ liên hệ (`https:` hoặc `mailto:`) gửi kèm thông báo đẩy, Apple bắt buộc có |
| `YT_PRIVACY` | `public` | `public`, `unlisted` hoặc `private` |

Cách tính giới hạn:
- Ngày tính theo giờ `Asia/Ho_Chi_Minh`; 0:00 bộ đếm về 0 và tự ghi lại.
- Phiên đang ghi hoặc chờ gộp được **giữ chỗ trước**: 15 video xong + 5 phiên đang ghi là đủ 20, không mở thêm phiên. Phiên đang ghi luôn được chạy hết, nên số GB có thể vượt mức một chút.
- Khi suất trong ngày sắp hết, streamer `HIGH` được ghi trước. Phiên `NORMAL` đang ghi không bị cắt ngang.
- Streamer **VIP** không bị các giới hạn trên chặn (xem bên dưới).
- Ổ đĩa trống dưới **5 GB**: tạm ngừng ghi mọi người trừ VIP, **kể cả phiên đang ghi** (phần đã ghi vẫn được ghép). Ghi lại khi trống từ 6 GB **và** còn tối đa 50 FLV chờ ghép. Ghép xong không giải phóng thêm chỗ, vì MP4 to bằng FLV; phải duyệt hoặc từ chối video.

## Cài app lên iPhone & bật thông báo
Cần iOS 16.4 trở lên.

1. Mở **https://bigo-live.duckdns.org** bằng **Safari**.
2. Bấm **Chia sẻ** → **Thêm vào MH chính** → **Thêm**.
3. Mở app **Bigo** từ màn hình chính (không phải từ Safari) và đăng nhập lại, vì app không dùng chung đăng nhập với Safari.
4. Tab **Tổng quan** → **⚙ Cài đặt** → **Bật thông báo** → **Cho phép**.
5. Bấm **Gửi thử** để kiểm tra.

App sẽ báo khi:
- Băng thông tháng vượt 70% và 90% hạn mức (mỗi mốc 1 lần/tháng).
- Ổ đĩa còn dưới 5 GB, và dưới `min_free_gb` (mỗi mức tối đa 1 lần/6 giờ).
- Hơn 50 FLV chờ ghép (tối đa 1 lần/6 giờ), hoặc một việc xử lý chạy quá 2 giờ (1 lần/việc).
- Video đăng YouTube xong (kèm link), hết quota hoặc lỗi.

Nếu lỡ bấm "Không cho phép": **Cài đặt iPhone → Thông báo → Bigo** để bật lại. Khoá gửi thông báo tự tạo ở `/opt/bigo-vps/secrets/vapid.json`; xoá file này thì mọi thiết bị phải bật lại thông báo.

## Ghép video & hàng đợi
- Các đoạn FLV được ghép bằng `-c copy` (không encode lại), chỉ mất thời gian chép file.
- Phiên có nhiều độ phân giải (vd lúc PK) được tách thành **mỗi độ phân giải 1 video**, tên có `[360x640]`, tiêu đề có "(phần 2)". Cả phiên chỉ tính 1 suất trong giới hạn ngày.
- Chỉ encode lại khi ghép copy bị lỗi. Encode và cắt clip chạy ưu tiên thấp, 1 luồng CPU; toàn hệ thống chỉ có 1 ffmpeg chạy cùng lúc. Có phiên cần ghép thì việc cắt clip tự tạm dừng rồi chạy tiếp.
- Ghép cần chỗ trống bằng dung lượng cả phiên. Thiếu chỗ thì phiên nằm lại hàng đợi (có ghi trong Nhật ký) cho tới khi bạn duyệt/từ chối bớt video.
- Tab **Tổng quan** hiện số FLV chờ ghép, việc đang chạy và thời gian chạy.
- Đoạn không ghép được nằm ở `data/raw/failed/`. Muốn thử lại thì chuyển về `data/raw/`.

## Streamer VIP (luôn ghi)
Ở tab **Streamers**, đổi cột **Ưu tiên** của ID sang **⭐ VIP**. Khi đó:
- Vẫn ghi dù đã đủ 20 video, 35 GB hay ổ đĩa sắp đầy (video VIP vẫn được tính vào tổng trong ngày).
- Luôn có 2 luồng ghi trống chỉ dành cho VIP, nên chỉ nên đặt **tối đa 2 VIP**.
- Dò live mỗi 15 giây thay vì 60 giây.
- Khi ổ đĩa dưới 5 GB, hoặc VIP đang live mà chưa ghi được vì hết luồng, phiên của người khác bị **cắt ngang**. Phần đã ghi của họ vẫn được gộp thành video.

Không phần mềm nào bảo đảm 100%: vẫn mất vài giây đầu trước khi dò thấy live, và không ghi được khi VPS mất mạng, ổ đĩa đầy hẳn, Bigo lỗi hoặc phòng đặt mật khẩu. Công cụ không tự xoá video chờ duyệt để lấy chỗ, nên hãy duyệt hằng ngày.

## Băng thông
Thẻ **Băng thông** đọc bộ đếm của card mạng mặc định (`/sys/class/net/<interface>/statistics`), nên là số của **cả máy**, gồm cả proxy Squid chạy chung.
- Ngày và tháng tính theo giờ Việt Nam, 1 GB = 10^9 byte. Hóa đơn của AWS có thể lệch một chút vì cách tính riêng.
- Số được lưu vào `data/bandwidth.json` mỗi 5 phút và khi dừng dịch vụ; reboot thì cộng dồn tiếp (mất điện đột ngột có thể thiếu tối đa 5 phút cuối).
- Chỉ đếm từ lúc cài bản này. Phần đã dùng trước đó trong tháng không có trong số liệu, hãy xem thêm ở trang Lightsail.
- Dự báo cuối tháng = đã dùng + tốc độ trung bình từ đầu tháng (hoặc từ lúc bắt đầu đo) × thời gian còn lại.

## Đăng YouTube
Làm một lần. Bước 1–4 làm trên máy cá nhân.

1. **Tạo project:** vào [Google Cloud Console](https://console.cloud.google.com/) → chọn project → **New Project**.
2. **Bật API:** **APIs & Services → Library** → tìm **YouTube Data API v3** → **Enable**.
3. **Tạo OAuth client:**
   - Mở **Google Auth Platform** (OAuth consent screen), chọn loại **External**, điền tên app và email. Thêm tài khoản Google giữ kênh YouTube vào **Test users**.
   - Vào **Audience → Publish app** để chuyển sang **In production**. Nếu để ở trạng thái **Testing**, refresh token hết hạn sau 7 ngày. Khi đăng nhập ở bước 4, Google có thể cảnh báo app chưa xác minh; bấm **Advanced** để đi tiếp với app của chính bạn.
   - **Clients → Create client** → loại **Desktop app** → tải file JSON về, đổi tên thành `client_secret.json`.
4. **Lấy token** (trình duyệt sẽ mở ra, chọn đúng kênh cần đăng):
   ```bash
   pip install google-auth-oauthlib
   ```
   ```bash
   python vps/youtube_auth.py --client-secret client_secret.json --out token.json
   ```
5. **Chép 2 file lên VPS:**
   ```bash
   scp client_secret.json token.json root@<IP_VPS>:/opt/bigo-vps/secrets/
   ```
   ```bash
   ssh root@<IP_VPS> "chmod 600 /opt/bigo-vps/secrets/*"
   ```

Không cần khởi động lại dịch vụ. Không đưa 2 file này lên GitHub (đã có trong `.gitignore`).

**Lưu ý quan trọng**
- **Video có thể bị khoá riêng tư:** YouTube giới hạn video đăng từ project API chưa qua kiểm duyệt (tạo sau 28/7/2020) ở chế độ **private**, dù `YT_PRIVACY=public`. Muốn đăng công khai cần gửi [đơn audit](https://support.google.com/youtube/contact/yt_api_form). Hãy đăng thử 1 video trước: file trên VPS bị xoá ngay sau khi đăng thành công.
- **Video dài hơn 15 phút** cần kênh đã [xác minh số điện thoại](https://www.youtube.com/verify).
- **Hết quota:** video được đánh dấu "Chờ quota" và tự đăng lại sau khi quota đặt lại lúc 0:00 giờ Thái Bình Dương (14h–15h giờ Việt Nam).
- **Lỗi mạng:** tự thử lại và nối tiếp phần đã tải, kể cả khi dịch vụ khởi động lại. Quá 10 lần liên tiếp thì chuyển sang "Lỗi", bấm **Thử lại** trên web.
- Video được khai báo là *không dành cho trẻ em*.
