# CodexPulse

CodexPulse monitors a ChatGPT account's Codex allowance in Docker. It uses the
official Codex CLI and its public App Server protocol. A read-only poll runs
every 180 seconds by default. An optional scheduled Ping asks Codex to answer
`Pong` and consumes model allowance if the request reaches the service.

CodexPulse is an independent MIT-licensed project and is unaffiliated with OpenAI.

## How it works

Each poll starts a short-lived `codex app-server` stdio session, performs the
initialization handshake, and reads the account and its rate limits. The
monitor identifies five-hour and weekly windows by their 300- and
10,080-minute durations and reports usage and server-provided reset times.
The default mode only polls for status.

Optional Ping requires an earlier observation of nonzero usage in the current
five-hour `codex` bucket. It then requires a fresh report with zero usage and
an advanced reset timestamp between 1 and 30 minutes after the observed boundary.
The weekly allowance and all returned buckets must be understood, current, and
available. The model and reasoning effort must be listed by App Server, and a
second quota read must confirm the transition. First startup with a zero-use
window, missing fields, delayed or ambiguous resets, and accounts without both
window lengths can all cause Ping to be skipped. Poll at an interval well below
30 minutes if Ping is enabled.

OpenAI documents the five-hour allowance and server reset timestamps. The
reviewed documentation does not guarantee that a first request starts the
five-hour window. The rollover rule is a conservative inference from the
observed timestamps and usage. It may skip a genuine reset. A successful
request does not establish how the next window will behave.

The monitor records the handled reset on disk before trying a Ping; a process
restart, transport error, or timeout does not trigger another CLI invocation
for that reset. It also enforces a minimum five-hour interval between attempts.
Use a single deployment per account. Different volumes do not share scheduling
state. Keep the NAS clock synchronized. Quota reads and model requests are
separate service operations, so concurrent activity elsewhere on the account
can change the balance between them. Account billing follows OpenAI's rules.
CodexPulse does not purchase credits, redeem resets, switch models or accounts,
or retry a Ping at the application level. The official CLI controls its own
transport behavior.

The image uses pinned official Codex CLI 0.173.0 binaries for Linux AMD64 and
ARM64, a non-root user, a private writable volume, and rotating Docker logs.

## Configuration

Use a Compose `.env` file or export these variables before running Compose.
Apply changes with `docker compose up -d`.

| Variable | Default | Purpose |
| --- | --- | --- |
| `CODEXPULSE_IMAGE` | `ghcr.io/coffee522/codex-pulse:0.1.0` | Compose image reference |
| `CODEXPULSE_INTERVAL_SECONDS` | `180` | Seconds between polls |
| `CODEXPULSE_PING_ENABLED` | `false` | Set `true` to enable scheduled Ping |
| `CODEXPULSE_MODEL` | `gpt-6-luna` | Exact model identifier |
| `CODEXPULSE_REASONING_EFFORT` | `low` | Reasoning effort supported by the selected model |
| `CODEXPULSE_RPC_TIMEOUT_SECONDS` | `15` | Timeout per App Server request |
| `CODEXPULSE_PING_TIMEOUT_SECONDS` | `60` | Timeout for the Codex exec process |
| `TZ` | `Asia/Taipei` | Log and reset-time display time zone |

Timing settings accept integers from 1 to 86,400. The image sets internal
`HOME` and `CODEX_HOME` paths inside its Docker volume.

## Local development on Windows

From PowerShell with Docker Desktop's Linux engine running:

```powershell
Set-Location C:\Project\CodexPulse
python -m unittest discover -s tests -v
docker build -t codexpulse:local .
$env:CODEXPULSE_IMAGE = 'codexpulse:local'
docker compose up -d
docker compose logs -f codexpulse
```

Use `Ctrl+C` to leave the logs. An empty volume should initially report that
ChatGPT login is required. To test live read-only monitoring, follow the same
Device Code command below with Ping disabled. Use `docker compose down` to
stop and remove the container while keeping the volume.

## NAS 部署

先用 SSH 連線至 NAS。以下在 NAS 的 shell 執行，主機只需 Docker、Docker Compose
以及下載檔案用的 `curl`。也可以在 GitHub 開啟 `compose.yaml`，將檔案存到同一目錄。

```sh
mkdir -p "$HOME/codexpulse"
cd "$HOME/codexpulse"
curl -fsSL https://raw.githubusercontent.com/coffee522/codex-pulse/v0.1.0/compose.yaml -o compose.yaml
docker compose pull
docker compose up -d
```

Compose 預設使用 `ghcr.io/coffee522/codex-pulse:0.1.0`。若只想下載映像，
可直接執行 `docker pull ghcr.io/coffee522/codex-pulse:0.1.0`。

在 ChatGPT **設定 → 安全性**開啟 Device Code 登入。若使用受管工作區，
這項功能可能需要管理員啟用。在 NAS shell 執行：

```sh
docker compose exec codexpulse codex login --device-auth
```

以你自己的瀏覽器開啟 CLI 顯示的網址，用 Bitwarden 的 Passkey 或安全金鑰登入，
再輸入終端機顯示的一次性代碼。代碼只需在你的瀏覽器使用。CLI 會將登入狀態寫入
Docker Volume，下一次輪詢會重新讀取。可隨時查看狀態及操作容器：

```sh
docker compose ps
docker compose logs --tail 50 -f codexpulse
docker compose stop
docker compose start
docker compose restart
```

在 `.env` 新增下列設定可開啟定時 Ping。若要停用，把 `true` 改成 `false`，
再執行相同的套用指令。預設僅監控額度。

```dotenv
CODEXPULSE_PING_ENABLED=true
CODEXPULSE_INTERVAL_SECONDS=180
```

```sh
docker compose up -d
```

更新時，保留 `.env` 中的原有設定，並將 `CODEXPULSE_IMAGE` 設成已發布的版本。
若使用 `ghcr.io/coffee522/codex-pulse:latest`，每次拉取可取得最新發布版本。
維持原本部署目錄及 Compose 專案名稱，容器會重用同一個 volume。

```sh
docker compose pull
docker compose up -d
docker compose logs --tail 50 codexpulse
```

### 常見問題

- **要求登入或登入已失效**：重跑 `docker compose exec codexpulse codex login --device-auth`，
  使用原本的帳號。登入憑證交由官方 CLI 儲存與更新，請勿分享 volume 的內容。
- **Device Code 登入失敗**：檢查 ChatGPT 安全性設定、工作區權限、NAS 時間、
  DNS 與對外 HTTPS 連線。
- **Ping 未執行**：確認已啟用設定、日誌出現兩個有效窗口，並查看跳過原因。
  若模型或推理深度不可用，可以手動調整設定；程式會維持指定的模型。
- **映像無法下載**：檢查版本標籤、NAS 的 CPU 架構、DNS 及對 GHCR 的連線。
- **保留登入與排程**：`docker compose down` 會保留具名 volume。
  `docker compose down -v` 會刪除它及其中的登入與排程狀態。

## Official references

- [Codex App Server](https://learn.chatgpt.com/docs/app-server)
- [Authentication](https://learn.chatgpt.com/docs/auth)
- [Non-interactive mode](https://learn.chatgpt.com/docs/non-interactive-mode)
- [Developer commands](https://learn.chatgpt.com/docs/developer-commands)
- [Models](https://learn.chatgpt.com/docs/models)
- [How resets work in Codex](https://help.openai.com/en/articles/20001498-how-resets-work-in-codex)
- [OpenAI Codex CLI 0.173.0](https://github.com/openai/codex/releases/tag/rust-v0.173.0)
