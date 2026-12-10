# Beanie Bot: Kế hoạch dài hạn (audit, sửa lỗi, MinIO, agent, Docker)

> Tài liệu ngữ cảnh + kế hoạch làm từ từ. Ngày lập: 2026-12-06. Trạng thái: **chưa sửa code production**, mới có audit và test tái hiện lỗi.
> Độ tin cậy: mục đánh dấu **[test]** đã xác nhận bằng test chạy thật; **[đọc]** là scout đọc code, chưa chạy; **[đoán]** là suy đoán cần kiểm.

## 1. Bối cảnh dự án

- Bot Discord Python (discord.py 2.x): xếp hạng thời gian voice, sinh nhật, điều khiển Minecraft (Azure VM + SSH + RCON), AI chat (OpenAI SDK trỏ OpenRouter, model mặc định `deepseek/deepseek-v4-flash`), economy (coin, shop, event), agent tools, theo dõi channel.
- Entry: `main.py`. `load_features()` (main.py:150) nạp cog theo thứ tự `voice_track` → `economy` → `ai_chat` (phụ thuộc hai cái trước) → `birthday` → `minecraft` → `channel_track` → `admin`. Mỗi feature là Cog + `async setup(bot)`.
- `core/`: `config.py` (BotConfig, đọc env), `storage.py` (SQLiteStorage, aiosqlite chạy thread nền, `_call` chặn bằng `future.result()`), `guild_config.py`, `permissions.py`, `rate_limiter.py`, `validation.py`.
- `features/`: `voice_track.py` (lớn nhất), `economy.py`, `ai_chat.py`, `agent.py`, `birthday.py`, `minecraft.py`, `channel_track.py`, `admin.py`.
- Lưu trữ: chỉ SQLite (`data/beanie.sqlite3`). Còn ghi file: `beanie.log`, `data/sfx/custom_<uid>.mp3|ogg` (SFX user), `data/sfx/tts_*.mp3` (tạm), `last_request_channel.txt` (1 channel id). `patch_notes.json` chỉ đọc. JSON/TXT legacy trong `data/guilds/` không còn code nào đọc.
- Test: `.venv\Scripts\python.exe -m pytest tests/` (Windows; system python không có pytest). `pytest.ini`: `asyncio_mode=auto`. Mock: `tests/conftest.py` (`MockStorage`).
- README, docs/DATABASE.md, docs/ARCHITECTURE.md còn nói về migration JSON và Gemini: **đã cũ**, tin code hơn tài liệu.

## 2. Bối cảnh triển khai (quan trọng)

- VM cũ đã hết hạn, **dữ liệu cũ mất**. CI/CD hiện tại (`.github/workflows/deploy.yml`, systemd qua SSH) không dùng được và cũng không cập nhật GitHub được.
- Việc sửa lỗi + cải tiến chỉ để triển khai trên **một máy Linux mới** (đang đặt hàng). **DB bắt đầu mới** → không cần migrate JSON/DB cũ.
- Server Minecraft cũ đã bị xoá. Sau này sẽ có server + IP mới → phần Minecraft chỉ cần **chuẩn bị sẵn** (cấu hình qua env, thiếu cấu hình thì tính năng tắt gọn, không crash).
- Hướng triển khai đã chọn: **Docker** (docker-compose: bot + MinIO + volume). CI/CD viết lại sau khi có phần cứng.

## 3. Quyết định đã chốt

