# Hướng dẫn `settings.json`

> Sửa `settings.json` bằng Notepad++/VS Code, giữ đúng dấu phẩy và ngoặc; sai cú pháp thì bot báo lỗi (kèm số dòng, số cột) và dừng với mã thoát 5.

**Quy tắc chung**

- Khi chạy, bot tự thêm các key mới còn thiếu, và tự đổi tên các key của bản cũ sang tên mới (mục 15). Mỗi lần có thay đổi, bot ghi lại `settings.json` (không còn tạo file sao lưu `settings.json.bakN` từ p19). Key nào bot không biết (gõ sai tên) sẽ bị báo một lần ở log: `unknown key(s) in settings.json`.
- File này liệt kê MỌI key. Từ nay, prompt nào thêm key cấu hình phải cập nhật file này.
- Giá trị bí mật như `token`, `dashboard.password` và `webhook.url` phải nằm trong cấu hình cục bộ.

## 1. Khóa cấp cao

| Key | Ý nghĩa | Kiểu | Mặc định | Giá trị cho phép | Ví dụ | Code đọc | Trạng thái |
|---|---|---|---|---|---|---|---|
| `token` | Token đăng nhập Discord của tài khoản chạy bot (xem mục 13). | chuỗi | `""` | token hợp lệ | `"<TOKEN_CUA_BAN>"` | `data/config.py:251`, kiểm tra ở `data/config.py:531`, `core/bot.py:70` | đang dùng |
| `channel` | ID kênh "spam" nơi bot gõ lệnh OwO. Phải là số. | chuỗi số | `""` | ID kênh (bật Developer Mode, chuột phải kênh, Copy Channel ID) | `"123456789012345678"` | `data/config.py:255`, `main.py:338`, `core/bot.py:82` | đang dùng |
| `daily` | Bật/tắt `owo daily`. Thời điểm lần sau được lưu ở `data/state.json`. | chuỗi | `"YES"` | `"YES"` / `"NO"` | `"YES"` | `data/config.py:259`, `modules/daily.py:43` | đang dùng |
| `log_level` | Mức chi tiết của file log của lần chạy này (`logs/bot_NGÀY_GIỜ.log`, xem mục 12). | chuỗi | `"INFO"` | `"DEBUG"`, `"INFO"`, `"WARNING"`, `"ERROR"` | `"DEBUG"` | `data/config.py:263`, `main.py:292` | đang dùng |
| `auto_stop_seconds` | Tự dừng bot sau N giây (`0` = không tự dừng). Tham số dòng lệnh `--max-runtime-seconds <giây>` thắng giá trị này. | số | `0` | `>= 0` | `1800` | `data/config.py:270`, `main.py:123`, `main.py:350` | đang dùng |
| `reply_timeout_seconds` | Số giây bot chờ câu trả lời của OwO cho **mỗi** lệnh (mục 17). Hết giờ: log `WARN send reply timeout (10s) for hunt (1/3)`, lệnh được tính là không có trả lời và **không** được gửi lại. Tối thiểu 1. Thiếu key thì bot tự thêm với giá trị mặc định. (p11: key này được đưa lại; p09 đã đổi nó thành hằng số.) | số | `10` | `>= 1` | `10` | `data/config.py:23`, `data/config.py:532`, `core/bot.py:119`, `core/transport.py:601` | đang dùng |
| `command_prefix` | Tiền tố lệnh OwO, **gồm cả dấu phân cách**. Mặc định `"owo "` (có dấu cách). Nếu server dùng prefix khác (`owo prefix <mới>`), đổi ở đây. Ví dụ prefix `"o"` → lệnh thành `oh`, `ob`, `opray`, `odaily`, `ouse 070`, `ocash`, `olootbox all`, `ows`; prefix `"uwu "` → `uwu h`, `uwu b`... Dòng chat exp (`owo`, `uwu`, câu trích dẫn) là tin nhắn thường, **không** dùng tiền tố. Câu trả lời của OwO không phụ thuộc tiền tố. Log lúc khởi động: `command prefix: "o" (short: oh, ob, opray, odaily...)`. | chuỗi | `"owo "` | chuỗi ngắn (tối đa 12 ký tự), không bắt đầu bằng khoảng trắng | `"o"` | `data/config.py:308`, `core/commands.py:25`, `main.py:294`, `web/bot_state.py:165` | đang dùng |
| `use_short_commands` | Gửi `owo h` (săn) và `owo b` (chiến đấu) thay cho `owo hunt` / `owo battle`. Đây là hai dạng rút gọn OwO-Dusk dùng (`misc.json`, alias.hunt.shortform / alias.battle.shortform). `false` = gửi tên đầy đủ. Các lệnh khác không có dạng rút gọn trong Dusk nên giữ nguyên. | boolean | `true` | `true` / `false` | `true` | `data/config.py:314`, `modules/hunt.py:55`, `main.py:295`, `core/commands.py` | đang dùng |
| `boss` | Bật/tắt xử lý boss của guild (port từ OwO-Dusk `core/cogs/boss.py`): khi OwO đăng boss (tin Components V2 có chữ `runs away` và nút `guildboss_fight`) **ở bất kỳ kênh nào của guild** (p07; trước đó chỉ kênh spam), bot bấm nút tham gia. `false` = bỏ qua mọi boss, ở mọi kênh. Boss trả lời tin của người khác, hoặc nhắc người khác, bị bỏ qua. | boolean | `true` | `true` / `false` | `true` | `data/config.py:316`, `modules/boss.py:124`, `modules/guild_boss.py:116` | đang dùng |
| `boss_join_chance_percent` | Xác suất (%) tham gia **mỗi** boss guild (p07). Bot tung xúc xắc một lần cho mỗi boss: `0` = không bao giờ tham gia, `100` = luôn tham gia, `80` = khoảng 8/10 boss. Chỉ có tác dụng khi `boss` là `true`. Boss bị bỏ qua vì xúc xắc được ghi một dòng `guild boss ... not joined (join chance N %)`. Giá trị sai (chữ, âm, trên 100) → cảnh báo và dùng `80`. | số | `80` | `0` đến `100` | `50` | `data/config.py:317`, `modules/guild_boss.py:120` | đang dùng |

## 2. Gem (`gems`)

| Key | Ý nghĩa | Kiểu | Mặc định | Giá trị cho phép | Ví dụ | Code đọc | Trạng thái |
|---|---|---|---|---|---|---|---|
| `gems` | Khối gem (đổi tên từ `gm` và các `gm_*` của bản cũ, p09). Key nào còn thiếu thì bot tự thêm với giá trị mặc định. | đối tượng | `{"enabled": "YES", "kinds": ["hunt", "empower", "lucky"], "tier_order": "highest", "special_enabled": false}` | | | `data/config.py:279` | đang dùng |
| `gems.enabled` | Bật/tắt module gem: đọc câu trả lời hunt để biết loại gem nào đang chạy; chỉ khi thiếu loại cần dùng mới gửi `owo inv` rồi `owo use ...`; mở lootbox/crate từ inventory vừa lấy. Loại cần dùng chọn bằng `gems.kinds`. | chuỗi | `"YES"` | `"YES"` / `"NO"` | `"YES"` | `data/config.py:279`, `modules/gems.py:84`, `modules/gems.py:94`, `core/events.py:91`, `core/events.py:208`, `core/banner.py:138`, `web/bot_state.py:166` | đang dùng |
| `gems.kinds` | Các loại gem muốn luôn bật: `"hunt"` (gem1), `"empower"` (gem3), `"lucky"` (gem4), `"special"` (gem 079-085; chỉ có tác dụng khi `gems.special_enabled` = `true`; OwO nhận tối đa 2 lần dùng mỗi giờ). | danh sách chuỗi | `["hunt", "empower", "lucky"]` | các giá trị trên | `["hunt", "empower"]` | `data/config.py:280-286`, `modules/gems.py:87`, `core/banner.py:139` | đang dùng |
| `gems.tier_order` | Dùng bậc nào trước khi inventory có nhiều bậc: `"highest"` (fabled trước) hoặc `"lowest"` (common trước). | chuỗi | `"highest"` | `"highest"` / `"lowest"` | `"lowest"` | `data/config.py:287-291`, `modules/gems.py:299` | đang dùng |
| `gems.special_enabled` | Cho phép dùng gem đặc biệt (ID 079–085). `false` = không bao giờ gửi `owo use` cho các ID này, kể cả khi có trong `gems.kinds` (lớp chặn thứ hai). | boolean | `false` | `true` / `false` | `false` | `data/config.py:292-293`, `modules/gems.py:190`, `core/banner.py:139` | đang dùng |

## 3. Weapon crate (`weapons`)

