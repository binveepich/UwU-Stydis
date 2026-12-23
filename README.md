# UwU-Stydis

UwU-Stydis là dự án Python cho một phiên OwO với một tài khoản. Mã gồm lịch tác vụ, hàng đợi lệnh, bộ đọc phản hồi, các module tính năng và dashboard Flask. Preview cho phép xem dashboard, thử cài đặt và quan sát log bằng dữ liệu giả ngay trên máy.

## Chạy preview trên Windows

Dùng Python 3.13 và mở PowerShell trong thư mục repo.

```powershell
py -3.13 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe preview_dashboard.py
```

Dashboard preview mở ở [127.0.0.1:7270](http://127.0.0.1:7270). Nếu cổng đang bận, chạy với `--port 8080`. Thêm `--no-browser` để tự mở địa chỉ trong trình duyệt. Nhấn Ctrl+C trong PowerShell để dừng.

- **Overview & Console** hiển thị trạng thái phiên, số liệu mẫu, bộ lọc và luồng log trực tiếp.
- **Settings** cho phép thử sửa, lưu và khôi phục mặc định. Giá trị được giữ trong bộ nhớ đến khi dừng preview.

## Mã ứng dụng

`main.py` là điểm vào của ứng dụng và đọc `settings.json` tại gốc repo. [Tệp mẫu](settings.json.example) để trống thông tin tài khoản và URL webhook. [Hướng dẫn cài đặt](SETTINGS_GUIDE.md) mô tả từng nhóm khóa và thời điểm thay đổi có hiệu lực.

Dashboard của ứng dụng cũng mặc định lắng nghe trên `127.0.0.1`.

Khi nhận cảnh báo xác minh, ứng dụng tạm dừng gửi lệnh và thông báo cho người vận hành. Cấu hình cá nhân, log và trạng thái được lưu cục bộ.

Luồng selfbot của mã gốc sử dụng tài khoản người dùng. Discord cấm cách tự động hóa này bên ngoài API bot/OAuth2. Preview là cách chạy thử giao diện và kiểm tra mã bằng dữ liệu giả. [Chính sách selfbot của Discord](https://support.discord.com/hc/en-us/articles/115002192352-Automated-User-Accounts-Self-Bots)

## Đọc mã theo luồng

1. [main.py](main.py) ghép [scheduler](core/scheduler.py), [hàng đợi](core/transport.py), [bộ đọc phản hồi](core/replies.py) và [các tác vụ](modules).
2. [data/config.py](data/config.py) mô tả các trường cài đặt và xác thực đầu vào.
3. [web/bot_state.py](web/bot_state.py) giữ snapshot trạng thái và bộ đệm log.
4. [web/server.py](web/server.py) phục vụ trạng thái, cài đặt và luồng log qua Flask.
5. [preview_dashboard.py](preview_dashboard.py) tạo dữ liệu giả và khởi chạy dashboard cục bộ.

## Kiểm thử

```powershell
.\.venv\Scripts\python.exe -m pip install pytest
.\.venv\Scripts\python.exe tools/check.py
```

Bộ test chạy cục bộ với dữ liệu giả. Lệnh kiểm tra cũng xác minh mã Python và manifest của thư viện vendored.

## Nguồn và giấy phép

UwU-Stydis là fork của [discord-selfbot-owo-bot của ahihiyou20](https://github.com/ahihiyou20/discord-selfbot-owo-bot). Mã trong repo phát hành theo [GNU GPLv3](LICENSE).