| # | Quyết định |
|---|---|
| 1 | Lệnh Minecraft (`/mc`, `/start`, `/stop`, `/restart_mc`, tool AI `execute_mc_command`) **mọi user, mọi guild đều dùng được**. Mặc định chặn danh sách nhỏ lệnh RCON phá hoại (`op`, `deop`, `ban`, `stop`...), cấu hình được; thêm cooldown + rate limit cho AI và lệnh MC |
| 2 | Object storage S3-compatible: **Garage** (`dxflrs/garage:v1.0.1`, 32 MB, đã chạy thử được trên CPU Core 2 Duo của server) thay MinIO (image chính thức `minio/minio` và `quay.io/minio/minio` không còn tải được, kiểm tra 2026-12-10). Client: SDK `minio` hoặc `boto3` qua `asyncio.to_thread` (cùng giao thức S3). Ưu tiên tiết kiệm tài nguyên |
| 3 | File audio **theo guild** (`sfx/<guild_id>/custom_<uid>.ext`) |
| 4 | Sinh nhật 29/02: năm không nhuận thì **không chúc** |
| 5 | Tháng bị lỡ (bot tắt nhiều tháng): dữ liệu **ghim vào tháng có dữ liệu gần nhất**. Archive tháng không bao giờ bị xoá/ghi đè mất dữ liệu |
| 6 | Mọi múi giờ theo **giờ VN (GMT+7)**, kể cả economy events |
| 7 | Bot **không được** làm competitor. Trừ AFK channel (không tính), mọi trường hợp khác luôn tính thời gian (kể cả mute/deafen/stream) |
| 8 | Giảm giá shop áp dụng **theo item key**; event tuỳ chỉnh (`/event create`) phải tác động coin và giảm giá như đã hứa |
| 9 | `buy_item` / `gift_coins`: **khớp tên chính xác** (không phân biệt hoa thường, không khớp chuỗi con). Nhập nhằng → agent hỏi lại và chốt bằng **nút bấm**; có nút **xác nhận** trước khi trừ tiền |
| 10 | Người dùng xem được **lifetime** (tổng mọi tháng) và **theo tháng**. Lifetime = tổng các archive tháng + tháng hiện tại (không thêm bảng cộng dồn riêng) |
| 11 | Triển khai bằng **Docker**; máy mới là Linux |
| 13 | Server: `bean-server` (192.168.1.240, Tailscale 100.109.221.32), user `claude` (nhóm `docker`), Ubuntu 24.04, 2 CPU Core 2 Duo E7500 (chỉ SSE4.1), 4,77 GiB RAM, múi giờ VN. CI/CD: GitHub Actions, repo `DinhIchMinhHoang/Beanie-bot` (**public**): build + test trên runner GitHub, image lên GHCR, job deploy join Tailscale (node ephemeral, ACL `tag:ci` chỉ vào server cổng 22) rồi SSH chạy script deploy; **chỉ chạy khi push vào `main`**. Secrets lộ trong lịch sử git (commit `dd56b21`) đã được chủ repo thay hết (xác nhận 2026-12-10) |
| 12 | Mặc định chưa được xác nhận (chỉnh nếu muốn): Garage chạy cùng máy trong compose; test probe chuyển sang test thường theo từng nhóm khi sửa xong (không xfail, không sửa assertion); giả định privileged intents `members` + `message_content` đã bật |

## 4. Kết quả audit

### 4.1 Bug đã xác nhận bằng test (45 test fail, có chủ đích)

File test: `tests/test_audit_probe.py` (21 fail / 16 pass) và `tests/test_audit_time_audio.py` (24 fail / 6 pass). Suite cũ: 74 pass. **Đừng đưa hai file này vào CI cho tới khi sửa xong** (CI sẽ đỏ).

Chạy: `.venv\Scripts\python.exe -m pytest tests/test_audit_probe.py tests/test_audit_time_audio.py -q --tb=short -p no:cacheprovider`

**Database / toàn vẹn**
- A1 double-spend, số dư âm (30/30 vòng thử, về -100). Nguồn: `core/storage.py:695-704` `_spend_coins`, UPDATE không có `AND coins >= ?`.
- A3 trừ coin xong `add_purchase` lỗi thì mất coin. `features/economy.py:212-216`.
- A4 `_save_*` DELETE rồi `executemany` lỗi thì bảng trống, commit của thao tác khác chốt luôn. `core/storage.py:340-535`. Nặng nhất.
- A5 lost update ở channel stats. `storage.py:616-618`.
- A6 voice total dạng chuỗi `"3600"` bị đổi thành 0.0. `storage.py:837-842`.
- A7 JSON hỏng trong cột thì `load_guild_config` raise `JSONDecodeError`.
- A8 key `str`/`int` lệch: ghi `str` đọc `int` miss ở voice_stats, birthdays, competitors, entry_settings (có thể là quy ước, rủi ro chứ chưa chắc là bug).
- A9 `_save_guild_config` lỗi chỉ log, RAM lệch DB. `core/guild_config.py:96-99`.

