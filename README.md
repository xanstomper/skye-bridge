# Skye

**Skye** is a lightweight, single-file, stdlib-only HTTP bridge (`skye.py`) that connects remote/cloud AI agents (Codex Cloud, ChatGPT, Claude, Gemini, Qwen, etc.) and a dark-mode browser dashboard to **local shell commands, local AI coding CLIs, and host files** on your machine.

---

## How It Works

```text
  Cloud / Web AI Agent (or Browser UI)
                 │
       HTTPS / Reverse Proxy / Cloudflare Tunnel
                 │
                 ▼
      skye.py (ThreadingHTTPServer @ 127.0.0.1:9123)
        ├── Auth & CSRF  (Bearer / X-Skye-Token / X-Bridge-Token / HttpOnly cookie)
        ├── /llms.txt    (Machine-readable API & runner spec, never exposes tokens)
        ├── File API     (/api/ls, /api/file read & write)
        └── Job Manager  (subprocess session groups, rolling output buffer, timeout reaper)
                 │
                 ├── shell   -> bash -lc "<prompt>"
                 ├── codex   -> codex exec --skip-git-repo-check -s workspace-write "<prompt>"
                 ├── claude  -> claude -p --dangerously-skip-permissions "<prompt>"
                 ├── gemini  -> gemini -p "<prompt>" -y
                 ├── hermes  -> hermes -z "<prompt>"
                 ├── mochi   -> mochi -p --auto "<prompt>"
                 ├── agent   -> configurable `agent_cmd` template in config.json
                 └── custom  -> user-defined templates under `runners` in config.json
```

### Architecture & Design Choices

1. **Zero external dependencies:** Uses only Python 3 standard library (`http.server.ThreadingHTTPServer`, `subprocess`, `threading`, `secrets`, `urllib.parse`, `json`). No Flask/FastAPI, WebSockets, or persistent SSE streams.
2. **Short-lived HTTP + Keep-Alive:** `Protocol/1.1` with a `65s` socket idle timeout makes it reliable behind Cloudflare Quick Tunnels (`*.trycloudflare.com`), nginx reverse proxies, or SSH tunnels. When exposed through `*.trycloudflare.com`, synchronous `/api/exec` automatically caps its inline wait to `90s` before returning HTTP `202` with a poll URL so upstream proxy timeouts are avoided.
3. **Auto-discovered CLI runners:** At startup, `skye.py` prepends common user bin directories (`~/.local/bin`, `~/.npm-global/bin`, `~/.opencode/bin`, `~/.cargo/bin`, `~/go/bin`, `/usr/local/bin`) to `PATH` and registers whichever of `codex`, `claude`, `gemini`, `hermes`, and `mochi` exist alongside `shell`, optional `agent_cmd`, and any custom `runners`.
4. **Isolated non-interactive job execution:** Every job runs in its own session (`start_new_session=True`) with `TERM=dumb`, `NO_COLOR=1`, `CI=1`, `GIT_TERMINAL_PROMPT=0`, optional `stdin`, live ANSI-sequence stripping (`strip_ansi`), a rolling tail cap (`max_out_bytes`, default `256 KB`), concurrency cap (`max_jobs`, default `4`), and a background reaper thread that terminates process groups (`SIGKILL`) after `job_timeout` (default `1800s`).
5. **Security controls:**
   - Localhost bind by default (`127.0.0.1:9123`).
   - API endpoints require `Authorization: Bearer <token>`, `Authorization: Basic ...:<token>`, `X-Skye-Token: <token>`, `X-Bridge-Token: <token>`, or a `skye_s` `HttpOnly; SameSite=Strict` session cookie from `/api/login`.
   - Login brute-force protection (`429` after 8 failures in 60s) using constant-time `secrets.compare_digest`.
   - CSRF protection (`X-Skye: 1` or `X-Bridge: 1`) on cookie-authenticated `POST` requests and `/api/login`.
   - Origin-pinned CORS (`_PUBLIC_ORIGIN` derived from `public_url` in `config.json`) — untrusted origins do not receive `Access-Control-Allow-Origin`.

---

## Setup

### 1. Configure `config.json`

Copy [config.example.json](config.example.json) to `config.json` (which is gitignored):

```bash
cp config.example.json config.json
chmod 600 config.json
```

Generate a strong token and edit `config.json`:

```bash
python3 - <<'PY'
import json, secrets
cfg = json.load(open("config.example.json"))
cfg["password"] = secrets.token_urlsafe(32)
cfg["public_url"] = "https://your-tunnel-or-domain.example/bridge"
json.dump(cfg, open("config.json", "w"), indent=2)
print("Token written to config.json")
PY
```

| Config key | Default | Description |
|---|---|---|
| `password` | *(required)* | Bearer token / web UI login password |
| `bind` | `"127.0.0.1"` | Listen interface |
| `port` | `9123` | Listen port (overridable via `SKYE_PORT`) |
| `public_url` | `""` | Public HTTPS URL shown in UI, `/llms.txt`, and allowed for CORS |
| `agent_cmd` | `null` | Command template for `"runner": "agent"` using `{prompt}` (shell-quoted) |
| `runners` | `{}` | Map of custom runner names → command templates using `{prompt}` |
| `max_jobs` | `4` | Max concurrent running jobs (`429` if exceeded) |
| `job_timeout` | `1800` | Seconds before background reaper kills a job |
| `max_out_bytes` | `262144` | Rolling output buffer retained per job (`256 KB`) |
| `max_file_bytes` | `524288` | Max bytes returned by `GET /api/file` (`512 KB`) |
| `max_prompt_bytes` | `65536` | Max prompt payload (`64 KB`) |
| `keep_jobs` | `50` | Number of finished jobs retained in memory |
| `strip_ansi` | `true` | Strip ANSI escape codes from output by default |

