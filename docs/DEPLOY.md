# Deploy (Docker)

## Cài đặt lần đầu trên server
1. User `claude` phải nằm trong group `docker` (`sudo usermod -aG docker claude`, đăng nhập lại).
2. Clone repo (hoặc chỉ copy `docker-compose.yml`, `docker/garage/`, `.env.example`) vào một thư mục, ví dụ `~/beanie-bot`.
3. `cp .env.example .env`, điền token/secret. Tạo secret: `openssl rand -hex 32`.
   Tạo thư mục dữ liệu trước khi chạy (bot chạy bằng uid 10001, không phải root): `mkdir -p data garage/meta garage/data && chown 10001:10001 data`. Garage cũng chạy uid 10001 (xem `docker-compose.yml`), nên `garage/*` cũng phải thuộc 10001. Không có sudo thì dùng `bash scripts/server_setup.sh` (chown qua container alpine).
4. `docker compose up -d garage`, rồi `bash docker/garage/init.sh`. Script in `Key ID` và `Secret key` ra stdout: chép vào `.env` (`S3_ACCESS_KEY`, `S3_SECRET_KEY`).
5. `docker compose up -d`.

## Object storage, SFX và backup (Garage)
Biến môi trường (`.env`): `S3_ENDPOINT` (rỗng = tắt, bot chỉ dùng đĩa local), `S3_BUCKET` (mặc định `beanie`), `S3_ACCESS_KEY`, `S3_SECRET_KEY`, `S3_REGION` (`garage`), `S3_SECURE` (tự suy ra từ http/https), `S3_TIMEOUT` (10 giây), `BACKUP_ENABLED` (mặc định true khi có S3), `BACKUP_HOUR_VN` (4), `BACKUP_KEEP` (14).
- SFX: khi có S3, bucket là bản chính (`sfx/<guild>/custom_<uid>.<ext>`), `data/sfx` là cache. Upload lỗi thì giữ file local, chạy lại: `docker compose exec bot python scripts/sync_sfx.py` (đẩy lên; `--pull` kéo xuống, idempotent). Lần đầu chuyển từ đĩa sang bucket: chạy `sync_sfx.py` một lần.
- Backup: mỗi ngày lúc `BACKUP_HOUR_VN` (giờ VN) và một lần sau khi khởi động nếu bản mới nhất cũ hơn 24 giờ. Snapshot bằng `VACUUM INTO` (nhất quán, không copy file nóng), gzip, đẩy lên `backups/beanie-YYYYmmdd-HHMMSS.sqlite3.gz`, giữ `BACKUP_KEEP` bản mới nhất. Chạy tay (trong deploy script): `docker compose exec bot python scripts/backup_now.py` (exit 0/1). Lịch sử trong `data/logs/audit.log` (sự kiện `backup`, `s3_error`).
- Restore (dừng bot trước): `docker compose run --rm bot python scripts/restore_db.py latest --dest data/beanie.sqlite3 --force`. Script tải, giải nén, chạy `PRAGMA integrity_check`; không ghi đè DB sẵn có nếu thiếu `--force`. Nên thử restore sang đường dẫn khác (`--dest /tmp/check.sqlite3`) định kỳ để kiểm chứng.
- Chưa kiểm chứng trên server thật (nhóm 9): các lệnh Garage CLI trong `docker/garage/init.sh` (đánh dấu `TODO-VERIFY`: `node id -q`, văn bản `NO ROLE ASSIGNED`, `layout assign -c 20G`, số version của `layout apply`, cờ `--show-secret`), và việc SDK `minio` làm việc với Garage (path-style, region `garage`).

## Minecraft SSH (`MC_SSH_HOST_KEY_FINGERPRINT`)
Bot chỉ SSH vào VM Minecraft khi host key khớp fingerprint ghim trong `.env`. Nếu `MC_SSH_HOST_KEY_FINGERPRINT` để trống thì SSH bị TẮT hoàn toàn (không start/force-kill qua SSH; tắt VM chỉ khi xác nhận được qua RCON + mcstatus). Lấy fingerprint từ máy tin cậy:
```
ssh-keyscan -t ed25519 <SSH_HOST> > hostkey.pub
ssh-keygen -lf hostkey.pub        # in ra dạng SHA256:xxxxxxxx...
```
Chép nguyên chuỗi `SHA256:...` vào `MC_SSH_HOST_KEY_FINGERPRINT`. Đổi VM/cài lại OS thì phải lấy lại. Các biến khác: `MC_SERVER_IP`, `MC_RCON_ALLOW` / `MC_RCON_DENY` (danh sách lệnh phân cách bằng dấu phẩy; DENY được cộng vào danh sách chặn mặc định, ALLOW không bao giờ mở lại lệnh bị chặn mặc định như `op`).