**Quyền / agent**
- B1, B2 `/mc`, `/start`, `/stop`, `/restart_mc` không có check quyền (đã quyết định giữ mở, xem mục 3.1).
- B3 `execute_mc_command` luôn `NameError` (`features/agent.py:738`, `kwargs` không tồn tại, phải là `tool_args`).
- B9b `guild_admin_or_self` bị `AttributeError` (`core/permissions.py:50`).
- C1 `gift_coins` amount `"100"` thì `TypeError`, `nan` thì `ValueError` (`agent.py:409, :420`).
- C14 `next_birthday` hỏng với mọi input (`agent.py:573`: `diff` nằm sau `continue`; `:579` dùng `int()` trên chuỗi ngày thay vì user id).

**Reset tháng / restart / sinh nhật**
- T2 crash giữa lúc zero stats (`voice_track.py:607`) và lưu marker (`:618`): archive tháng trước bị ghi đè bằng toàn số 0.
- T4 marker chỉ là số tháng: tắt đúng 12 tháng thì bỏ qua reset. T5 tắt 2 tháng: dữ liệu tháng 1 vào archive tháng 2.
- T7 `clear_purchases` không được thử lại sau khi marker đã lưu.
- T8b force reset giữa tháng ghi stats dở dang thành archive tháng trước (lệnh nằm ở `voice_track.py:898-1041`, không phải `admin.py`).
- T9 `channel_track.py:233`: occupancy trước nửa đêm bị tính sang tháng mới.
- T10/T11 restart: `channel_occupancy` và `voice_join_times` chỉ ở RAM, không resync `on_ready` → mất thời gian.
- T12a chúc sinh nhật 2 lần nếu restart trong 00:xx (marker RAM). T12b bot lên lại lúc 01:05 thì không bù. T12c 29/02 không bao giờ khớp ở năm không nhuận.
- T13 economy events dùng ngày UTC thay vì VN (Giáng sinh sai 7 giờ). T14 `event_notifier` `if not current_ids: continue` (economy.py:695) không gửi thông báo kết thúc và năm sau không thông báo bắt đầu. T15 event dài hạn kết thúc 06:59 VN thay vì 23:59.

**Audio**
- U1/U2 xoá file cũ trước khi ghi file mới (upload, TTS modal). U3 tham chiếu treo không bao giờ dọn. U4 file giả (`MZ` header đặt tên `.mp3`) được nhận. U5a file 0 byte đưa thẳng cho ffmpeg. U6 gTTS lỗi trong `/say` để lại `tts_*.mp3` dở.
- U7 đường dẫn `data/sfx/...` hard-code theo cwd, bỏ qua `BEANIE_BASE_DIR` → đổi thư mục chạy là "mất file". Helper `GuildConfig.get_user_sfx_path` là code chết.
- U8 `custom_{uid}` toàn cục, upload ở guild B ghi đè guild A (đã quyết định: theo guild).
- Đã loại trừ: cleanup `on_ready` chỉ xoá `tts_*`, giữ `custom_*` (E1, U9 pass). Không có SQL injection (mọi query dùng `?`).

### 4.2 Bug bổ sung từ lượt săn cuối (**[đọc]**, chưa có test)