| Key | Ý nghĩa | Kiểu | Mặc định | Giá trị cho phép | Ví dụ | Code đọc | Trạng thái |
|---|---|---|---|---|---|---|---|
| `weapons` | Khối weapon crate (đổi tên từ `wm`, p09; giá một crate luôn là 40 shard, cố định trong code, không cấu hình được, p23). | đối tượng | `{"enabled": "YES"}` | | | `data/config.py:294` | đang dùng |
| `weapons.enabled` | Bật/tắt mua weapon crate (`owo ws`, `owo buy 100`). Nếu `"NO"` thì task weapon không được tạo. | chuỗi | `"YES"` | `"YES"` / `"NO"` | `"NO"` | `data/config.py:294`, `modules/weapons.py:41`, `modules/weapons.py:46`, `modules/hunt.py:147`, `core/events.py:93` | đang dùng |

## 4. Pray (`pray`)

| Key | Ý nghĩa | Kiểu | Mặc định | Giá trị cho phép | Ví dụ | Code đọc | Trạng thái |
|---|---|---|---|---|---|---|---|
| `pray` | Khối Pray / Curse. | đối tượng | `{"enabled": "YES", "action": "pray"}` | | | `data/config.py:297` | đang dùng |
| `pray.enabled` | Bật/tắt tác vụ Pray / Curse. Đổi tên từ `pm`. | chuỗi | `"YES"` | `"YES"` / `"NO"` | `"YES"` | `data/config.py:297`, `modules/pray.py:26`, `core/events.py:95` | đang dùng |

Chọn `pray.action` là `"pray"` hoặc `"curse"`. Hai lệnh dùng chung bộ đếm cooldown, kể cả khi đổi lựa chọn trong lúc chạy.

### Cooldown theo lệnh

| Khóa | Tối thiểu và mặc định |
| --- | ---: |
| `cooldowns.hunt_seconds` | 15 giây |
| `cooldowns.battle_seconds` | 15 giây |
| `cooldowns.pray_curse_seconds` | 300 giây |

Có thể đặt giá trị cao hơn, kể cả số thập phân. Lưu trong **Settings** hoặc sửa `settings.json` rồi khởi động lại. Dashboard từ chối giá trị dưới sàn. Nếu nhập trực tiếp giá trị không hợp lệ, ứng dụng dùng ngưỡng mặc định và ghi cảnh báo. Hunt và Battle có lịch độc lập. Cooldown bắt đầu khi bộ gửi gọi HTTP. Phản hồi của máy chủ, giới hạn gửi và trạng thái tạm dừng có thể kéo dài lần chờ.

Khi đọc cấu hình cũ, ứng dụng tự đổi `auto_stop_minutes`, `deep_sleep.work_minutes` và `deep_sleep.sleep_minutes` sang khóa tính bằng giây. Nếu đã có cả hai khóa, giá trị tính bằng giây được ưu tiên. CLI cũ `--max-runtime <phút>` vẫn được đọc và chuyển sang giây.

Stydis lưu lần gửi gần nhất của Hunt, Battle và nhóm Pray / Curse cùng thời gian chờ do máy chủ trả về trong `data/state.json`. Sau khi khởi động lại, thời gian đã trôi qua được trừ khỏi khoảng chờ. Nếu bạn vừa đổi cooldown, giá trị mới được tính từ lần gửi gần nhất. Pray / Curse dùng chung mốc này và chỉ chờ số giây còn lại. Khi tiến trình bị ngắt giữa một lần gửi và chưa rõ kết quả, lần khởi động kế tiếp tính một khoảng cooldown đầy đủ cho lệnh đó.

Các khóa cooldown có hiệu lực sau khi khởi động lại.

## 5. Lịch ngủ (`sleep`)

| Key | Ý nghĩa | Kiểu | Mặc định | Giá trị cho phép | Ví dụ | Code đọc | Trạng thái |
|---|---|---|---|---|---|---|---|
| `sleep` | Khối lịch ngủ (chu kỳ chạy rồi nghỉ). | đối tượng | `{"enabled": "YES", "active_seconds": [420, 1140], "break_seconds": [222, 999]}` | | | `data/config.py:298` | đang dùng |
| `sleep.enabled` | Bật/tắt lịch ngủ (đổi tên từ `sm`). Độ dài mỗi khoảng xem `sleep.active_seconds` và `sleep.break_seconds`. | chuỗi | `"YES"` | `"YES"` / `"NO"` | `"YES"` | `data/config.py:298`, `core/scheduler.py:105`, `core/scheduler.py:251`, `core/banner.py:144` | đang dùng |
| `sleep.active_seconds` | Độ dài ngẫu nhiên của mỗi khoảng "chạy" khi `sleep.enabled` = YES: `[nhỏ nhất, lớn nhất]` (giây). Đổi tên từ `sleep_active_seconds`. | danh sách 2 số | `[420, 1140]` | `0 <= nhỏ <= lớn` | `[420, 1140]` | `data/config.py:300`, `core/scheduler.py:106`, `core/banner.py:145` | đang dùng |
| `sleep.break_seconds` | Độ dài ngẫu nhiên của mỗi khoảng "ngủ" khi `sleep.enabled` = YES: `[nhỏ nhất, lớn nhất]` (giây). Đổi tên từ `sleep_break_seconds`. | danh sách 2 số | `[222, 999]` | `0 <= nhỏ <= lớn` | `[222, 999]` | `data/config.py:302`, `core/scheduler.py:107`, `core/banner.py:146` | đang dùng |

## 6. Chat exp (`chat_exp`)

| Key | Ý nghĩa | Kiểu | Mặc định | Giá trị cho phép | Ví dụ | Code đọc | Trạng thái |
|---|---|---|---|---|---|---|---|
| `chat_exp` | Khối chat exp (EM), đổi tên từ `em` (p09). Key nào còn thiếu thì bot tự thêm với giá trị mặc định. | đối tượng | `{"enabled": "YES", "types": ["owo", "uwu", "quote"], "interval_seconds": [30, 90], "quote_source": "auto"}` | | | `data/config.py:304`, `data/config.py:385` | đang dùng |
| `chat_exp.enabled` | Bật/tắt chat exp (từ `em.text`). `"YES"` = luân phiên các loại trong `chat_exp.types`, mỗi lần cách nhau `chat_exp.interval_seconds` giây, chạy song song với hunt/battle. Các dòng EM không chờ trả lời (OwO không trả lời chúng). | chuỗi | `"YES"` | `"YES"` / `"NO"` | `"YES"` | `data/config.py:304`, `modules/exp.py:91`, `core/events.py:97` | đang dùng |
| `chat_exp.types` | Các loại trong luân phiên: `"owo"` (chữ `owo` trơn), `"uwu"` (chữ `uwu` trơn), `"quote"` (một câu trích dẫn). Mỗi vòng được xáo trộn nên mỗi loại có đúng một lần trong vòng. `[]` = không gửi gì. Từ `em.types`. Không còn key `em.owo`: có `"owo"` trong danh sách này là đủ. | danh sách chuỗi | `["owo", "uwu", "quote"]` | `"owo"`, `"uwu"`, `"quote"` | `["owo", "quote"]` | `data/config.py:385` (hàm `_chat_exp_settings`), `modules/exp.py:88` | đang dùng |
| `chat_exp.interval_seconds` | Khoảng nghỉ ngẫu nhiên giữa hai lần gửi EM: `[nhỏ nhất, lớn nhất]` (giây). Từ `em.interval_seconds`. | danh sách 2 số | `[30, 90]` | `0 <= nhỏ <= lớn` | `[30, 90]` | `data/config.py:385`, `modules/exp.py:94` | đang dùng |
| `chat_exp.quote_source` | Nguồn câu trích dẫn. `"auto"` = thử API dummyjson (một lần, chờ tối đa 5 s), lỗi thì lấy dòng trong `data/quotes.txt` (lỗi chỉ ghi ở mức DEBUG); `"local"` = chỉ file, không gọi mạng; `"api"` = chỉ API, lỗi thì lần đó không gửi gì. Từ `em.quote_source`. | chuỗi | `"auto"` | `"auto"` / `"local"` / `"api"` | `"local"` | `data/config.py:385`, `modules/exp.py:126` | đang dùng |

## 7. Bán (`sell`)

| Key | Ý nghĩa | Kiểu | Mặc định | Giá trị cho phép | Ví dụ | Code đọc | Trạng thái |
|---|---|---|---|---|---|---|---|
| `sell` | Khối chứa hai key bên dưới. Thiếu khối này thì bot tự thêm với mặc định (`enable` = tắt). | đối tượng | `{"enable": "NO", "types": "all"}` | | | `data/config.py:42` (NEW_KEY_DEFAULTS) | đang dùng |
| `sell.enable` | Bật/tắt `owo sell` (mỗi 30-60 phút). Mặc định: tắt (`"NO"`). | chuỗi | `"NO"` | `"YES"` / `"NO"` | `"NO"` | `modules/sell.py:24`, `core/events.py:101` | đang dùng |
| `sell.types` | Đối số của lệnh `owo sell`. | chuỗi | `"all"` | `all`, `common`, `uncommon`, `rare`... (theo OwO) | `"all"` | `modules/sell.py:36` | đang dùng |

