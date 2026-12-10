# CI/CD (GitHub Actions + Docker + Tailscale)

Workflow: `.github/workflows/ci-cd.yml`. Script chạy trên server: `scripts/deploy.sh`. Cài server lần đầu: `scripts/server_setup.sh`.

## Luồng
```
push/PR -> test (pytest + main.py --check)
push main / dispatch -> build (runner GitHub, push ghcr.io) -> deploy (Tailscale + SSH, server chỉ pull)
```
- `test`: chạy cho mọi push và PR (kể cả PR từ fork), KHÔNG dùng secret.
- `build`: chỉ push vào main hoặc chạy tay từ main (không đặt `tag`). `build` và `deploy` đều yêu cầu `github.ref == 'refs/heads/main'`. Tag ảnh: `sha-<12 ký tự commit>` và `latest`. Build KHÔNG chạy trên server (2 CPU yếu).
- `deploy` (`timeout-minutes: 20`): environment `production`, chỉ ở repo `DinhIchMinhHoang/Beanie-bot`, không chạy cho PR. Kiểm tra tag/digest/`GHCR_USER` (`^[A-Za-z0-9-]{1,39}$`), vào tailnet bằng `tailscale/github-action` (OAuth, `tag:ci`), SSH vào `claude@100.109.221.32` với host key ghim sẵn (`StrictHostKeyChecking yes`, `ServerAliveInterval 15`, `ServerAliveCountMax 4`). File compose/garage/`deploy.sh` được upload vào `~/beanie/.incoming/`; `deploy.sh` chỉ `mv` vào chỗ sau khi preflight qua (compose cũ lưu ở `.compose.prev`, tự khôi phục khi rollback). Đăng nhập GHCR bằng `GITHUB_TOKEN` qua stdin, chạy `deploy.sh <tag> <digest>` TÁCH RỜI (`setsid nohup`, SSH rớt không giết deploy), rồi poll `deploy.result` (`OK <tag>` / `FAILED <tag>`) tối đa 12 phút bằng các lệnh ssh ngắn, in dòng mới của `deploy.log`. FAILED/timeout thì job fail. Cuối job luôn `docker logout` và xoá khoá SSH (nếu timeout, deploy có thể vẫn chạy trên server: xem `deploy.log`).
- Digest: job build xuất digest, deploy pull `ghcr.io/dinhichminhhoang/beanie-bot@sha256:<digest>` rồi tag lại local thành `sha-<12>` (state/rollback dùng tag). Digest phải khớp `^sha256:[a-f0-9]{64}$`.
- Chạy tay (từ main): Actions > CI-CD > Run workflow. `tag` để trống = chạy đủ pipeline (test, build, deploy commit hiện tại). `tag` có giá trị (ví dụ `sha-1a2b3c4d5e6f`) = bỏ qua build và deploy tag đó; KHÔNG yêu cầu test xanh (để rollback được khi test đỏ). Không có tag build lẫn input thì deploy fail sớm với thông báo rõ.
- Pin action: `tailscale/github-action` và `docker/login-action` đang dùng tag major, có TODO "pin by SHA after verifying" (chưa pin vì không chắc SHA). Mọi `actions/checkout` có `persist-credentials: false`.
- Concurrency: nhóm `deploy`, không huỷ deploy đang chạy. PR có nhóm riêng và tự huỷ bản cũ.

## `scripts/deploy.sh <tag|rollback> [sha256:digest]`
0. `flock -n .deploy.lock` (deploy khác đang chạy thì thoát ngay, báo rõ). `trap '' HUP PIPE`; `log()` ghi `deploy.log` bằng `>>`, stderr best-effort (stderr chết không làm hỏng deploy). Xoá `deploy.result` cũ khi bắt đầu; ghi `deploy.result` (tmp + mv) khi kết thúc.
1. Kiểm tra: `.env` tồn tại (không bao giờ in), `docker compose`, trống đĩa >= 2 GB; tag khớp `^[A-Za-z0-9._-]{1,128}$`.
2. Pull `...:<tag>` (hoặc `...@sha256:<digest>` rồi tag lại local). Tag `latest` luôn pull, không đi nhánh idempotent.
3. Pre-flight: `docker run --rm` ảnh mới (read-only, tmpfs, cap-drop ALL, no-new-privileges, uid 10001, data = tmpfs tạm, không mạng) chạy `python main.py --check` (20 dòng cuối được in ra stderr), rồi `BOT_TAG=<tag> docker compose config -q` và `docker compose pull garage` (pull lỗi chỉ WARN nếu image garage đã có local). Lỗi thì thoát 1, bot cũ không bị đụng và compose mới chưa được áp dụng.
4. Backup `timeout 120 docker compose exec -T bot python scripts/backup_now.py`; bỏ qua khi `rollback` hoặc `SKIP_BACKUP=1`. Nếu `scripts/backup_now.py` chưa có trong ảnh đang chạy: lần deploy đầu (chưa có `.deploy_state`) chỉ WARN lớn "NO BACKUP AVAILABLE" rồi tiếp tục; các lần sau coi là lỗi backup. Lỗi + có S3 thì huỷ deploy; lỗi + không S3 thì cảnh báo và tiếp tục.
5. `mv` file từ `.incoming/` vào chỗ (compose cũ -> `.compose.prev`), rồi `switch_to`: `stop -t 40 bot`, `up -d --no-deps garage`, `up -d --no-deps bot`; mỗi bước `|| return 1` (trả mã rõ ràng, không dựa `set -e` trong hàm dùng trong `if`). `BOT_TAG` truyền qua biến môi trường của tiến trình (ưu tiên hơn `.env`), nên `.env` không bị sửa hay in. `.deploy_state` ghi bằng tmp + mv.
6. `if switch_to && wait_healthy 150 s; then OK; else rollback; fi`. Rollback cũng tường minh: khôi phục compose từ `.compose.prev`, `switch_to <tag cũ>`, chờ healthy; nếu rollback hỏng thì log "ROLLBACK FAILED" + trạng thái cuối và exit != 0. Trap EXIT/ERR luôn log trạng thái cuối vào `deploy.log`, và nếu bot đang dừng mà biết `CURRENT_TAG` thì thử đúng một lần `up -d --no-deps bot` với tag đó (có cờ chống đệ quy). Lưu ý: bot có thể vẫn down nếu cả rollback lẫn lần thử cuối đều hỏng; khi đó cần can thiệp tay.
7. Thành công: ghi `.deploy_state` (`PREVIOUS_TAG`, `CURRENT_TAG`), xoá ảnh cũ của repo này (đếm theo image ID riêng biệt, giữ tag hiện tại + trước + 1 image mới nhất còn lại; prune lỗi chỉ WARN, không làm deploy fail), in `docker stats`.
- Deploy lại tag đang chạy (trừ `latest`) chỉ kiểm tra health. `bash scripts/deploy.sh rollback` chuyển về `PREVIOUS_TAG`.
- Lần deploy đầu: nếu bot cũ đang chạy bằng systemd (legacy), dừng và disable nó trước (`sudo systemctl disable --now <unit>`), vì một token chỉ có một gateway session.
- Downtime vài giây là chủ ý (một token chỉ có một gateway session).
- Lưu ý: nếu tự chạy `docker compose up` tay mà không đặt `BOT_TAG`, compose dùng `BOT_TAG` trong `.env` (mặc định `latest`). Dùng `BOT_TAG=$(sed -n 's/^CURRENT_TAG=//p' .deploy_state) docker compose up -d bot`.