**Kinh tế / tiền**
- Giảm giá shop không bao giờ được tính khi thanh toán: `compute_item_discounts` khoá theo item key (`hours_1`) nhưng `process_purchase` và `ShopView._sale_price` tra theo category (`hours`). `economy.py:134-145, 206-208, 247-251, 517`.
- `/event create` vô tác dụng: `get_active_custom_events` chỉ select `id, guild_id, event_type, scope, value, starts_at, ends_at, reason`, code đọc `mult/discount/label`. `storage.py:786-792` vs `economy.py:131, 138, 490, 567`.
- `/eco` cộng giờ đã mua hai lần (`economy.py:222` ghi vào voice_stats, `:548` cộng lại). Tổng giờ và hệ số rank bị thổi phồng.
- `economy.py:212-226`: add_purchase không có try; exception ở `:224` bị nuốt nên giờ không được cộng mà vẫn tính là đã mua.
- Multiplier nhân chồng không giới hạn (`economy.py:766-769`, `:131`) có thể ra inf.
- Event `duration_hours>=24` bị cắt về 23:59 trong ngày (`economy.py:783-784`); `starts_at/ends_at` so sánh chuỗi với offset lẫn lộn (+07:00 vs +00:00) (`storage.py:789, 821`).
- Tiền lưu REAL (float), hiển thị số lẻ dài; `ShopView.on_timeout` để nút chết.
- Agent `buy_item` khớp chuỗi con: "50" mua nhầm "50 Hours" (2400 coin) thay vì "+50 Chars" (200). `agent.py:369-381`.
- Agent hiển thị giờ channel sai 3600 lần (giây in như giờ). `agent.py:658, 693-694`.
- Agent `gift_coins` khớp tên đầu tiên (trùng tên tặng nhầm), không loại bot; spend rồi add không rollback. `agent.py:277-279, 419-427`. Mua cùng item hai lần cộng dồn thành 2.0 và nhãn hiển thị sai (`agent.py:392-402`).

**Voice / rank**
- Competitor bị gỡ khi đang ở voice vẫn cộng giờ và coin mãi: leave handler return sớm (`voice_track.py:648`) trước khi pop `voice_join_times` (`:683`), checkpoint `:251-266` không kiểm tra hiện diện.
- Không loại AFK channel. Bot có thể làm competitor (`voice_track.py:1049-1098`).
- `add_roles` lỗi (hierarchy/Forbidden) nhưng vẫn gỡ role cũ → user mất hết role rank (`voice_track.py:327-339`).
- `rank_role_ids` là `None` → `TypeError` dừng role sync cả guild (`:282, :287`).
- `/rank list` có `NameError` (`guild` chưa định nghĩa, `:1159-1161`) bị `except` che; vượt 2000 ký tự khi ~40 competitor (`:1154-1167`).
- `validate_and_clean` hằng giờ xoá giờ tháng hiện tại của người bị gỡ khỏi competition (`:129-130`, `:391-397`) **[đoán ý định]**.
- Lock cập nhật leaderboard bị `continue` trong `try` làm mất lock (`:366-375`); entrance/TTS không disconnect khi lỗi phát; `say_cooldowns` theo user toàn cục và không bao giờ dọn.
- `channel_track.py`: timer chỉ khởi động khi occupancy==1 (`:87-96`); không cap 25 field trong `/channel list` (`:358-370`); có thể track channel của guild khác (`:281-283`); hourly checkpoint có code ngoài `try` nên một exception làm loop chết **[đoán]**; gỡ channel làm mất occupancy dở.

**AI chat / agent**
- `ai_chat.py:136-231`: gửi tin ngoài `try` (Forbidden) → `ai_processing[guild]=True` vĩnh viễn, AI chết đến khi restart. **Nghiêm trọng.**
- Tool loop chỉ 1 vòng; lần gọi LLM thứ hai không truyền `tools` (`ai_chat.py:208`); `finish_reason != "tool_calls"` thì bỏ qua tool_calls (`:170`); `json.loads` lỗi thành `{}` (`:176`).
- Memory giữ `tool`/`assistant tool_calls`; lát `memory[-60:]` có thể bắt đầu bằng `tool` mồ côi → API 400 **[đoán phản hồi API]**; một lượt tool tốn 3 slot nên lockdown sớm; lỗi giữa lượt để lại tin dở.
- `/wipe` giữ tham chiếu list cũ nên vẫn gửi ngữ cảnh đã xoá; `on_ready` có thể đăng ký lại lệnh wipe; `startswith("/beanie")` khớp "/beaniefoo".
- Chat memory chỉ ở RAM (SQLite có ghi nhưng không đọc lại). Không có timeout cho OpenAI client. Prompt injection qua tên channel/user đưa vào output tool không lọc.
- Code chết: `process_ai_queues`, `on_cooldown_tick`, `GlobalRateLimiter`, `cleanup_old_users`, `has_role`.
- `core/validation.py:30-38` chặn câu bình thường ("please update me", "delete this") là injection.