## 8. Webhook (`webhook`)

| Key | Ý nghĩa | Kiểu | Mặc định | Giá trị cho phép | Ví dụ | Code đọc | Trạng thái |
|---|---|---|---|---|---|---|---|
| `webhook` | Khối thông báo webhook Discord (p12): một URL cho mọi sự kiện và một công tắc cho từng loại. Xem mục 22. | đối tượng | `{"url": "", "events": {...}}` | | | `data/config.py:61`, `data/config.py:94` (chuyển `webhook.link`), `core/webhook.py:62` | đang dùng |
| `webhook.url` | URL webhook Discord (bí mật; lấy ở Cài đặt kênh > Tích hợp > Webhooks > Sao chép URL). Trống = không gửi gì, không có lỗi. Thay cho `webhook.link` của p01-p11: khi khởi động, bot chuyển giá trị cũ sang đây (chỉ khi `webhook.url` còn trống). Sự kiện captcha dùng URL này trước, rồi đến các giá trị tương thích cũ trong `captcha.webhook_url` (p05b) và `config/captcha.json`. | chuỗi | `""` | URL webhook hoặc trống | `"<URL_WEBHOOK_CUA_BAN>"` | `core/webhook.py:143` (`resolve_url`), `core/webhook.py:290` (`send_event`), `core/log.py` (che giá trị) | đang dùng |
| `webhook.events` | Công tắc từng loại sự kiện: `captcha`, `lootbox`, `crate`, `boss`, `rare_gem`, `low_cowoncy`, `error`, `start_stop`. `false` = loại đó không gửi. Thiếu key thì coi là bật. Bảng sự kiện ở mục 22. | đối tượng | tất cả `true` | `true` / `false` cho từng loại | `{"lootbox": false}` | `core/webhook.py:100` (`event_enabled`) | đang dùng |
| `webhook.events.captcha` | Gửi cảnh báo khi ứng dụng tạm dừng để người vận hành kiểm tra xác minh. | boolean | `true` | `true` / `false` | `false` | `core/webhook.py` | đang dùng |
| `webhook.events.lootbox` | Gửi thông báo khi mở một lootbox (p12). Mô tả trong tin là lời OwO nói sau "and finds". `false` = không gửi loại này; các loại khác không đổi. | boolean | `true` | `true` / `false` | `false` | `data/config.py:63` (mặc định), `core/webhook.py:100` (`event_enabled`, kiểm tra trong `send_event` tại `core/webhook.py:290`), gửi từ `modules/gems.py:385` (`box_message`, `core/webhook.py:246`) | đang dùng |
| `webhook.events.crate` | Gửi thông báo khi mở một crate hoặc boss crate (p12). `false` = không gửi loại này. | boolean | `true` | `true` / `false` | `false` | `data/config.py:63` (mặc định), `core/webhook.py:100` (`event_enabled`), gửi từ `modules/gems.py:385` (`box_message`, nhánh crate tại `core/webhook.py:250-251`) | đang dùng |
| `webhook.events.boss` | Gửi thông báo khi đã tham gia guild boss (p12). Kết quả thắng hay thua không được bot đọc, nên tin chỉ báo là đã tham gia. `false` = không gửi loại này. | boolean | `true` | `true` / `false` | `false` | `data/config.py:63` (mặc định), `core/webhook.py:100` (`event_enabled`), gửi từ `modules/boss.py:197` (`boss_joined_message`, `core/webhook.py:255`) | đang dùng |
| `webhook.events.rare_gem` | Gửi thông báo khi một gem đang hoạt động ở lượt hunt trước không còn ở lượt sau (đã hết). Nhận diện gem hiếm vẫn là TODO, cần mẫu thật. `false` = không gửi loại này. | boolean | `true` | `true` / `false` | `false` | `data/config.py:63` (mặc định), `core/webhook.py:100` (`event_enabled`), gửi từ `modules/gems.py:155` (`gem_depleted_message`, `core/webhook.py:260`) | đang dùng |
| `webhook.events.low_cowoncy` | Gửi thông báo khi số dư cowoncy dưới 1000 (`WEBHOOK_LOW_COWONCY`, `core/bot.py:43`). Loại này tối đa một tin mỗi 30 phút (`LOW_COWONCY_SECONDS` = 1800). `false` = không gửi loại này. | boolean | `true` | `true` / `false` | `false` | `data/config.py:63` (mặc định), `core/webhook.py:100` (`event_enabled`), gửi từ `core/bot.py:243` (`low_cowoncy_message`, `core/webhook.py:266`; giới hạn 30 phút tại `core/webhook.py:37`) | đang dùng |
| `webhook.events.error` | Gửi thông báo khi đủ 5 dòng ERROR trong một lần chạy (`ERROR_SPIKE` = 5). Sau 10 phút không có lỗi, lần đạt 5 tiếp theo lại được báo (`ERROR_QUIET_SECONDS` = 600). Không bị giới hạn tần suất chung. `false` = không gửi loại này. | boolean | `true` | `true` / `false` | `false` | `data/config.py:63` (mặc định), `core/webhook.py:100` (`event_enabled`), gửi từ `core/log.py:216` (hook ERROR) → `core/webhook.py:356` (`on_error`; hằng số tại `core/webhook.py:38-39`) | đang dùng |
| `webhook.events.start_stop` | Gửi thông báo khi bot bắt đầu (sau READY, khi dashboard đã chạy) và khi dừng (AutoStop, Ctrl+C, lỗi, gateway). Không bị giới hạn tần suất chung. `false` = không gửi loại này. | boolean | `true` | `true` / `false` | `false` | `data/config.py:63` (mặc định), `core/webhook.py:100` (`event_enabled`), gửi từ `main.py:153` (`start_message`, `core/webhook.py:275`) và `main.py:165` (`stop_message`, `core/webhook.py:280`) | đang dùng |
| `webhook.ping` | Bỏ từ p12: không có code nào đọc. Khi khởi động bot xóa key này khỏi file (log `removed N unused key(s)`). | — | — | — | — | (đã bỏ) | đã bỏ |

## 9. Cảnh báo xác minh

Khi nhận cảnh báo xác minh hoặc cấm tài khoản, ứng dụng tạm dừng gửi lệnh và thông báo cho người vận hành. Khởi động lại phiên sau khi bạn đã xử lý cảnh báo.

## 10. Giao diện console (`cli`)

| Key | Ý nghĩa | Kiểu | Mặc định | Giá trị cho phép | Ví dụ | Code đọc | Trạng thái |
|---|---|---|---|---|---|---|---|
| `cli` | Khối chứa hai key bên dưới (cách hiển thị trên console). | đối tượng | `{"verbose": false, "color": true}` | | | `data/config.py:271` | đang dùng |
| `cli.verbose` | `false`: console chỉ hiện các dòng của module (lệnh đã gửi, kết quả), cảnh báo `WARN` và lỗi `ERROR`; chi tiết kỹ thuật chỉ nằm ở file log của lần chạy (`logs/bot_NGÀY_GIỜ.log`). `true`: console hiện thêm các dòng `INFO` nội bộ và, khi `log_level` là `"DEBUG"`, cả các dòng `DEBUG`. | boolean | `false` | `true` / `false` | `false` | `data/config.py:275`, `main.py:144`, `main.py:293`, `core/log.py` (`ConsoleFilter`) | đang dùng |
| `cli.color` | `true`: banner, khối thông tin, cột mức log (`INFO` xanh lá, `WARN` vàng, `ERROR` đỏ, `CRIT` nền đỏ, `DEBUG` xám) và khối tóm tắt khi thoát dùng màu ANSI. `false`: không ghi mã màu nào. Banner được in **trước** khi nạp cấu hình, nên nó đọc riêng key này từ `settings.json` (không đọc được thì coi là `true`). Đặt `false` nếu console của bạn hiện ký tự lạ. | boolean | `true` | `true` / `false` | `true` | `data/config.py:276`, `main.py:136`, `main.py:272` (`core/banner.py` `peek_cli_color`), `main.py:293` | đang dùng |

### Giao diện console (p06, không có key mới)

Prompt 06 chỉ đổi cách hiển thị, **không thêm key nào** vào `settings.json`. Hai key `cli.verbose` và `cli.color` ở trên điều khiển toàn bộ phần này.