## Voice (DAVE / `davey`)
- `davey` được ghim `==0.1.7` trong `requirements.txt`. discord.py 2.7.1 khai báo `davey>=0.1.0` nên image build mới sẽ lấy `davey 0.2.0`; bản này đổi API (`process_commit`/`process_welcome` không còn cập nhật key, cần `prepare_transition`/`execute_transition`) mà discord.py 2.7.1 chưa gọi, nên bot gửi audio bằng key cũ và không ai nghe thấy (discord.py PR #10548, issue #10557/#10549). Chỉ gỡ ghim khi discord.py hỗ trợ davey 0.2. Kiểm tra: `docker compose exec -T bot pip list | grep -i davey` và dòng `Voice: libopus loaded; davey ...` trong `beanie.log`.
- `VOICE_DEBUG=1` (mặc định) ghi DEBUG của `discord.voice_state`, `discord.voice_client`, `discord.gateway` (chỉ dòng voice/DAVE/MLS) vào `data/logs/voice_debug.log`, không vào `beanie.log`. Đặt `0` để tắt. Khi chờ DAVE quá hạn, `beanie.log` có dòng WARNING `voice DAVE not ready ... dave_diag ...`.

## Cập nhật
```
docker compose pull bot
docker compose up -d bot
docker compose ps        # cột STATUS phải là healthy
docker compose logs -f bot
```
Deploy tự động (CI/CD, xem `docs/CICD.md`) dùng `scripts/deploy.sh <tag>` trên server: pre-flight, backup, health wait, tự rollback. Rollback tay: `bash scripts/deploy.sh rollback`. `BOT_TAG` do script truyền qua biến môi trường, không sửa `.env`.
Deploy chạy tách rời trên server (kết quả ở `deploy.result`, log ở `deploy.log`), có `flock` chống chạy song song; nếu còn bot systemd cũ thì dừng/disable nó trước lần deploy đầu.
Luồng replace có downtime vài giây theo thiết kế (mỗi token chỉ có một gateway session, không chạy 2 bản song song).

## Dọn dẹp
- `docker image prune -f` xoá image cũ. Log container tự xoay vòng (10m x 3 file).
- Kiểm tra dung lượng: `docker system df`, `du -sh data garage`.

## Giới hạn tài nguyên
Server chỉ có 2 CPU yếu, 4.8 GB RAM, dùng chung. `BOT_MEM_LIMIT`, `BOT_CPUS`, `GARAGE_MEM_LIMIT`, `GARAGE_CPUS` (đặt trong `.env`) mặc định: bot 384m / 1.0 CPU / pids 256, Garage 128m / 0.5 CPU (tổng 512m RAM, 1.5 CPU). `memswap_limit` = `mem_limit` (không dùng swap).

Đo ngày 2026-12-10 trên server thật (2 CPU Core 2 Duo, 4.8 GB RAM), container đã siết (read-only, cap-drop ALL, user 10001), `python scripts/loadtest.py` (không kết nối Discord, LLM giả, backup lên Garage thật):
10 guild x 300 user, 200 lượt chat giả có tool loop, voice checkpoint + rollover tháng + leaderboard, 3 ffmpeg giải mã đồng thời, backup VACUUM INTO + gzip.

| Giới hạn (mem / cpus) | OOM | exit | RSS đỉnh python | ffmpeg đỉnh (mỗi tiến trình, tổng 3) | lag vòng lặp p95 | thời gian |
|---|---|---|---|---|---|---|
| 256m / 0.5 | không | 0 | 148 MB | 52.7 / 158 MB | 719 ms | 52.7 s |
| 256m / 1.0 | không | 0 | 148 MB | 52.9 / 156 MB | 370 ms | 28.9 s |
| 384m / 0.5 | không | 0 | 148 MB | 53.1 / 158 MB | 729 ms | 52.7 s |
| 384m / 1.0 | không | 0 | 148 MB | 53.1 / 158 MB | 361 ms | 28.8 s |
| 512m / 0.5 | không | 0 | 148 MB | 52.9 / 158 MB | 734 ms | 52.8 s |
| 512m / 1.0 | không | 0 | 147 MB | 53.0 / 158 MB | 368 ms | 29.3 s |
| 768m / 0.5 | không | 0 | 148 MB | 53.0 / 158 MB | 725 ms | 52.9 s |
| 768m / 1.0 | không | 0 | 148 MB | 52.9 / 159 MB | 368 ms | 29.2 s |

- Idle 60 s (import mọi cog, heartbeat): `docker stats` 92 MiB, RSS đỉnh 115 MB, 3 thread, CPU ~0.2%, lag p95 0.2 ms. Garage sau lưu lượng S3: ~3 MiB, 10 pid.
- Không mức nào bị OOM (kể cả 256m), nên chọn 256m x 1.5 = 384m. Lag p95 KHÔNG đạt < 250 ms ở lần nào: 200 lượt chat giả (MagicMock) ăn ~29 s CPU nên lag do tải giả; với 20 lượt chat, 1.0 CPU cho p95 253 ms, 0.5 CPU cho 388 ms. Vì vậy giữ 1.0 CPU (0.5 CPU làm lag gấp đôi).
- Lưu ý: voice thật (Opus encode, mỗi voice client đang phát một ffmpeg) chỉ được mô phỏng bằng 3 ffmpeg giải mã mp3 đồng thời (test 1 và 3); mỗi ffmpeg thêm ~53 MB RSS, nên nhiều phiên voice cùng lúc phải tính thêm RAM (6 phiên ~ +160 MB nữa, vẫn cần theo dõi và tăng `BOT_MEM_LIMIT`).
Root fs của bot là read-only: chỉ ghi được vào `/app/data` (volume) và `/tmp` (tmpfs 64m). `beanie.log` và `last_request_channel.txt` được symlink vào `/app/data`.
Healthcheck cần bot ghi `/app/data/.heartbeat` (sẽ thêm ở nhóm sau); tới lúc đó container sẽ báo unhealthy.