**Minecraft**
- **Critical:** `wait_for_mc_shutdown` trả True khi `ssh_command` lỗi hoặc output khác "active" (cả "deactivating"), mcstatus exception coi là đã dừng → `azure_stop_vm` deallocate khi server còn đang lưu world, nguy cơ hỏng world. `minecraft.py:171-185, 395, 581`.
- SDK Azure/mcstatus đồng bộ chạy trên event loop, Azure không timeout (~12 chỗ: `:308, 334, 416, 429, 443, 494, 508, 521, 554, 594, 632`) → bot đứng hình.
- SSH: `AutoAddPolicy` nhận mọi host key (`:141`); client không đóng khi exception (`:140-158`); đọc stdout không timeout (`:137-158`).
- RCON: `__aenter__` lỗi thì leak writer; không kiểm tra auth khi sai mật khẩu (`:29-48`). `vm_is_running` trả False khi bất kỳ lỗi Azure (`:134-135`) nên `/stop` báo sai. Nhận nguyên chuỗi exception đăng lên Discord (`:472, 487, 584`). `empty_check_count` mất khi restart.

**Hệ thống / khởi động**
- `storage.py:55-57` `_call` chặn event loop bằng `future.result()` không timeout, và các wrapper sync được gọi trên mọi tin nhắn AI (`ai_chat.py:79`), `agent.py:338, 457, 546, 560`, `main.py:490, 505`.
- `on_ready` chạy lại khi re-identify: nạp lại cog, đăng lại startup message ở mọi guild, tree.sync N+1 lần (`main.py:384-446`). `load_features` nuốt mọi lỗi (`:419-420`). Không có handler tắt gọn: không flush voice, `storage` không có `close()`.
- Lệnh admin trong DM → `AttributeError` (`permissions.py:23`, `birthday.py:123`, `/wipe`).
- `/help` mất trang MONTHLY RESET (`main.py:369` ghi đè `embeds[4]`); mojibake ở `main.py:249`.
- `MemoryLimitFileHandler` đọc và ghi lại toàn file log mỗi dòng, không lock (`main.py:89-100`). `apt-get` chạy lúc import (`main.py:43-71`).
- Migration nuốt mọi Exception (`storage.py:759-764`); `limit<=0` xoá luôn dòng mới (`:467-488`); `synchronous=NORMAL` có thể mất commit cuối; không có `close()`; `economy_events` và `chat_history` không dọn.
- Rate limit chỉ có ở ai_chat; `RateLimiter` dict không dọn; `utcnow()` deprecated.
- Triển khai: không có `.dockerignore` (COPY . kéo cả `.env`, `.git`, `data/` vào image); Dockerfile không có ffmpeg, chạy root; dependencies không pin; deploy `git reset --hard` + restart không backup DB; `|| true` che lỗi.
- `[đoán]` Privileged intents (`members`, `message_content`) có thể chưa bật trong developer portal.

### 4.3 Chưa kiểm tra
Dữ liệu thật trên VM cũ (đã mất), `core/config.py` có log secrets không, `Dockerfile`/compose thực tế trên máy mới, múi giờ host, hành vi thật của `Loop.start()` re-call và `tree.add_command` trùng, API phản hồi với `tool` mồ côi.

## 5. Kế hoạch thực hiện (làm từ từ, theo thứ tự)

**Nguyên tắc:** mỗi nhóm = một gói; gate sau mỗi gói là `pytest` xanh (chạy bằng `.venv\Scripts\python.exe -m pytest tests/`). Nhóm sửa xong thì chuyển các test probe liên quan thành test thường (không xfail, không sửa assertion để qua). Nhóm đụng tiền/quyền/MC/agent đi qua reviewer-deep. Tối đa 2 lần thử mỗi tầng model; hành vi sai thì debugger tầng trên chẩn đoán trước khi sửa lại.