- **Banner**: logo `STYDIS` kiểu ANSI Shadow, dòng phụ `OwO selfbot · discum 1.4.1-stydis · single account` và một đường kẻ `─`. In đầu tiên (`core/banner.py`, gọi ở `main.py:272`). Nếu console không in được ký tự khung (ví dụ code page 1252), banner đổi sang `=== STYDIS ===`.
- **Khối thông tin** (sau khi tạo bot, `main.py:315`): `account` (luôn là `██████...████ (redacted)`, không bao giờ có ký tự nào của token), `channel`, `prefix`, `gems`, `sleep`, `deep`, `autostop`, `captcha` (kèm `webhook ✓` nếu đã có URL, `—` nếu chưa). Tính năng đang tắt hiện `off` hoặc `—`. Khối này in bằng `print`, nên luôn hiện bất kể `log_level`.
- **Dòng log trên console**: `HH:MM:SS LEVEL tag  nội dung`, ví dụ `18:30:45 INFO  hunt  owo h`. Cột mức log rộng 5 ký tự (`DEBUG`, `INFO `, `WARN `, `ERROR`, `CRIT `), cột `tag` tối đa 5 ký tự (`hunt`, `battl`, `pray`, `gems`, `sleep`, `event`, `send`, `gate`, `sys`...). File log của lần chạy (`logs/bot_NGÀY_GIỜ.log`, xem mục 12) **không đổi** định dạng (`YYYY-MM-DD HH:MM:SS | LEVEL | thành phần | nội dung`).
- **Dòng ngủ**: `💤 sleeping 52 min (until ~19:23)` và `💤 deep sleep 52 min (until ~19:23)`, giờ dậy được tính sẵn.
- **Tóm tắt khi thoát**: khối giữa hai đường kẻ `─` (thời gian chạy, số hunt/battle, số dư cowoncy nếu đã chạy `owo cash`, số lần pray, số lần `owo inv`/`owo use`, số cảnh báo/lỗi nếu có, lý do thoát). Chỉ in khi thoát bình thường (mã thoát 0: autoStop, `--max-runtime`, Ctrl+C, `deep_sleep.max_cycles`); thoát do lỗi thì không in. Chỉ hiện những gì bot đã đếm sẵn: không có dòng "Luck" (không nơi nào cộng dồn luck) và số dư cowoncy kèm mức thay đổi từ lúc bắt đầu (`Cowoncy: 35,729,503 (Δ -275)`, p11, mục 21).

## 11. Ngủ sâu (`deep_sleep`)

| Key | Ý nghĩa | Kiểu | Mặc định | Giá trị cho phép | Ví dụ | Code đọc | Trạng thái |
|---|---|---|---|---|---|---|---|
| `deep_sleep` | Khối ngủ sâu: một khoảng làm việc dài, rồi một lần ngủ dài, lặp lại. Trong lúc ngủ sâu không gửi lệnh nào; kết nối gateway (heartbeat) vẫn chạy. | đối tượng | `{"enabled": false, "work_seconds": [3600, 10800], "sleep_seconds": [3000, 7200], "max_cycles": 0}` | | | `data/config.py:318`, `data/config.py:363`, `core/scheduler.py:120` | đang dùng |
| `deep_sleep.enabled` | Bật/tắt ngủ sâu. `false` = không bao giờ ngủ sâu. | boolean | `false` | `true` / `false` | `false` | `data/config.py:376`, `core/scheduler.py:122` | đang dùng |
| `deep_sleep.work_seconds` | Độ dài ngẫu nhiên của mỗi khoảng làm việc: `[nhỏ nhất, lớn nhất]` (giây). | danh sách 2 số | `[3600, 10800]` | `0 < nhỏ <= lớn` | `[3600, 10800]` | `data/config.py:369`, `core/scheduler.py:123` | đang dùng |
| `deep_sleep.sleep_seconds` | Độ dài ngẫu nhiên của mỗi lần ngủ sâu: `[nhỏ nhất, lớn nhất]` (giây). | danh sách 2 số | `[3000, 7200]` | `0 < nhỏ <= lớn` | `[3000, 7200]` | `data/config.py:370`, `core/scheduler.py:124` | đang dùng |
| `deep_sleep.max_cycles` | Sau N chu kỳ (làm việc + ngủ) hoàn tất thì bot tự dừng, mã thoát 0. `0` = không giới hạn. | số nguyên | `0` | `>= 0` | `0` | `data/config.py:374`, `core/scheduler.py:125` | đang dùng |

- Chu kỳ: làm việc `deep_sleep.work_seconds` (ngẫu nhiên) → ngủ sâu `deep_sleep.sleep_seconds` (ngẫu nhiên) → làm việc lại. Khi bắt đầu ngủ sâu, scheduler và sender bị tạm dừng: không gửi lệnh nào. Kết nối gateway và heartbeat vẫn chạy.
- Ngủ ngắn (`sleep.enabled`, `sleep.active_seconds`, `sleep.break_seconds`) vẫn xảy ra trong mỗi khoảng làm việc.
- `deep_sleep.max_cycles` = N: sau khi N chu kỳ (làm việc + ngủ) hoàn tất, bot tự dừng với mã thoát 0. Lần ngủ sâu thứ N vẫn được thực hiện trước khi dừng.
- `--max-runtime-seconds` / `auto_stop_seconds` thắng: nếu hết giờ trong lúc ngủ sâu thì bot thoát ngay.
- Dòng trạng thái 5 phút: `cycle 2/5 | work 43m left` (đang làm việc) hoặc `deep sleep 72m left` (đang ngủ sâu).
- Log: `deep sleep: working 87m done, sleeping 72m until 14:23`, rồi `deep sleep: resuming`.

## 12. Dashboard web và file log theo từng lần chạy (`dashboard`, `log`)

Khối `dashboard` cấu hình dashboard cục bộ. Khối `log` cấu hình số tệp log cũ được giữ.

Key `dashboard.ip` được giữ để đọc cấu hình cũ. Ứng dụng mặc định dùng địa chỉ loopback.

| Key | Ý nghĩa | Kiểu | Mặc định | Giá trị cho phép | Ví dụ | Code đọc | Trạng thái |
|---|---|---|---|---|---|---|---|
| `dashboard` | Khối chứa cấu hình dashboard. | đối tượng | `{"enabled": true, "port": 7270, "ip": ""}` | | | `data/config.py:319`, `data/config.py:343` | đang dùng |
| `dashboard.enabled` | Bật dashboard trên máy đang chạy ứng dụng. Chế độ LAN là tùy chọn. | boolean | `true` | `true` / `false` | `true` | `main.py` | đang dùng |
| `dashboard.port` | Cổng TCP của dashboard. | số nguyên | `7270` | `1` đến `65535` | `7270` | `web/server.py` | đang dùng |
| `dashboard.ip` | Nhãn địa chỉ ở bản cũ. Chế độ LAN dùng `dashboard.lan_host`. | chuỗi | `""` | IPv4 hoặc rỗng | `""` | `data/config.py` | tương thích |
| `dashboard.password` | Mật khẩu của dashboard (p17, tùy chọn). **Trống hoặc không có key** = không đặt mật khẩu: dashboard chạy như trước. Khi đã đặt: mọi yêu cầu **thay đổi** cài đặt (`POST /api/settings`, nút **Lưu lại** trên trang Cài đặt) phải gửi header `X-Dashboard-Password` đúng mật khẩu; thiếu hoặc sai thì bot trả 401, trang hiện ô nhập mật khẩu và giữ nguyên các thay đổi chưa lưu. Trong chế độ mặc định, chỉ máy đang chạy ứng dụng đọc được trang và API. Khi bật LAN, mọi trang và API yêu cầu đăng nhập. Key này không có mặc định trong `NEW_KEY_DEFAULTS`, nên bot không tự thêm vào file. Không sửa được từ dashboard (mục 23); đổi bằng cách sửa `settings.json` rồi khởi động lại bot. Mật khẩu không bao giờ được ghi vào log (được che như token). | chuỗi | `""` (trống = tắt) | chuỗi bất kỳ; nên dài ít nhất 8 ký tự (ngắn hơn thì có cảnh báo khi khởi động) | `"<MAT_KHAU_CUA_BAN>"` | `web/server.py:57` (`_configured_password`), `web/server.py:61` (`_check_password`), `web/server.py:334` (chặn `POST`), `main.py:207` (cảnh báo khi khởi động), `core/log.py:71` (che trong log), `data/config.py:131` (không sửa được từ dashboard) | đang dùng |
| `log` | Khối chứa key bên dưới. | đối tượng | `{"max_files": 20}` | | | `data/config.py:353` | đang dùng |
| `log.max_files` | Số file log của các lần chạy được giữ lại trong `logs/`. Khi khởi động, nếu nhiều hơn số này thì xóa file CŨ NHẤT (so theo thời gian ghi trong TÊN file, không theo ngày sửa file). File của lần chạy hiện tại không bao giờ bị xóa. `0` = giữ tất cả, không xóa gì. | số nguyên | `20` | `>= 0` | `20` | `data/config.py:353`, `main.py:289`, `core/log.py:157` | đang dùng |