Set `SKYE_CONFIG=/path/to/config.json` if you want to load an alternate config file.

### 2. Run Directly or via `systemd --user`

Run manually:

```bash
python3 skye.py
```

Or install as a `systemd` user service (`~/.config/systemd/user/skye.service`):

```ini
[Unit]
Description=Skye - headless web-agent bridge
After=network-online.target
Wants=network-online.target

[Service]
ExecStart=/usr/bin/python3 %h/skye/skye.py
Restart=always
RestartSec=5

[Install]
WantedBy=default.target
```

Then enable and start it:

```bash
systemctl --user daemon-reload
systemctl --user enable --now skye.service
```

### 3. Expose Over HTTPS (Optional)

Route your Cloudflare Tunnel (`cloudflared tunnel --url http://127.0.0.1:9123`) or reverse proxy to `127.0.0.1:9123`, then set `public_url` in `config.json` to that URL. If `public_url` uses a `/bridge` subpath behind a reverse proxy, strip `/bridge` when proxying upstream or pass it directly; the web UI auto-detects `location.pathname.startsWith('/bridge')`.

---

## How to Use

### Connecting a Cloud / Browser AI Agent

1. Open the web UI (`http://127.0.0.1:9123` or your `public_url`) and log in with `password`.
2. Click **copy agent prompt** in the header — it copies a ready-to-paste instruction pointing the agent to `<BASE_URL>/llms.txt`:
   ```text
   You have access to my local machine via Skye at https://your-host.example/bridge
   Read https://your-host.example/bridge/llms.txt for the API spec, and authenticate with Authorization: Bearer <SKYE_TOKEN>.
   ```
3. Paste that prompt (with your token injected) into Codex Cloud, ChatGPT, Claude, Gemini, Qwen, or any HTTP-capable agent.

---

## HTTP API Reference

All endpoints except `/`, `/llms.txt` (`/agent.md`), `/api/health`, `/api/runners`, and `/api/login` require authentication (`Authorization: Bearer <TOKEN>`, `X-Skye-Token: <TOKEN>`, `X-Bridge-Token: <TOKEN>`, or authenticated session cookie + `X-Skye: 1`).

### Discovery
- `GET /api/health` — unauthenticated health check (`ok`, `running`, `public_url`, `runners`, `cwd_default`)
- `GET /api/runners` — unauthenticated list of active runners
- `GET /llms.txt` (or `/agent.md`) — plain-text agent instructions & endpoint overview
- `GET /api/info` — authenticated capabilities, limits, and endpoint map

### Run Commands Synchronously (`POST /api/exec`)
Best for commands taking under ~85 seconds. Waits inline and returns `200` with full output, or `202` with a `poll` URL if still running:

```bash
curl -sS -X POST http://127.0.0.1:9123/api/exec \
  -H "Authorization: Bearer $SKYE_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"runner":"shell","prompt":"git status -s","cwd":"~/tiramisu","timeout":60}'
```

Optional JSON fields: `stdin` (string), `strip_ansi` (boolean), `timeout` (seconds, up to `1800`, capped at `90` over `*.trycloudflare.com`).

### Run Long Jobs Asynchronously (`POST /api/run`, `GET /api/job/<id>`, `POST /api/stop/<id>`)

```bash
# 1. Start job -> {"id": "...", "poll": "/api/job/..."}
curl -sS -X POST http://127.0.0.1:9123/api/run \
  -H "Authorization: Bearer $SKYE_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"runner":"codex","prompt":"fix the failing unit test","cwd":"~/project"}'

# 2. Poll incremental output (advance offset using next_offset)
curl -sS -H "Authorization: Bearer $SKYE_TOKEN" \
  "http://127.0.0.1:9123/api/job/<JOB_ID>?offset=0"

# 3. Stop a running job
curl -sS -X POST -H "Authorization: Bearer $SKYE_TOKEN" \
  "http://127.0.0.1:9123/api/stop/<JOB_ID>"
```

Other job controls:
- `GET /api/jobs` — list the 25 most recent jobs
- `POST /api/clear` — remove finished jobs from memory

### File & Directory Access
- `GET /api/ls?path=~` — list up to 500 sorted entries (`name`, `type`, `size`)
- `GET /api/file?path=~/path/to/file` — read up to `max_file_bytes` as UTF-8 text (`truncated` flag when larger)
- `POST /api/file` — create/overwrite/append a text file:
  ```bash
  curl -sS -X POST http://127.0.0.1:9123/api/file \
    -H "Authorization: Bearer $SKYE_TOKEN" \
    -H "Content-Type: application/json" \
    -d '{"path":"~/notes.txt","content":"hello from skye\n","append":false}'
  ```

---

## Running Tests

With `skye.py` running against your local config:

```bash
python3 test_skye.py
```

All endpoints (`/api/health`, `/api/info`, `/llms.txt`, CORS origin enforcement, auth rejection, `/api/exec`, `stdin`, ANSI stripping, async `/api/run` polling & `/api/stop`, `/api/file`, `/api/ls`) are covered by the integration test suite.