### Nhóm 1: Toàn vẹn dữ liệu và marker reset
- Transaction + rollback cho mọi `_save_*`; lỗi parse không được làm DELETE vĩnh viễn (A4).
- `_spend_coins` nguyên tử: `UPDATE ... SET coins=coins-? WHERE coins>=?` + kiểm tra `rowcount` (A1, A2).
- Spend + add_purchase cùng một transaction; spend + add (gift) cùng một transaction (A3).
- UPSERT / transaction cho `add_to_channel_stats` (A5); tiền cân nhắc lưu số nguyên (đơn vị nhỏ nhất) thay vì REAL.
- Marker reset có **năm + tháng**, lưu **cùng transaction** với archive+zero; archive không ghi đè nếu stats rỗng; tháng bị lỡ ghim vào tháng có dữ liệu gần nhất (T2, T4, T5, T7, T8, T9). Force reset không xoá nhầm người và không ghi đè archive thật.
- `json.loads` an toàn (fallback mặc định + log) (A7); `_normalize_voice_total` parse chuỗi số hợp lệ và log khi bỏ (A6); chuẩn hoá key `str` ở biên storage (A8); `guild_config` setter lan lỗi lưu (A9).
- Thêm PRAGMA (WAL, busy_timeout), `close()`, migration không nuốt lỗi thật.
- Lifetime: `/rank` và agent hiển thị lifetime (tổng archive + tháng hiện tại) và theo tháng.
- Gate: test A1, A3-A9, T2, T4, T5, T7-T9 xanh.

### Nhóm 2: Kinh tế đúng tiền
- Giảm giá theo item key khi thanh toán và hiển thị; `/event create` có cột `mult/discount/label` và tác động coin + giảm giá; chặn cận trên multiplier; sửa event dài hạn (>=24h) và so sánh thời gian bằng datetime có tz (UTC hoặc +07:00 thống nhất).
- Sửa `/eco` cộng giờ đôi; xử lý lỗi `add_purchase`; làm tròn hiển thị coin; `ShopView.on_timeout` chỉnh sửa tin nhắn.
- Nút xác nhận mua hàng; chống bấm đôi (khoá theo user).
- Gate: test economy mới + A1-A3.

### Nhóm 3: Thời gian giờ VN và vòng đời restart
- Mọi `datetime.now()` có `VIETNAM_TZ`; economy events theo ngày VN (T13, T15); sửa `event_notifier` (T14); bảng Tết âm lịch mở rộng quá 2040.
- Sinh nhật: marker lưu DB, bù khi bot lên muộn, 29/02 chỉ chúc năm nhuận (T12a-c).
- Voice/channel: resync người đang ở voice và phòng đang có người khi `on_ready` (T10, T11); checkpoint theo tháng đúng (T9); loại AFK channel, bot không làm competitor, sửa phantom hours khi gỡ competitor, sửa `add_roles` lỗi, `rank_role_ids=None`, `/rank list` (xem 4.2).
- Gate: T1-T15, test voice/channel mới.

### Nhóm 4: Audio an toàn và theo guild
- Đường dẫn qua một helper dùng `resolve_base_dir()`: `sfx/<guild_id>/custom_<uid>.ext` (U7, U8); xoá code chết `get_user_sfx_path` hoặc dùng chính nó.
- Ghi file tạm rồi đổi tên nguyên tử, chỉ xoá file cũ sau khi ghi thành công (U1, U2); kiểm tra magic bytes + kích thước thực + thời lượng (U4, U5a); dọn tham chiếu treo và báo user (U3); `finally` xoá `tts_*` (U6); cho phép disconnect khi lỗi phát.
- Gate: U1-U9.

### Nhóm 5: Quyền, Minecraft và rate limit
- Giữ mở cho mọi user (quyết định 3.1); thêm allowlist/denylist lệnh RCON cấu hình qua env; cooldown + khoá chống đồng thời cho `/start`, `/stop`, `/restart_mc`; rate limit cho `/mc`.
- Sửa `wait_for_mc_shutdown` (chỉ True khi mc thật sự dừng, timeout rõ ràng); đóng SSH client bằng `finally`; xác thực host key qua cấu hình (fingerprint env, không `AutoAddPolicy`); timeout SSH/RCON/Azure; chạy SDK sync trong `asyncio.to_thread`; kiểm tra auth RCON; không đăng exception thô lên Discord.
- Cấu hình thiếu (chưa có IP/VM) → tính năng MC tắt gọn, lệnh trả thông báo "chưa cấu hình".
- Gate: test mock Azure/SSH/RCON mới; B1-B3 cập nhật theo chính sách mới (mở cho mọi người nhưng chặn lệnh nguy hiểm).

