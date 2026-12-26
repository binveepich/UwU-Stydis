<div align="center">

![UwU-Stydis: dashboard theo dõi một phiên OwO](docs/images/banner.png)

# 🐾 UwU-Stydis

**Theo dõi một phiên OwO qua dashboard ngay trên trình duyệt** ✨

![Python 3.13](https://img.shields.io/badge/Python-3.13-3776AB?logo=python&logoColor=white)
![Windows](https://img.shields.io/badge/Windows-PowerShell-0078D4)
![Flask](https://img.shields.io/badge/Flask-3.1-000000?logo=flask)
[![Giấy phép GPLv3](https://img.shields.io/badge/License-GPLv3-34d399)](LICENSE)

[🚀 Chạy thử](#-chạy-thử-trong-3-bước) · [🎨 Giao diện](#-khám-phá-giao-diện) · [🧩 Cách hoạt động](#-cách-hoạt-động) · [🛟 Gặp sự cố](#-gặp-sự-cố) · [📚 Cài đặt chi tiết](SETTINGS_GUIDE.md)

</div>

---

## 👋 Stydis là gì?

UwU-Stydis là dự án Python gom trạng thái, số liệu, nhật ký và cài đặt của **một phiên OwO** vào một trang web chạy trên máy bạn.

Bạn mới ghé lần đầu? Hãy mở **Preview**. Chế độ này dùng dữ liệu giả nên bạn **không cần đăng nhập Discord, không cần token** và không có lệnh thật nào được gửi đi. 🎈

![Dashboard chuyển qua các trạng thái, trang Cài đặt và giao diện sáng](docs/images/demo.png)

<sub>📸 Các ảnh giao diện trong README được chụp từ Preview. Mọi con số và dòng nhật ký đều là dữ liệu giả.</sub>

## ✨ Có gì bên trong?

| | Tính năng | Bạn nhận được |
| :---: | --- | --- |
| 🐱 | **Trạng thái rõ ràng** | Chú mèo và một câu tiếng Việt cho biết phiên đang chạy, đang nghỉ hay cần bạn kiểm tra |
| 📊 | **Tổng quan** | Cowoncy, Hunt, Battle, Pray / Curse, Gem và Guild Boss trên một màn hình |
| 🖥️ | **Nhật ký trực tiếp** | Dòng mới tự hiện, lọc theo mức, tìm theo từ khóa và xuất ra tệp |
| ⏱️ | **Đo thời gian lệnh** | Xem lệnh gần nhất chờ hàng đợi, gửi đi và nhận phản hồi mất bao lâu |
| ⚙️ | **Cài đặt dễ hiểu** | Mỗi mục có tên và giải thích tiếng Việt, gõ không dấu vẫn tìm được |
| ✨ | **Mượt trên mọi máy** | Hiệu ứng đầy đủ cho máy khỏe, hiệu ứng nhẹ cho máy yếu, hoặc để Stydis tự chọn |
| 🎨 | **Hợp gu của bạn** | Nền sáng hoặc tối, bốn màu chủ đạo, dùng được trên màn hình điện thoại |

## 🚀 Chạy thử trong 3 bước

![Ba bước: tạo môi trường, cài thành phần, mở Preview](docs/images/quickstart.png)

### 🎒 Chuẩn bị

1. **Tải dự án:** mở [bản phát hành mới nhất](https://github.com/binveepich/UwU-Stydis/releases/latest), tải tệp `uwu-stydis-b….zip` trong mục **Assets**, rồi giải nén.
2. **Cài Python 3.13** từ [python.org](https://www.python.org/downloads/). Nếu thấy ô **Add Python to PATH**, hãy đánh dấu ô đó.
3. **Mở PowerShell đúng chỗ:** vào thư mục có tệp `preview_dashboard.py`, bấm vào thanh địa chỉ của File Explorer, gõ `powershell` rồi nhấn **Enter**.

Sau đó chạy lần lượt từng lệnh. Đợi lệnh trước xong rồi mới chạy lệnh tiếp theo.

### 1️⃣ Tạo môi trường riêng

```powershell
py -3.13 -m venv .venv
```

### 2️⃣ Cài các thành phần

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

### 3️⃣ Mở dashboard 🎉

```powershell
.\.venv\Scripts\python.exe preview_dashboard.py
```

Trình duyệt thường tự mở. Nếu không, hãy vào **[http://127.0.0.1:7270](http://127.0.0.1:7270)** trên cùng máy đó.

> [!TIP]
> Giữ cửa sổ PowerShell mở khi đang xem. Nhấn **Ctrl + C** để dừng. Lần sau, bạn chỉ cần chạy lại bước 3️⃣.

## 🖥️ Dùng như một ứng dụng Windows

Cửa sổ riêng với ba màn hình **Chạy**, **Tài khoản** và **Cài đặt**. Bạn nhập token và ID kênh ngay trong ứng dụng, rồi bấm **Chạy** hoặc **Dừng**. Hãy đọc [lưu ý về tài khoản thật](#-trước-khi-dùng-tài-khoản-thật) trước.

Sau bước 1️⃣ ở trên, chạy:

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements-app.txt
```

```powershell
.\.venv\Scripts\python.exe app.py
```

Muốn có một thư mục với `Stydis.exe`, chạy được trên máy Windows không cài Python, hãy xem [cách đóng gói](SETTINGS_GUIDE.md#25-đóng-gói-thành-stydisexe).

Stydis chỉ chạy một tài khoản. Token được mã hóa cho riêng người dùng Windows của bạn. Khi OwO yêu cầu xác minh, bot tạm dừng, cửa sổ hiện lên kèm âm thanh để bạn tự giải captcha. Chi tiết ở [mục 24 của hướng dẫn](SETTINGS_GUIDE.md).

## 🎨 Khám phá giao diện

### 🗺️ Bản đồ dashboard

![Dashboard được đánh số từ 1 đến 6](docs/images/tour.png)

| Số | Khu vực | Xem gì ở đây? |
| :---: | --- | --- |
| **1** | 🚦 Trạng thái | Phiên đang làm gì và còn bao lâu thì tự dừng |
| **2** | 📊 Số liệu | Số lượt, tốc độ mỗi giờ, Cowoncy và số cảnh báo |
| **3** | ✨ Vừa diễn ra | Các hoạt động mới nhất, viết ngắn gọn bằng tiếng Việt |
| **4** | ⏱️ Thời gian | Thời gian hoạt động so với thời gian nghỉ |
| **5** | 🔧 Thông tin kỹ thuật | Bấm để xem kênh, gem, thời gian xử lý lệnh gần nhất và địa chỉ dashboard |
| **6** | 🧭 Chuyển trang | Đổi giữa **Tổng quan**, **Nhật ký** và **Cài đặt** |

Bấm biểu tượng bảng màu ở góc dưới bên trái để đổi nền sáng, nền tối và màu chủ đạo. Trên điện thoại, nút này nằm ở góc trên bên phải.

> [!TIP]
> Máy chạy chậm? Vào **Cài đặt** → **Giao diện** rồi chọn **Nhẹ**. Ở chế độ **Tự động**, Stydis tự chuyển sang hiệu ứng nhẹ khi đo thấy trang bị giật.

### 🚦 Nhìn là biết phiên đang làm gì

![Bốn trạng thái: nghỉ ngắn, nghỉ dài, cần xác minh và tạm dừng](docs/images/states.png)

Khi gặp yêu cầu xác minh, ứng dụng dừng gửi lệnh và thông báo để bạn tự xử lý.

### 🖥️ Nhật ký trực tiếp

![Nhật ký có bộ lọc mức độ, ô tìm kiếm và nút xuất tệp](docs/images/console.png)

### ⚙️ Cài đặt dễ tìm

Thời gian tính bằng giây được đổi sẵn ra phút và giờ. Nút **Về mặc định** chỉ điền lại giá trị gốc, bạn bấm **Lưu lại** thì mới áp dụng.

![Trang Cài đặt với các nhóm tùy chọn và ô tìm kiếm](docs/images/settings.png)

Trong Preview, bạn cứ thoải mái thử. Thay đổi chỉ nằm trong bộ nhớ và mất khi đóng chương trình. 🧪

<details>
<summary><b>🌗 Xem giao diện sáng và tối</b></summary>

| ☀️ Sáng | 🌙 Tối |
| :---: | :---: |
| ![Dashboard giao diện sáng](docs/images/overview-light.png) | ![Dashboard giao diện tối](docs/images/overview-dark.png) |

</details>

<details>
<summary><b>📱 Xem trên màn hình điện thoại</b></summary>

![Dashboard ở kích thước điện thoại](docs/images/phones.png)

Ảnh mô phỏng kích thước điện thoại. Preview chỉ mở được trên máy đang chạy nó. Với ứng dụng chính, truy cập từ thiết bị khác cần bật chế độ LAN có HTTPS và mật khẩu theo [hướng dẫn cài đặt](SETTINGS_GUIDE.md).

</details>

## 🧩 Cách hoạt động

![Luồng dữ liệu của Preview và của ứng dụng](docs/images/flow.png)

Preview đưa dữ liệu giả thẳng vào dashboard. Ứng dụng chính chọn việc đến hạn, xếp lệnh vào hàng đợi, đọc phản hồi rồi cập nhật trạng thái.

## 🛟 Gặp sự cố?

| 😵 Hiện tượng | 💡 Cách xử lý |
| --- | --- |
| Không nhận lệnh `py` hoặc không thấy Python 3.13 | Cài Python 3.13, đóng rồi mở lại PowerShell |
| Không tìm thấy `requirements.txt` hoặc `preview_dashboard.py` | Mở lại PowerShell trong đúng thư mục chứa hai tệp này |
| Lỗi khi cài thành phần | Kiểm tra Internet rồi chạy lại bước 2️⃣ |
| Không mở được trang | Kiểm tra PowerShell còn chạy và mở đúng địa chỉ được in ra |
| Cổng 7270 đang bận | Thêm `--port 8080` vào cuối lệnh ở bước 3️⃣, rồi mở [http://127.0.0.1:8080](http://127.0.0.1:8080) |

## 🔐 Trước khi dùng tài khoản thật

> [!WARNING]
> `main.py` là luồng selfbot dùng tài khoản người dùng. [Discord cấm tự động hóa tài khoản người dùng](https://support.discord.com/hc/en-us/articles/115002192352-Automated-User-Accounts-Self-Bots), nên tài khoản có thể bị xử lý. Hãy dùng Preview nếu bạn chỉ muốn xem giao diện.

- 🙈 Không chia sẻ token, tệp `settings.json` hoặc nhật ký có thông tin nhạy cảm.
- 🏠 Dashboard mặc định chỉ mở trên chính máy bạn, tại `127.0.0.1`.
- 📄 [settings.json.example](settings.json.example) là cấu hình mẫu, còn [SETTINGS_GUIDE.md](SETTINGS_GUIDE.md) giải thích từng tùy chọn.

## 🛠️ Dành cho người phát triển

<details>
<summary><b>📁 Cấu trúc mã nguồn</b></summary>

| Đường dẫn | Vai trò |
| --- | --- |
| [preview_dashboard.py](preview_dashboard.py) | Chạy dashboard bằng dữ liệu giả |
| [main.py](main.py) | Điểm vào của ứng dụng chính |
| [app.py](app.py), [desktop/](desktop) | Ứng dụng Windows: cửa sổ, tài khoản và tiến trình bot |
| [core/](core) | [Scheduler](core/scheduler.py), [hàng đợi](core/transport.py), [đọc phản hồi](core/replies.py) và nhật ký |
| [modules/](modules) | Từng tác vụ như Hunt, Pray, Gems |
| [pack/](pack) | Đóng gói ứng dụng thành `Stydis.exe` |
| [data/config.py](data/config.py) | Mô tả và kiểm tra cấu hình |
| [web/](web) | [Máy chủ](web/server.py), [trạng thái](web/bot_state.py) và giao diện |
| [tests/](tests) | Kiểm thử bằng dữ liệu giả |

Hunt và Battle có cooldown riêng, tối thiểu 15 giây. Pray và Curse dùng chung cooldown, tối thiểu 300 giây.

</details>

<details>
<summary><b>🧪 Chạy kiểm thử</b></summary>

```powershell
.\.venv\Scripts\python.exe -m pip install pytest
```

```powershell
.\.venv\Scripts\python.exe tools/check.py
```

</details>

## 💚 Nguồn và giấy phép

UwU-Stydis là fork của [discord-selfbot-owo-bot](https://github.com/ahihiyou20/discord-selfbot-owo-bot) do **ahihiyou20** phát triển. Mã được phát hành theo [GNU GPLv3](LICENSE).

Giao diện dùng biểu tượng [Lucide](https://lucide.dev) ([giấy phép ISC](web/static/lucide-LICENSE.txt)) và phông [Be Vietnam Pro](https://github.com/bettergui/BeVietnamPro) ([giấy phép OFL](web/static/fonts/OFL.txt)).
