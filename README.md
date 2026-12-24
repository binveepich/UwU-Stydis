# UwU-Stydis

**Theo dõi một phiên OwO qua dashboard ngay trên trình duyệt.** UwU-Stydis là dự án Python có bảng tổng quan, nhật ký và trang cài đặt. Nếu bạn chỉ muốn xem giao diện hoạt động như thế nào, hãy bắt đầu với **Preview**: dữ liệu được mô phỏng, không cần đăng nhập Discord hay cung cấp token.

![Minh họa các bước mở Stydis Preview trong PowerShell](docs/images/mo-preview.gif)

> Hình động là minh họa, không phải bản ghi màn hình. Các dòng và số liệu trong Preview là dữ liệu giả.

## Bạn có thể làm gì?

- Xem **Overview & Console**: trạng thái phiên mẫu, số liệu và nhật ký cập nhật trực tiếp.
- Vào **Settings** để thử thay đổi, lưu và khôi phục cài đặt mẫu. Thay đổi chỉ được giữ trong bộ nhớ khi Preview đang chạy.
- Tìm hiểu cách dự án tổ chức lịch tác vụ, hàng đợi lệnh và giao diện dashboard.

![Minh họa các khu vực Overview, Console và Settings](docs/images/kham-pha-dashboard.gif)

## Bắt đầu: chạy thử trên Windows

Bạn không cần biết lập trình. Hãy làm lần lượt các bước dưới đây trên máy tính Windows có kết nối Internet. Hướng dẫn sử dụng Python **3.13** và PowerShell; chưa được xác nhận trên máy cài đặt sạch.

### 1. Tải dự án

1. Trên trang GitHub của dự án, bấm nút màu xanh **Code** → **Download ZIP**.
2. Mở thư mục **Downloads**, nhấp chuột phải vào tệp ZIP vừa tải → **Extract All… / Giải nén tất cả** → **Extract / Giải nén**.
3. Mở thư mục vừa giải nén. Đây là thư mục có các tệp `README.md`, `requirements.txt` và `preview_dashboard.py`.

### 2. Cài Python

1. Tải Python 3.13 cho Windows từ [python.org](https://www.python.org/downloads/).
2. Mở tệp cài đặt. Nếu thấy ô **Add Python to PATH**, hãy đánh dấu trước khi chọn **Install Now**.
3. Cài xong, đóng cửa sổ PowerShell đang mở (nếu có) rồi mở lại ở bước tiếp theo.

### 3. Mở PowerShell trong thư mục dự án

Trong thư mục chứa `preview_dashboard.py`, bấm vào **thanh địa chỉ** ở đầu cửa sổ File Explorer, gõ `powershell` rồi nhấn **Enter**. Một cửa sổ màu xanh hoặc đen sẽ mở ra; hãy để cửa sổ này mở trong suốt lúc chạy thử.

### 4. Chuẩn bị chương trình

Sao chép từng dòng bên dưới, dán vào PowerShell bằng chuột phải hoặc **Ctrl + V**, sau đó nhấn **Enter**. Đợi dòng trước chạy xong và dấu nhắc xuất hiện trở lại rồi mới chạy dòng tiếp theo.

```powershell
py -3.13 -m venv .venv
```

Dòng đầu tạo một thư mục môi trường riêng cho chương trình. Tiếp theo, tải và cài các thành phần cần thiết:

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

Bước này cần Internet và có thể mất vài phút. Bạn chỉ cần làm lại bước 4 khi thiết lập một bản tải mới hoặc khi cần cài lại các thành phần.

### 5. Mở dashboard

```powershell
.\.venv\Scripts\python.exe preview_dashboard.py
```

Trình duyệt thường sẽ tự mở. Nếu không, mở Chrome hoặc Edge và truy cập **[http://127.0.0.1:7270](http://127.0.0.1:7270)** trên cùng máy tính. Hãy giữ cửa sổ PowerShell mở để dashboard tiếp tục hoạt động.

Muốn dừng, quay lại cửa sổ PowerShell và nhấn **Ctrl + C**. Lần sau, mở PowerShell trong thư mục dự án và chạy lại lệnh ở bước 5; không cần cài lại nếu thư mục `.venv` vẫn còn.

## Nếu gặp sự cố

| Hiện tượng | Cách xử lý |
| --- | --- |
| `py` không được nhận diện hoặc không tìm thấy Python 3.13 | Cài Python 3.13, đóng và mở lại PowerShell, rồi thử lại từ bước 4. |
| Không tìm thấy `requirements.txt` hoặc `preview_dashboard.py` | Bạn có thể đang mở PowerShell sai thư mục. Quay lại bước 3 và kiểm tra các tệp trong thư mục dự án. |
| Lỗi khi cài các thành phần | Kiểm tra kết nối Internet và chạy lại lệnh cài đặt ở bước 4. |
| Không mở được trang | Kiểm tra PowerShell còn đang chạy và mở đúng địa chỉ hiển thị trong cửa sổ đó. |
| Cổng 7270 đang được sử dụng | Chạy `.\.venv\Scripts\python.exe preview_dashboard.py --port 8080` rồi mở [http://127.0.0.1:8080](http://127.0.0.1:8080). |

## Về chế độ chạy với tài khoản thật

Preview không kết nối Discord và không gửi lệnh thật. Mã ứng dụng trong `main.py` là luồng selfbot sử dụng tài khoản người dùng; [Discord cấm tự động hóa tài khoản người dùng](https://support.discord.com/hc/en-us/articles/115002192352-Automated-User-Accounts-Self-Bots) và việc đó có thể khiến tài khoản bị xử lý. Hãy dùng Preview để trải nghiệm giao diện. Không chia sẻ token, tệp cấu hình cá nhân hoặc nhật ký có chứa thông tin nhạy cảm.

Tệp [settings.json.example](settings.json.example) là cấu hình mẫu. [Hướng dẫn cài đặt chi tiết](SETTINGS_GUIDE.md) giải thích các nhóm tùy chọn và thời điểm có hiệu lực. Dashboard mặc định chỉ lắng nghe trên `127.0.0.1`.

<details>
<summary>Thông tin bổ sung cho người phát triển</summary>

- [main.py](main.py) kết nối [scheduler](core/scheduler.py), [hàng đợi](core/transport.py), [bộ đọc phản hồi](core/replies.py) và [các tác vụ](modules).
- [data/config.py](data/config.py) mô tả và xác thực cấu hình; [web/bot_state.py](web/bot_state.py) lưu trạng thái và bộ đệm log; [web/server.py](web/server.py) phục vụ dashboard.
- [preview_dashboard.py](preview_dashboard.py) tạo dữ liệu giả cho giao diện. Khi nhận cảnh báo xác minh trong luồng ứng dụng, chương trình tạm dừng gửi lệnh và thông báo cho người vận hành.

Chạy kiểm thử cục bộ với dữ liệu giả:

```powershell
.\.venv\Scripts\python.exe -m pip install pytest
.\.venv\Scripts\python.exe tools/check.py
```

</details>

## Nguồn và giấy phép

UwU-Stydis là fork của [discord-selfbot-owo-bot của ahihiyou20](https://github.com/ahihiyou20/discord-selfbot-owo-bot). Mã được phát hành theo [GNU GPLv3](LICENSE).