### Nhóm 6: Agent và AI chat
- Sửa `NameError` `execute_mc_command`; validate/ép kiểu tham số mọi tool (C1, C2); `next_birthday` viết lại (C14); sửa giờ channel; tool loop nhiều vòng có giới hạn (3 đến 5), truyền `tools` mọi vòng, xử lý `finish_reason`, timeout cho client, rate limit theo user và tổng.
- `buy_item` / `gift_coins`: khớp tên chính xác, nhập nhằng thì hỏi lại bằng nút, có nút xác nhận trước khi trừ tiền, loại bot khỏi gift, rollback an toàn (dùng transaction nhóm 1).
- `process_guild_queue` bọc `try/finally` để luôn reset `ai_processing`; dọn lịch sử dở khi lỗi; cắt memory theo cặp tool_call/tool; đọc lại memory từ SQLite; `/wipe` đúng ngữ cảnh; lọc output tool chống prompt injection; sửa `validation.py` bớt báo oan.
- Gate: test dispatch_tool, tool loop, queue (mock OpenAI).

### Nhóm 7: Không chặn event loop, khởi động và tắt gọn
- Storage async thật (hoặc `asyncio.to_thread` quanh wrapper sync); bỏ `future.result()` trên loop thread.
- `on_ready` chỉ khởi tạo một lần (cờ); không gửi lại startup message, không sync lặp; handler SIGTERM tắt gọn (flush voice, đóng DB, huỷ task); lệnh dùng trong DM trả thông báo thay vì lỗi; `/help` đủ trang; logging nhẹ (RotatingFileHandler); bỏ `apt-get` lúc import; `load_features` lỗi thì dừng rõ ràng.
- Intents: báo lỗi rõ khi thiếu privileged intents.
- **Log để truy vết sự cố (yêu cầu 2026-12-10):** thay `MemoryLimitFileHandler` (đọc và ghi lại cả file mỗi dòng, chỉ giữ 300 dòng) bằng: `QueueHandler` + `QueueListener` (ghi file không chặn event loop) → `TimedRotatingFileHandler` xoay file theo ngày (giờ VN) vào `data/logs/` (nằm trong volume nên không mất khi tạo lại container). Retention kiểu hàng đợi FIFO: file cũ nhất bị xoá khi quá hạn (`LOG_RETENTION_DAYS`, mặc định 14) hoặc khi tổng dung lượng vượt `LOG_MAX_MB` (mặc định 200). Ba luồng: `beanie.log` (mọi thứ, INFO+), `errors.log` (WARNING+ kèm traceback, giữ lâu hơn), `audit.log` (JSON-lines cho hành động nhạy cảm: mua hàng, tặng coin, rollover tháng, force reset, `/event create`, lệnh MC, lỗi giao dịch; giữ `AUDIT_RETENTION_DAYS`, mặc định 90). Có bộ lọc che secret (token, key, password) và không ghi nội dung tin nhắn người dùng ngoài phần cắt ngắn. Log Docker (`json-file` 10m × 3) là lớp dự phòng thứ hai. Test: xoay file, xoá theo tuổi và theo dung lượng, filter che secret, không chặn loop.

### Nhóm 8: MinIO
- Thêm `minio` vào `requirements` (pin). Lớp `ObjectStore` mỏng trong `core/`: put/get/delete, gọi qua `asyncio.to_thread`, cấu hình qua env (`MINIO_ENDPOINT`, `MINIO_BUCKET`, `MINIO_ACCESS_KEY`, `MINIO_SECRET_KEY`, `MINIO_SECURE`).
- SFX: bản chính trên bucket, cache local khi phát (ffmpeg cần đường dẫn local); `last_request_channel.txt` chuyển sang bảng `guild_state` trong SQLite hoặc bucket; log giữ local.
- Backup SQLite bằng backup API (không copy file nóng) lên bucket theo lịch, kèm test restore; fallback đĩa local khi chưa cấu hình MinIO; script migrate idempotent.
- Gate: test với MinIO giả (mock) + một lần thử thật khi có môi trường.