## Việc owner phải làm một lần
1. Server: chạy `bash scripts/server_setup.sh` (user `claude`), tạo `~/beanie/.env` (chmod 600), chạy `docker/garage/init.sh`, điền khoá S3 vào `.env`.
2. Tạo khoá deploy: `ssh-keygen -t ed25519 -f deploy_key -C github-deploy -N ""`; thêm `deploy_key.pub` vào `~claude/.ssh/authorized_keys` trên server; xoá khoá private cục bộ sau khi đã đưa vào secret.
3. Lấy host key: `ssh-keyscan -t ed25519 100.109.221.32` (từ máy tin cậy trong tailnet), dán nguyên dòng vào secret `DEPLOY_KNOWN_HOSTS`.
4. Tailscale: admin console > Settings > OAuth clients > tạo client scope `auth_keys` (write), tag `tag:ci`. Dán Client ID/Secret vào `TS_OAUTH_CLIENT_ID`, `TS_OAUTH_SECRET`.
5. GitHub: Settings > Environments > tạo `production`; đặt 4 secret `TS_OAUTH_CLIENT_ID`, `TS_OAUTH_SECRET`, `DEPLOY_SSH_KEY`, `DEPLOY_KNOWN_HOSTS` ở mức ENVIRONMENT (không đặt ở repo). Trong environment đó đặt "Deployment branches" = chỉ `main`. Nên bật Required reviewers nếu muốn duyệt tay từng lần deploy.
6. Tailscale ACL (Access controls), gộp vào policy hiện có:
```json
{
  "tagOwners": { "tag:ci": ["autogroup:admin"] },
  "grants": [
    { "src": ["tag:ci"], "dst": ["100.109.221.32"], "ip": ["tcp:22"] }
  ]
}
```
CẢNH BÁO: xoá mọi rule allow-all mặc định (ví dụ `{"src":["*"],"dst":["*:*"]}` hoặc grant `*` -> `*`), nếu không `tag:ci` vẫn tới được mọi máy. `tag:ci` chỉ được `tcp:22` tới server này. Cần kiểm chứng ở lần chạy đầu (TO-VERIFY): action v3 + OAuth đăng ký node ephemeral khi có `tags`; sau job, node phải tự biến mất khỏi Machines.

Nếu policy dùng `acls` kiểu cũ: `{"action":"accept","src":["tag:ci"],"dst":["100.109.221.32:22"]}`. Chỉ cấp cổng 22 tới server này. Nếu server bật Tailscale SSH thì cần thêm rule `ssh` cho `tag:ci` -> user `claude`.

## Package GHCR
Package tạo lần push đầu mặc định PRIVATE theo repo. Deploy dùng `GITHUB_TOKEN` của job (`packages: read`, hết hạn khi job xong) để `docker login` trên server, nên package private vẫn pull được. Muốn public: GitHub > Packages > beanie-bot > Package settings > Change visibility (khi đó ai cũng pull được ảnh, nên đảm bảo ảnh không chứa secret: `.env` không nằm trong ảnh, xem `.dockerignore`). Nếu package không tự liên kết repo, gán trong Package settings > Manage Actions access (thêm repo, quyền Read) để `GITHUB_TOKEN` pull được. Pull tay ngoài CI cần PAT `read:packages`.

## Rủi ro
- Repo public: workflow PR từ fork chỉ chạy `test` (không secret; `pull_request_target` bị cấm bằng test). Job `deploy` có guard repo + không chạy PR; secret chỉ nằm ở job này.
- Ai có quyền ghi vào `main` hoặc chạy workflow là deploy được: bật branch protection và Required reviewers cho `production`.
- Khoá deploy là SSH key không passphrase; hạn chế bằng ACL (chỉ `tag:ci` -> :22) và có thể giới hạn trong `authorized_keys` (`restrict,command=` không dùng được vì cần scp/tar; chấp nhận rủi ro này).
