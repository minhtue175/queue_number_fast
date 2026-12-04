# Nhận số thứ tự — Nụ Photobooth

Web bốc số bằng Python tiêu chuẩn và SQLite, không cần cài thư viện để chạy server.
Giao diện tiếng Việt, tự đồng bộ hàng chờ và vé với trang quản trị.

## Chạy local

1. Cài Python 3.10 trở lên.
2. Sao chép `.env.example` thành `.env`, đặt `ADMIN_USERNAME`, `ADMIN_PASSWORD` mới.
3. Tạo khóa bằng `python -c "import secrets; print(secrets.token_hex(32))"` rồi dùng kết quả cho `SECRET_KEY`.
4. Chạy `python -B server.py`, mở <http://localhost:8000>.

Không có tài khoản mặc định. Thiếu cấu hình admin thì khách vẫn bốc số được, nhưng đăng nhập admin trả 503. Biến môi trường hosting được ưu tiên hơn `.env`. Giá trị trong `.env` viết trực tiếp, không bọc dấu nháy.

| Biến | Ý nghĩa |
| --- | --- |
| `PORT` | Mặc định `8000`, Render tự cấp giá trị |
| `ADMIN_USERNAME` | Tên đăng nhập quản trị |
| `ADMIN_PASSWORD` | Mật khẩu mới, dài và khó đoán; khoảng trắng được giữ nguyên |
| `SECRET_KEY` | Khóa ngẫu nhiên ít nhất 32 ký tự trên Render; giữ ổn định giữa các lần khởi động |
| `DB_FILE` | Đường dẫn SQLite; mặc định `queue.db` cạnh `server.py` |

## Triển khai Render

- Runtime: Python 3; Build Command: `python --version`; Start Command: `python -B server.py`.
- Health Check Path: `/healthz` (kiểm tra kết nối và bảng dữ liệu).
- Đặt `ADMIN_USERNAME`, `ADMIN_PASSWORD`, `SECRET_KEY` trong **Environment** trước khi deploy. Thiếu cấu hình sẽ dừng khởi động trên Render để tránh triển khai nhầm.
- Đổi tài khoản/mật khẩu cũ vì bản trước đã chứa thông tin đăng nhập trong source công khai. Session cũ không còn hợp lệ.
- Chạy **một instance** với SQLite. Nhiều instance cần DB dịch vụ dùng chung và điều chỉnh backend.

**Lưu dữ liệu:** Render Free dùng filesystem tạm; SQLite có thể mất khi restart, redeploy hoặc service ngủ. Free cũng có thời gian chờ khởi động khi ít truy cập. Đây là giới hạn hạ tầng, không phải cơ chế reset số theo ngày. Xem [Render Free](https://render.com/docs/free).

Để giữ hàng chờ qua deploy/restart, gắn [persistent disk](https://render.com/docs/disks) vào dịch vụ trả phí, ví dụ mount `/var/data`, rồi đặt `DB_FILE=/var/data/queue.db`. Free không hỗ trợ persistent disk; nếu vẫn dùng Free và cần lưu bền vững thì phải chuyển backend sang DB bên ngoài. Bản này chưa có adapter Postgres.

Nếu chuyển DB hiện tại sang disk, sao lưu SQLite nhất quán trước khi đổi `DB_FILE` (dùng SQLite backup API hoặc dừng server khi copy; không copy riêng `.db` đang có WAL). Repo không chứa dữ liệu vận hành. File `queue.db` local được giữ lại và ngừng theo dõi bởi Git.

## Hành vi hàng chờ

- Số bắt đầu từ 1 mỗi ngày theo giờ Việt Nam (UTC+7), không dùng ngày của điện thoại.
- Cấp số và kiểm tra idempotency trong cùng transaction; gửi lại cùng khóa trong ngày nhận lại cùng vé.
- Khách giữ vé và khóa retry trong `localStorage`, qua được F5/mất phản hồi. Nút lấy lượt mới tạo khóa mới sau khi vé hoàn tất.
- Reset admin xóa vé hôm nay và đưa bộ đếm về 0 trong cùng transaction. Máy khách gỡ vé cũ khi đồng bộ; reset không thể hoàn tác.
- Khách hoàn tất vé bằng `ticket_id` và `checksum`, theo FIFO. Admin có thể hoàn tất một vé bất kỳ hoặc số đầu tiên đang chờ.
- Token admin ký HMAC, hết hạn sau 8 giờ, đi trong header Authorization. Tối đa 10 yêu cầu đăng nhập/phút cho toàn server. Đăng xuất gỡ token khỏi trình duyệt; token đã sao chép vẫn dùng được tới khi hết hạn hoặc đổi `SECRET_KEY`.
- Cập nhật khoảng 2 giây khi có vé/mở admin; 10 giây khi chưa có vé, giãn tối đa 30 giây khi lỗi, dừng khi tab ẩn. Mở tab lại để đồng bộ.
- Dữ liệu quá 30 ngày được dọn khi phát sinh vé đầu tiên của ngày mới.

Hiệu ứng động chỉ hỗ trợ kiểm tra trực quan. Web không ngăn được chụp màn hình hay xác minh ảnh chụp có hợp lệ; nhân viên cần kiểm tra trạng thái trực tiếp. Chưa có cơ chế chống một người dùng nhiều trình duyệt/thiết bị để lấy nhiều lượt.

## Kiểm thử

Backend dùng thư viện chuẩn và DB tạm:

```sh
python -B -m unittest discover -s tests -v
```

Kiểm thử trình duyệt cần Node.js, Google Chrome và Playwright (công cụ test, không phải dependency của ứng dụng):

```sh
npm install --no-save --package-lock=false playwright
node tests/browser_check.cjs
node tests/browser_check.cjs --live
```

Lệnh mặc định tự chạy server với DB tạm, không đụng `queue.db` local. `--live` chỉ mở trang, chụp kích thước 320/390/1440px và gọi GET status trên Render; không tạo, hoàn tất hay reset vé. Ảnh lưu tại `artifacts/browser/` và không commit. Có thể đặt `PLAYWRIGHT_MODULE` là đường dẫn module đã cài, hoặc `BROWSER_CHANNEL=msedge` để dùng Edge.

Test gồm: phân quyền, token giả/hết hạn, file nội bộ, dữ liệu API sai, vé/FIFO, retry đồng thời, nhiều khách cấp số, qua ngày/reset; UI kiểm tra F5 khác múi giờ, mất phản hồi sau cấp số, storage bị chặn, admin đồng bộ, focus bàn phím, reduced motion và polling tab ẩn.

## Mã nguồn

- `server.py`: API, SQLite và danh sách file public được phép phục vụ.
- `index.html`: giao diện khách/admin, polling và hiệu ứng canvas.
- `schema.sql`: cấu trúc bảng/index tham chiếu; server tự tạo khi chạy.
- `tests/`: kiểm thử backend và trình duyệt.

Backend Node.js tham chiếu cũ đã được gỡ để tránh deploy nhầm bản có tài khoản/token viết cứng. Backend Python không cần `requirements.txt`.