### Nhóm 9: Docker và dọn dẹp (CI/CD để sau khi có phần cứng)
- Dockerfile: base pin phiên bản, cài ffmpeg trong image, copy `requirements` trước để tận dụng cache lớp, chạy user không phải root, `HEALTHCHECK`, `STOPSIGNAL SIGTERM`; `.dockerignore` (`.env`, `.git`, `.venv`, `data/`, `*.log`, `main.py.backup`, `tests/`).
- `docker-compose.yml`: bot + MinIO + volume cho `data/`; biến môi trường qua `.env` ngoài image; policy restart.
- Pin dependencies (hoặc lock file); xoá `main.py.backup`, `test_chat_history.txt`, legacy JSON, bước migrate trong deploy.yml; cập nhật README/docs cho đúng thực tế.
- Ghi chú vận hành: update = dừng container cũ rồi chạy container mới (gián đoạn vài giây đến ~15 giây, đúng với bot Discord vì không được chạy hai bản cùng lúc); dọn image cũ định kỳ (`docker image prune`); rollback bằng tag image trước.
- CI/CD: viết lại sau khi có máy Linux mới.

## 6. Cách kiểm thử

- Probe: `tests/test_audit_probe.py`, `tests/test_audit_time_audio.py` (dùng `SQLiteStorage` thật trên `tmp_path`, mock Discord/OpenAI/RCON, "restart" bằng cách tạo instance mới trên cùng DB, đóng băng thời gian bằng patch `datetime`).
- Suite cũ: `.venv\Scripts\python.exe -m pytest tests/ --ignore=tests/test_audit_probe.py --ignore=tests/test_audit_time_audio.py -q` (kỳ vọng 74 pass).
- Ghi chú test: T5, U3, U8, B3 dựa kỳ vọng do builder đặt (ghi trong comment từng test); A2/A5 dùng thread thật nên có thể flaky; T12/C14 29/02 theo quyết định mục 3.4. Cập nhật B1/B2/B3 khi chính sách MC đã chốt (mở cho mọi người).

## 7. Câu hỏi còn mở

1. Phần cứng mới: chưa có; chưa biết RAM/CPU, OS cụ thể, MinIO chạy cùng máy hay riêng (mặc định: cùng máy trong compose).
2. IP/VM/fingerprint SSH và RCON của Minecraft mới (khi có thì điền env).
3. Privileged intents đã bật trong developer portal chưa?
4. Chính sách chi tiết lệnh RCON được phép/chặn.
5. Múi giờ host máy mới (không còn quan trọng nếu mọi nơi dùng `VIETNAM_TZ` rõ ràng).
6. `validate_and_clean` hằng giờ xoá giờ tháng của người bị gỡ khỏi competition: đúng ý định không?

## 8. Phụ lục: file và dòng quan trọng

`main.py` (150 load_features, 384 on_ready, 89-110 log handler, 211-372 help, 393-416 sfx cleanup) · `core/storage.py` (55-57 `_call`, 62-68 PRAGMA, 99-228 schema, 340-535 `_save_*`, 695-704 spend, 759-764 migration, 786-825 events) · `core/guild_config.py` · `core/permissions.py` · `core/rate_limiter.py` · `core/validation.py` · `features/voice_track.py` (251-339 checkpoint/role, 494-625 reset tháng, 648-703 voice events, 715-857 audio, 898-1041 force reset, 1049-1167 rank, 1361-1488 entry) · `features/economy.py` (101-154 events, 197-251 purchase, 337-383 view, 675-742 notifier, 766-784 custom events) · `features/channel_track.py` (87-96, 168-258, 358-370) · `features/birthday.py` (56-108) · `features/ai_chat.py` (79, 136-231, 242-271) · `features/agent.py` (9-242 tools, 244-267 prompt, 277-427, 658-749) · `features/minecraft.py` (29-48 RCON, 134-185 SSH/shutdown, 302-320 auto shutdown, 409-641 lệnh) · `.github/workflows/deploy.yml` (cũ, không dùng được) · `docker/Dockerfile`.