Ví dụ trong `settings.json`:

```json
{
  "dashboard": { "enabled": true, "port": 7270, "ip": "" },
  "log": { "max_files": 20 }
}
```

### Mật khẩu dashboard trên loopback

- Không đặt `dashboard.password` (hoặc để trống) thì không có mật khẩu, và hành vi như các bản trước.
- Khi đã đặt, chỉ các lần **lưu hoặc khôi phục** cài đặt cần mật khẩu. Trang cài đặt tự hỏi mật khẩu khi bị từ chối (401), rồi nhớ mật khẩu cho đến khi đóng trình duyệt. Mật khẩu không được hỏi bằng hộp thoại của trình duyệt.
- **Giới hạn, đọc trước khi đặt**:
  - Mật khẩu lưu dạng chữ thường trong `settings.json`, cùng file với `token`: ai đọc được file thì đọc được mật khẩu.
  - Dashboard dùng HTTP cục bộ trên loopback.
  - Không có giới hạn số lần nhập sai. Nên dùng mật khẩu dài.
  - Mật khẩu này bảo vệ thao tác ghi cấu hình. Trạng thái và log đọc được từ máy đang chạy ứng dụng.
- Khi khởi động bot in: `sys dashboard: no password set, ...` (cảnh báo) nếu chưa đặt; `sys dashboard: settings changes require password` nếu đã đặt; và một cảnh báo nữa nếu mật khẩu ngắn hơn 8 ký tự. Mật khẩu không xuất hiện trong dòng nào.
- Mật khẩu ngắn (dưới 6 ký tự) vẫn bị che trong log. Nếu rất ngắn, ví dụ 1 ký tự, mọi chỗ có ký tự đó trong log sẽ thành `<redacted>`.
- Đổi mật khẩu: sửa `settings.json` rồi khởi động lại bot. Mật khẩu mới chỉ được che trong log sau khi khởi động lại.

### Bật dashboard qua LAN

Trong `settings.json`, đặt `dashboard.lan_enabled` thành `true` và `dashboard.lan_host` thành IPv4 riêng của máy chạy Stydis. Đặt `dashboard.password` dài ít nhất 12 ký tự. Trỏ `dashboard.tls_cert` và `dashboard.tls_key` tới tệp PEM chứng chỉ và khóa riêng. Chứng chỉ cần chứa địa chỉ IP đó trong Subject Alternative Name và được thiết bị truy cập tin cậy. Có thể để tệp TLS trong thư mục `config/` đã được Git bỏ qua.

Sau khi khởi động lại, mở địa chỉ HTTPS hiển thị trong console. Chế độ này yêu cầu đăng nhập cho trang, API và luồng log. Phiên hết hạn sau 8 giờ. Nếu cấu hình TLS hoặc địa chỉ LAN không dùng được, ứng dụng ghi cảnh báo và thử mở dashboard trên loopback. [Cấu hình phiên Flask](https://flask.palletsprojects.com/en/stable/config/#SESSION_COOKIE_SECURE) · [Máy chủ HTTPS Cheroot](https://cheroot.cherrypy.dev/en/latest/pkg/cheroot.ssl.builtin/)

### Dashboard

- Cần gói `flask` (đã có trong `requirements.txt`: `python -m pip install -r requirements.txt`). Trang chạy hoàn toàn offline, không tải gì từ internet.
- Mở URL được in lúc khởi động, ví dụ `http://127.0.0.1:7270`, trên cùng máy.
- Nút **↻** trên thanh đầu tải lại trang (như F5). Bên cạnh là `Updated HH:MM:SS`, giờ của lần lấy dữ liệu thành công gần nhất.
- Thời gian (thẻ **Time** và dòng `Active` trên thanh đầu): **Uptime** là thời gian từ khi bot chạy. **Idle** (rảnh) là thời gian bot không farm: đang khởi động (`starting`), ngủ ngắn (`sleeping`), ngủ sâu (`deep_sleep`), tạm dừng (`paused`) hoặc đang giải captcha (`captcha`). **Active** = Uptime − Idle. Tỷ lệ Idle dưới 30 % màu xanh, 30–60 % màu vàng, trên 60 % màu đỏ. Thời gian được đếm theo lúc trạng thái đổi; bot dừng thì ngừng đếm.

- Trang hiển thị: trạng thái (Farming / Sleeping / Deep sleep / Paused / Captcha / Stopped), thời gian chạy, số hunt / battle / pray, số dư cowoncy kèm Δ so với lúc bắt đầu (chỉ có sau khi `owo cash` chạy, mục 21), số lần vào boss, số cảnh báo/lỗi, số lần hết thời gian chờ trả lời (timeout), gem đang chạy, giờ ngủ còn lại, đếm ngược autoStop, trạng thái captcha và log trực tiếp. Chỉ hiện những gì bot đã đếm sẵn. Footer hiện `discum 1.4.1-stydis` (bản discum đã vá, xem mục 20).
- API (JSON, chỉ đọc): `GET /api/status` (trang tự gọi mỗi 3 giây), `GET /api/logs?lines=200` (N dòng cuối của file log lần chạy này, mặc định 100, tối đa 5000), `GET /api/logs/stream` (Server-Sent Events: mỗi dòng log mới).
- **Bảo mật**: tài khoản luôn hiện là `██████...████`, không bao giờ có ký tự nào của token; dòng log trên dashboard đi qua cùng bộ lọc che bí mật như file log (token, API key, link webhook thành `<redacted>`).

### File log theo từng lần chạy

- Mỗi lần chạy `python main.py` tạo file mới `logs/bot_YYYY-MM-DD_HHMMSS.log` (giờ bắt đầu chạy), ví dụ `logs/bot_2026-11-14_035700.log`. Bot không còn ghi nối vào `bot.log`. Hai lần chạy trong cùng một giây thì file sau có thêm `_2`.
- `logs/latest.txt` chứa đúng một dòng: tên file log của lần chạy hiện tại (không dùng symlink vì Windows cần quyền admin).
- File `logs/bot.log` cũ (từ trước p08) được để nguyên, bot không xóa nó và không tính nó vào `log.max_files`.
- Định dạng dòng trong file không đổi: `YYYY-MM-DD HH:MM:SS | LEVEL | thành phần | nội dung`. Không còn giới hạn dung lượng 2 MB/file như `bot.log` cũ (mỗi lần chạy một file riêng; dọn bằng `log.max_files`).

## 13. Dữ liệu cục bộ

Giữ cấu hình tài khoản và URL webhook trong tệp cục bộ. Các ví dụ để trống thông tin nhận dạng.

## 14. Cấu hình gợi ý cho 1 tài khoản

Chỉ là mẫu với giá trị giả; thay bằng giá trị của bạn:

```json
{
    "token": "<TOKEN_CUA_BAN>",
    "channel": "123456789012345678",
    "daily": "YES",
    "log_level": "INFO",
    "auto_stop_seconds": 0,
    "cooldowns": { "hunt_seconds": 15, "battle_seconds": 15, "pray_curse_seconds": 300 },
    "command_prefix": "owo ",
    "use_short_commands": true,
    "boss": true,
    "boss_join_chance_percent": 80,
    "gems": { "enabled": "YES", "kinds": ["hunt", "empower", "lucky"], "tier_order": "highest", "special_enabled": false },
    "weapons": { "enabled": "NO" },
    "pray": { "enabled": "YES", "action": "pray" },
    "sleep": { "enabled": "YES", "active_seconds": [420, 1140], "break_seconds": [222, 999] },
    "chat_exp": { "enabled": "YES", "types": ["owo", "uwu", "quote"], "interval_seconds": [30, 90], "quote_source": "auto" },
    "webhook": { "url": "", "events": { "captcha": true, "lootbox": true, "crate": true, "boss": true, "rare_gem": true, "low_cowoncy": true, "error": true, "start_stop": true } },
    "sell": { "enable": "YES", "types": "all" },
    "cli": { "verbose": false, "color": true },
    "deep_sleep": { "enabled": false, "work_seconds": [3600, 10800], "sleep_seconds": [3000, 7200], "max_cycles": 0 },
    "dashboard": { "enabled": true, "port": 7270, "ip": "" },
    "log": { "max_files": 20 }
}
```

## 15. Đổi tên và bỏ key (p09)

Bản này đổi tên các key viết tắt (`gm`, `wm`, `sm`, `pm`, `em`) thành tên đầy đủ và gom theo nhóm. Bot tự chuyển key cũ sang key mới khi khởi động, nên `settings.json` cũ vẫn chạy được; key cũ được xử lý ở **mỗi** lần khởi động, không chỉ lần đầu.

| Key cũ (bản trước) | Key mới | Ghi chú |
|---|---|---|
| `gm` | `gems.enabled` | giá trị `"YES"` / `"NO"` giữ nguyên |
| `gm_kinds` | `gems.kinds` | |
| `gm_tier_order` | `gems.tier_order` | |
| `gm_special` | `gems.special_enabled` | key cũ là key phẳng, không phải `gm.special` |
| `wm` | `weapons.enabled` | |
| `wm_min_shards` | (bỏ) | p23: không còn là setting, giá crate cố định 40; key cũ nếu còn trong settings.json sẽ bị bỏ qua |
| `pm` | `pray.enabled` | |
| `sm` | `sleep.enabled` | |
| `sleep_active_seconds` | `sleep.active_seconds` | |
| `sleep_break_seconds` | `sleep.break_seconds` | |
| `em` (khối) | `chat_exp` (khối) | khối `em` bị xóa khi đã chuyển hết |
| `em.text` | `chat_exp.enabled` | |
| `em.types` | `chat_exp.types` | |
| `em.interval_seconds` | `chat_exp.interval_seconds` | |
| `em.quote_source` | `chat_exp.quote_source` | |
| `em.owo` | (bỏ) | code không đọc từ lâu; `owo` trơn đã nằm trong `chat_exp.types` |

**Key bị bỏ khỏi `settings.json`** vì đã thành hằng số trong code (giá trị giữ nguyên như mặc định cũ; mục 17 nói rõ):

- `min_gap_seconds`, `gap_jitter_seconds`, `typing_seconds`, `no_reply_wait_seconds`, `no_reply_limit`, `no_reply_auto_resume_minutes`: `core/transport.py`
- `low_cowoncy_pause_minutes`: `modules/hunt.py`
- `boss_response_seconds`: `modules/boss.py`
- `cash_interval_minutes`: `modules/cash.py`
- `client_build_number`: `core/client_profile.py` (`DEFAULT_BUILD_NUMBER`; bot vẫn ưu tiên số đã quét được trong `data/state.json`)
- `gm_inv_min_interval_seconds`, `gm_use_max_fails`, `gm_use_block_minutes`, `gm_box_check_minutes`, `gm_special_retry_minutes`, `gm_special_max_tries`, `gm_special_block_minutes`: `modules/gems.py`

**Key bị bỏ (p18)**: `stop` — giá trị `"22222"` có sẵn từ bản gốc, không có code nào đọc. Khi khởi động bot xóa key này khỏi `settings.json` (log `removed 1 unused key(s): stop`), giống `webhook.ping`.

> **p11:** `reply_timeout_seconds` không còn trong danh sách này: nó là key của `settings.json` trở lại (mặc định `10`, mục 1 và 17). Nếu key không có trong file, bot thêm lại với giá trị `10` khi khởi động (log: `added missing keys to settings.json: reply_timeout_seconds`).

**Bot làm gì khi khởi động:**

1. Với mỗi key cũ: nếu key mới chưa có thì chép giá trị sang key mới; key cũ luôn bị xóa. Nếu cả hai đều có, giá trị của key mới được giữ và key cũ bị xóa mà không chép.
2. Xóa `em.owo` và các key nội bộ ở trên. Nếu bạn từng chỉnh một trong các key nội bộ này khác mặc định thì giá trị đó không còn được dùng; dòng log bên dưới ghi lại giá trị cũ để bạn thấy.
3. Chỉ khi có thay đổi: ghi file, rồi in ở mức INFO: `sys config: migrated N keys (...)`, `sys config: removed N unused key(s): ...`, `sys config: removed N internal keys (now hardcoded): ...`. Không có gì để đổi thì không ghi file và không in dòng nào.

## 16. Tham số dòng lệnh

- `python main.py --max-runtime-seconds 1800` : tự dừng sau 1800 giây (thắng `auto_stop_seconds`). Bot ghi `autoStop: reached 1800 s, stopping`, dừng scheduler, sender và gateway rồi thoát với mã 0 trong vòng 10 giây (nếu chưa thoát được thì bị buộc thoát).
- `python main.py --worker` : dành cho ứng dụng desktop. Bot nhận lệnh `stop` / `resume` qua đầu vào chuẩn và tự dừng khi đầu vào đóng. Khi chạy tay, bạn không cần tham số này.

## 17. Bot chờ câu trả lời của OwO (cổng trả lời)

- Sau MỌI lệnh `owo ...` bot chờ câu trả lời của OwO dành cho tài khoản này (tin từ OwO, trong kênh spam, mới hơn tin của bạn, có tên bạn trong tiêu đề `**<emoji> | TÊN**`, hoặc nhắc tới bạn) rồi mới gửi lệnh kế tiếp. Câu trả lời của người khác không tính. Chat exp và các dòng `owo` / `uwu` trơn không chờ vì OwO không trả lời chúng.
- Lệnh không có trả lời trong `reply_timeout_seconds` giây (mặc định 10, mục 1): log `WARN send reply timeout (10s) for hunt (1/3)`. Số trong ngoặc là số lệnh liên tiếp không trả lời. Lệnh đó **không** được gửi lại; bot chờ 20–40 giây rồi mới gửi lệnh tiếp. (Trước p11 thời gian chờ là 12 giây cố định và log là `no reply to "owo hunt"`.)
- Sau khi hết thời gian chờ, bot đọc lịch sử kênh **một lần** (một yêu cầu HTTP) để bắt trường hợp gateway làm mất tin trả lời. Vì vậy tổng thời gian có thể lớn hơn `reply_timeout_seconds` đúng bằng thời gian của yêu cầu đó.
- Trả lời đến muộn của một lệnh đã hết giờ không bao giờ được dùng làm trả lời cho lệnh sau; log mức DEBUG `send late reply for hunt (already timed out)`. Bot nhận ra trả lời muộn nhờ tin trả lời có tham chiếu tới tin của bot. Tin trả lời muộn **không** có tham chiếu không bị loại: nếu nó đến sau khi lệnh kế tiếp đã gửi thì có thể bị nhận nhầm là trả lời của lệnh đó.
- Đủ 3 lệnh liên tiếp không trả lời (hết giờ) thì bot dừng gửi, báo lỗi và chờ bạn nhấn **Enter** trong console. Khi chạy lại bot không gửi ngay; các task khởi động lại lần lượt. Thời gian chờ 20–40 giây, số lệnh 3 và 0 phút tự chạy lại vẫn là hằng số trong `core/transport.py`; chỉ thời gian chờ trả lời là key.
- Hai câu của OwO không kèm tên ai: `Your inventory is empty` và thẻ yêu cầu chấp nhận luật. Bot chỉ coi là của mình khi câu đó đến trong 5 giây sau lệnh của bot (câu túi trống chỉ tính cho `owo inv`), và ưu tiên câu có tên bạn nếu có. Trong kênh nhiều người chơi vẫn có khả năng nhỏ nhận nhầm.
- OwO yêu cầu chấp nhận luật: bot dừng ngay và chờ bạn. Mở kênh trong Discord, đọc luật, tự nhấn `I accept the OwO Bot Rules` nếu đồng ý, rồi nhấn **Enter** trong console. Bot không bao giờ tự nhấn nút này.
- Chưa có đội battle: chỉ battle tạm nghỉ và thử lại sau 15 phút, hunt vẫn chạy. Tạo đội bằng `owo team add {animal}`; chạy lại bot thì battle được thử ngay.
- Dòng trạng thái 5 phút có `replies 118/120` (số trả lời khớp / số lệnh cần trả lời) và `cowoncy ?` (chỉ hiện số khi một câu trả lời của OwO cho biết số dư).
- File `data/quotes.txt`: mỗi dòng một câu ngắn dùng cho chat exp. Sửa tự do; thiếu file thì chat exp bị bỏ qua và có một cảnh báo.

## 18. Kênh DM với bot OwO (không còn là key trong `settings.json`)

- `owo_dm_channel` đã bỏ. Bot tự tìm kênh DM với bot OwO theo thứ tự: (1) `data/dm_channels.json`, mục của tài khoản này (đọc trước khi READY); (2) READY: giá trị từ READY luôn thắng và được ghi lại vào file. Khi chưa biết kênh DM, bot chỉ theo dõi kênh farm cho đến khi Discord gửi thông tin kênh.
- Log khi khởi động: `DM channel: <id> (cached)`, `DM channel: unknown (waiting for READY)`; khi READY đưa giá trị: `DM channel: <id> (READY)`.
- `data/dm_channels.json` có dạng `{"<ID tài khoản>": "<ID kênh DM>"}`; không cần sửa tay.

## 19. Chạy bằng `run.bat` và mã thoát

- Nên khởi động bằng `run.bat` (đặt trong thư mục dự án; truyền tham số được, ví dụ `run.bat --max-runtime-seconds 1800`). Nó chạy `python main.py` và xử lý mã thoát:

| Mã thoát | Ý nghĩa | `run.bat` làm gì |
|---|---|---|
| `0` | dừng bình thường (autoStop, `--max-runtime`, Ctrl+C); bot in khối tóm tắt phiên trước khi thoát | báo "Bot stopped normally", thoát |
| `2` | token không hợp lệ | báo lỗi, thoát |
| `3` | không tìm thấy kênh | báo lỗi, thoát |
| `4` | thiếu gói Python | báo lỗi, thoát |
| `6` | Stydis đang chạy ở cửa sổ khác | báo lỗi, thoát |
| khác (ví dụ `1`) | bot lỗi bất ngờ | chờ một phím rồi chạy lại |

- Mỗi lần `run.bat` chạy `python main.py` (kể cả chạy lại sau lỗi) là một lần chạy mới nên có file log mới (mục 12).
- Cảnh báo xác minh: phiên tạm dừng để bạn tự giải captcha. Khi OwO nhắn DM xác nhận bạn đã xác minh, bot tự chạy tiếp, các việc bắt đầu lại lần lượt. Stydis không tự giải captcha.
- **Stydis chỉ chạy một tài khoản.** Khi một bot đang chạy, bot thứ hai không khởi động (mã thoát 6), kể cả khi chạy từ một bản sao ở thư mục khác. Giới hạn này tính theo từng người dùng Windows. Preview không bị giới hạn này.

### Nơi lưu dữ liệu

- `settings.json`, `data/`, `logs/` và `config/` nằm trong thư mục dự án. Muốn để chỗ khác, đặt biến môi trường `STYDIS_DATA_DIR` thành thư mục bạn chọn. Đường dẫn tương đối trong `settings.json` (chứng chỉ LAN) được tính từ thư mục đó.
- File khóa `bot.lock` nằm trong `%LOCALAPPDATA%\UwU-Stydis` (Linux: `~/.local/share/UwU-Stydis`). Không cần xóa tay: khóa tự nhả khi bot dừng, kể cả khi bot bị tắt đột ngột.

## 20. Discum đã vá (`discum/`)

- Thư mục `discum/` là bản vá của discum 1.4.1 (các dấu `# PATCH p01` / `# PATCH p02`). Phiên bản hiển thị là `1.4.1-stydis` (banner, footer dashboard). Danh sách các bản vá là hằng số `STYDIS_PATCHES` trong `discum/__init__.py` (chỉ để tham khảo, không có code nào đọc lúc chạy).
- Không đổi tên thư mục `discum/`; mọi `import discum` vẫn như cũ.

## 21. Số dư cowoncy (p11)

Không có key mới trong `settings.json`. Bot giữ **một** số dư: `bot.cowoncy` trong `core/bot.py` (đẩy vào `web/bot_state.py` làm `cowoncy`). Dòng trạng thái 5 phút, dashboard và tóm tắt khi thoát đều đọc số đó.

- **Lần kiểm tra đầu tiên** (số dư lúc bắt đầu, `cowoncy_initial`): `owo cash` chạy sau lượt hunt đầu tiên (`modules/cash.py`, khoảng 20–40 giây sau READY). Log: `cash  cowoncy: 35,729,778`.
- **Giữa hai lần kiểm tra** (ước tính): mỗi lượt hunt có trả lời trừ 5 cowoncy (`HUNT_COST_COWONCY` trong `modules/hunt.py`); `owo daily` và `owo sell` cộng số tiền OwO báo trong câu trả lời. Chưa xác nhận: hunt có trừ 5 cowoncy khi đang có gem hay không (mẫu thật đã có chỉ là hunt không gem).
- **Mỗi lần `owo cash`** (mặc định 60 phút, `CASH_INTERVAL_MINUTES` trong `modules/cash.py`): số dư thật thay cho ước tính. Log: `cash  cowoncy: 35,729,503 (Δ -275 since start)`.
- **Δ (mức thay đổi)** = số dư hiện tại − số dư lúc bắt đầu. Dashboard: số lớn, dòng Δ (xanh khi tăng, đỏ khi giảm, xám khi bằng 0) và dòng `Started: …`. Trước lần kiểm tra đầu tiên dashboard hiện `—`, và `/api/status` trả `null` cho `cowoncy`, `cowoncy_initial`, `cowoncy_delta`.
- **Dưới 100**: log `WARN cash low cowoncy: 45`, một lần mỗi lần số dư xuống dưới 100. Dashboard hiện dòng `low cowoncy` (nhấp nháy) trong ô Issues. Ô Issues cũng hiện số lần hết thời gian chờ trả lời (timeout), các lần đó đã nằm trong số cảnh báo.
- **Kiểm tra thất bại** (không có trả lời, không đọc được): log `WARN cash failed to check balance`. Số dư không đổi; lần kiểm tra sau thử lại theo lịch.
- **Tóm tắt khi thoát** (lần chạy bình thường): `Cowoncy: 35,729,503 (Δ -275)`.
- **Chưa xác nhận**: câu trả lời của `owo cash` chỉ biết từ OwO-Dusk (`you currently have **__…`, đọc từ nội dung tin). Phần tìm trong embed là dự đoán, được đánh dấu `UNVERIFIED` trong `core/owo_parsers.py`. Cần một mẫu thật để kiểm tra.

## 22. Thông báo qua webhook Discord (p12)

Mọi sự kiện gửi qua **một** URL: `webhook.url`. Mỗi loại có công tắc riêng trong `webhook.events` (mặc định bật). `webhook.url` trống thì không gửi gì và không có lỗi.

- **Cách gửi** (`core/webhook.py`): `send_event(event, title, description, fields)` chỉ xếp tin vào hàng đợi rồi trả về ngay. Một luồng nền gửi POST, timeout 5 giây, không thử lại. Lỗi chỉ là dòng `WARN webhook failed: ...`; bot không dừng.
- **Giới hạn tần suất**: tối đa một tin mỗi 5 giây. Ba loại `captcha`, `error` và `start_stop` không bị bỏ vì giới hạn này (sai lệch có chủ ý so với yêu cầu gốc, để tin báo bot dừng không bị mất). `low_cowoncy` tối đa một tin mỗi 30 phút. Tin bị bỏ được ghi ở mức DEBUG (`webhook rate-limited, skipping <loại>`).
- **Bảo mật**: URL là bí mật. Nó được đăng ký trong `core/log.py` nên luôn bị che trong log và trên dashboard. Token không đi vào tin nhắn nào.
- **Màu**: dùng giá trị thập phân của bảng yêu cầu. Bảng đó có hai ô không khớp nhau: `boss` 5814783 là #58B9FF (bảng ghi #58A6FF), `rare_gem` 10092543 là #99FFFF (bảng ghi #9A00FF). Bot dùng giá trị thập phân; đổi trong `COLORS` ở `core/webhook.py` nếu muốn màu khác.
- **Thay đổi về captcha**: từ p12 tin captcha cũng đi tới `webhook.url`. Nếu `webhook.url` đã đặt thì tin captcha đi tới đó (trước đây là `captcha.webhook_url`, đang trống trong file của bạn). Muốn tắt riêng captcha: `webhook.events.captcha = false`.

| Sự kiện (`webhook.events.<tên>`) | Khi nào | Nơi gửi (file:dòng) |
|---|---|---|
| `captcha` | captcha được phát hiện / giải xong / thất bại (p05b; gửi đồng bộ, timeout 10 giây như trước) | `core/events.py:404` → `core/webhook.py:169` (`send_captcha_webhook`) |
| `lootbox` | mở một lootbox; mô tả là lời OwO nói sau "and finds" | `modules/gems.py:385` |
| `crate` | mở một crate hoặc boss crate | `modules/gems.py:385` |
| `boss` | đã tham gia guild boss. Kết quả thắng / thua không được đọc nên chỉ báo đã tham gia | `modules/boss.py:197` |
| `rare_gem` | gem đang hoạt động ở lượt hunt trước không còn ở lượt sau (đã hết). Nhận diện gem hiếm: TODO, cần mẫu thật | `modules/gems.py:155` |
| `low_cowoncy` | số dư dưới 1000, tối đa mỗi 30 phút | `core/bot.py:243` |
| `error` | đủ 5 dòng ERROR trong lần chạy; báo lại sau 10 phút không có lỗi | `core/log.py:213` → `core/webhook.py:356` (`on_error`) |
| `start_stop` | bot bắt đầu (sau READY, khi dashboard đã chạy) và dừng (AutoStop, Ctrl+C, lỗi, gateway) | `main.py` (`notify_start`, `notify_stop`) |

Ví dụ một tin (không có URL, không có token):

```json
{"embeds": [{"title": "🎁 Lootbox Opened", "description": "a gem!", "color": 16766720,
  "fields": [{"name": "Opened", "value": "lootbox", "inline": true}],
  "timestamp": "2026-11-14T05:00:00Z", "footer": {"text": "Stydis · discum 1.4.1-stydis"}}]}
```

Chưa hiển thị: độ hiếm và số cowoncy nhận được của hộp, vì lời OwO cho các phần đó chưa từng được đọc (UNVERIFIED).

## 23. Trang cài đặt trên dashboard (p13)

Mở dashboard (`http://127.0.0.1:7270` hoặc địa chỉ HTTPS đã cấu hình) rồi bấm **Cài đặt**, hoặc mở trực tiếp `/settings`. Trang hiện mọi key mà dashboard được phép sửa, nhóm theo mục. Mỗi key có tên tiếng Việt, mô tả và ô nhập đúng kiểu (công tắc, số, chữ, thanh trượt hoặc nút chọn). Đánh dấu **Hiện tên kỹ thuật trong settings.json** ở cuối trang để xem tên key.

- **Lưu**: trang không tự lưu. Sửa xong bấm **Lưu lại**. Ô nào sai (ngoài khoảng, sai kiểu) được báo ngay dưới ô đó và không có gì được ghi.
- **Khôi phục mặc định**: nút **Về mặc định** của mục điền sẵn giá trị mặc định. Bấm **Lưu lại** thì mới áp dụng.
- **Hiệu ứng chuyển động** (nhóm **Giao diện**): chọn **Tự động**, **Đầy đủ** hoặc **Nhẹ**. Lựa chọn này chỉ lưu trong trình duyệt đang dùng, không ghi vào `settings.json` và có hiệu lực ngay.
- **Ghi file**: mỗi lần lưu, bot ghi `settings.json` (thụt lề 4, giữ nguyên chữ có dấu), rồi nạp lại cấu hình. Từ p19 không còn file sao lưu `.bakN`. Mỗi key đổi có một dòng log `sys config changed via dashboard: <key> = <giá trị>`.
- **API**: `GET /api/settings` trả danh sách mục, mỗi key kèm kiểu, mặc định, mô tả, giá trị hiện tại. `POST /api/settings` nhận một đối tượng `{"key": giá trị, ...}`. POST có kiểm tra: một giá trị sai thì không ghi gì và trả 400 với danh sách lỗi.

**Áp dụng ngay hay sau khi khởi động lại** (dòng "Có hiệu lực sau khi khởi động lại" trên trang):

| Mục | Key | Khi lưu |
|---|---|---|
| General | `command_prefix`, `reply_timeout_seconds`, `log_level` | ngay (bot nhận qua listener: prefix, thời gian chờ trả lời, mức log) |
| General | `use_short_commands`, `daily` | ngay (đọc lại mỗi lần dùng) |
| Sleep | `sleep.enabled`, `sleep.active_seconds`, `sleep.break_seconds` | ngay (lịch ngủ tính lại; khoảng mới dùng từ cửa sổ kế tiếp) |
| Sell | `sell.enable`, `sell.types` | ngay (đọc lại mỗi lần dùng) |
| Pray / Curse | `pray.enabled`, `pray.action` | ngay (đọc mỗi lần dùng) |
| Cooldowns | `cooldowns.hunt_seconds`, `cooldowns.battle_seconds`, `cooldowns.pray_curse_seconds` | sau khi khởi động lại |
| Webhook | `webhook.events.*` (8 công tắc) | ngay (đọc lại mỗi lần gửi) |
| General | `auto_stop_seconds` | sau khi khởi động lại |
| Deep Sleep, Gems, Weapons, Chat Experience, Boss | mọi key | sau khi khởi động lại (bot đọc các giá trị này một lần khi khởi động) |
| Dashboard, Log, CLI | mọi key | sau khi khởi động lại |

**Không sửa được từ dashboard**, chỉ trong `settings.json`: `token`, `channel`, mọi key `captcha.*`, `webhook.url` (cùng `webhook.link`), `dashboard.password` (p17, mục 12). Đó là bí mật hoặc id quan trọng: POST các key này bị từ chối với 400 và không ghi gì. `GET /api/settings` không bao giờ trả chúng.

**Bảo mật.** Mặc định dashboard lắng nghe trên `127.0.0.1`. Chế độ LAN yêu cầu HTTPS và đăng nhập.

**Danh sách đầy đủ** (`CONFIG_SCHEMA` trong `data/config.py`): General (6), Sleep (3), Deep Sleep (4), Gems (4), Weapons (2), Pray (1), Sell (2), Chat Experience (4), Boss (2), Dashboard (3), Log (1), CLI (2), Webhook (8). Giới hạn số và danh sách chọn nằm trong cùng schema; trang và API dùng chung một bộ kiểm tra.

## 24. Ứng dụng Windows (`app.py`)

Cửa sổ riêng để dùng Stydis mà không cần trình duyệt hay sửa `settings.json`. Cần Windows và Microsoft Edge WebView2 (Windows 11 có sẵn).

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements-app.txt
```

```powershell
.\.venv\Scripts\python.exe app.py
```

- **Chạy**: nút **Chạy** / **Dừng**, số liệu và nhật ký. Đóng cửa sổ thì bot cũng dừng. Bot lỗi thì lý do hiện ngay dưới nút.
- **Tài khoản**: nhập, đổi hoặc xóa token và ID kênh khi bot đang dừng. Chỉ có một tài khoản. **Kiểm tra token** hỏi Discord xem token còn dùng được không.
- **Cài đặt**: các mục như ở mục 23, trừ Dashboard và CLI. Khi bot đang dừng, thay đổi được ghi vào `settings.json` cho lần chạy sau.
- **Captcha**: bot tạm dừng, cửa sổ hiện lên trước kèm âm thanh, biểu tượng trên thanh tác vụ nhấp nháy tới khi bạn mở cửa sổ. Bấm **Mở trang xác minh**, tự giải captcha trong trình duyệt. Bot chạy tiếp khi OwO xác nhận, hoặc khi bạn bấm **Tôi đã giải xong**.
- **Token được mã hóa** bằng DPAPI của Windows và lưu trong `settings.json` dưới dạng `"dpapi:..."`. Chỉ người dùng Windows đã lưu mới đọc được, nên chép tệp sang máy khác thì phải nhập lại token. Token viết tay dạng thường vẫn dùng được với `main.py`, và được mã hóa khi bạn mở ứng dụng. Chương trình khác chạy bằng chính người dùng Windows đó vẫn có thể giải mã.
- **Dữ liệu**: cùng chỗ với `main.py` (mục 19), thêm `data/app.json` (đã đọc lưu ý lần đầu) và `webview/` (bộ nhớ của cửa sổ, ví dụ màu nền đã chọn).
- Ứng dụng không mở dashboard ở cổng 7270, trừ khi bạn bật LAN trong `settings.json`. Trang Tài khoản không bao giờ có trên dashboard.

## 25. Đóng gói thành `Stydis.exe`

Cần Windows, Python 3.13 và mã nguồn. Người dùng bản đóng gói thì không cần Python.

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements-build.txt
```

```powershell
.\.venv\Scripts\python.exe pack/build.py
```

- **Kết quả** nằm trong `dist/`: thư mục `Stydis` (mở `Stydis.exe`), và tệp `.zip` của thư mục đó kèm mã SHA-256. Phải giữ nguyên cả thư mục, `Stydis.exe` không chạy một mình được.
- **Tài khoản và cài đặt** của bản đóng gói nằm trong `%LOCALAPPDATA%\UwU-Stydis`. Thay thư mục chương trình bằng bản mới thì chúng vẫn còn. Bản chạy từ mã nguồn dùng thư mục dự án, nên hai bản không dùng chung tài khoản đã lưu.
- **Mã nguồn**: gói có `LICENSE.txt` (GPLv3), giấy phép của các thành phần, và đường dẫn tới đúng commit đã đóng gói. Vì vậy script chỉ chạy khi mọi thay đổi đã được commit và đẩy lên GitHub. Bản phát hành cho người khác phải được đóng gói từ nhánh `main`. Dùng `--test` để đóng gói thử cho riêng bạn.
- Script tự dừng nếu gói thiếu module của Stydis, hoặc có `settings.json`, tên người dùng Windows hay đường dẫn thư mục cá nhân của người đóng gói.
- `Stydis.exe` chưa có chữ ký số nên Windows có thể hiện cảnh báo **Windows protected your PC** ở lần mở đầu tiên.
- `Stydis.exe.config` cần cho bản tải từ Internet: thiếu tệp này, Windows chặn thư viện của cửa sổ.

---

**Các thông số nội bộ (timing, retry, block) đã được cố định trong code và không cần chỉnh trong settings nữa.** Giá trị và nơi đặt xem mục 15 (danh sách key đã bỏ) và chú thích đầu mỗi file module.
