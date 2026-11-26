#!/usr/bin/env python3
"""skye — universal web & cloud-agent bridge to local runners & files on this host.

Works with any cloud or website AI agent (Codex Cloud, ChatGPT, Gemini,
Qwen Code, Claude, etc.) as well as the built-in web UI.

Design rules:
  * stdlib only, one process, no websockets, no permanent streams
  * jobs are subprocesses with hard output caps and timeouts
  * HTTP/1.1 keep-alive with idle timeout for cloudflared compatibility
  * password / bearer / token auth, CORS for web-based agents, CSRF guard for cookies
"""
import base64
import json
import os
import re
import secrets
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

ROOT = os.path.dirname(os.path.abspath(__file__))
_CFG_PATH = os.environ.get("SKYE_CONFIG") or os.path.join(ROOT, "config.json")
with open(_CFG_PATH) as _f:
    CFG = json.load(_f)

BIND = CFG.get("bind", "127.0.0.1")
PORT = int(os.environ.get("SKYE_PORT", CFG.get("port", "9123")))
MAX_OUT = int(CFG.get("max_out_bytes", 256 * 1024))
MAX_FILE_READ = int(CFG.get("max_file_bytes", 512 * 1024))
MAX_JOBS = int(CFG.get("max_jobs", 4))
JOB_TIMEOUT = int(CFG.get("job_timeout", 30 * 60))
MAX_PROMPT = int(CFG.get("max_prompt_bytes", 64 * 1024))
MAX_BODY = max(512 * 1024, MAX_PROMPT * 2)
KEEP_JOBS = int(CFG.get("keep_jobs", 50))
STRIP_ANSI_DEFAULT = bool(CFG.get("strip_ansi", True))
PASSWORD = CFG["password"]
PUBLIC_URL = CFG.get("public_url", "").rstrip("/")
AGENT_CMD = CFG.get("agent_cmd")
CUSTOM_RUNNERS = dict(CFG.get("runners") or {})
# Canonical public origin (for CORS + base-URL display); computed once.
_PUBLIC_ORIGIN = None
try:
    _pu = urlparse(PUBLIC_URL)
    if _pu.scheme and _pu.netloc:
        _PUBLIC_ORIGIN = _pu.scheme + "://" + _pu.netloc
except Exception:
    _PUBLIC_ORIGIN = None

jobs = {}
jobs_lock = threading.Lock()
sessions = set()
login_fails = {}

ENV = os.environ.copy()
_EXTRA_PATHS = [
    os.path.expanduser("~/.local/bin"),
    os.path.expanduser("~/.npm-global/bin"),
    os.path.expanduser("~/.opencode/bin"),
    os.path.expanduser("~/.cargo/bin"),
    os.path.expanduser("~/go/bin"),
    "/usr/local/bin",
]
_cur_path = ENV.get("PATH", "/usr/bin:/bin")
_path_parts = [p for p in _EXTRA_PATHS if p not in _cur_path.split(":")]
ENV["PATH"] = ":".join(_path_parts + [_cur_path])
ENV["HOME"] = os.path.expanduser("~")
ENV.update({
    "TERM": "dumb",
    "NO_COLOR": "1",
    "FORCE_COLOR": "0",
    "CLICOLOR": "0",
    "CLICOLOR_FORCE": "0",
    "CI": "1",
    "DEBIAN_FRONTEND": "noninteractive",
    "GIT_PAGER": "cat",
    "PAGER": "cat",
    "GIT_TERMINAL_PROMPT": "0",
    "PYTHONUNBUFFERED": "1",
    "PYTHONIOENCODING": "utf-8",
    "NPM_CONFIG_COLOR": "false",
    "npm_config_progress": "false",
    "npm_config_audit": "false",
    "npm_config_fund": "false",
})

_RUNNERS = ["shell"]
for _cli in ("codex", "claude", "gemini", "hermes", "mochi"):
    if shutil.which(_cli, path=ENV["PATH"]):
        _RUNNERS.append(_cli)
if AGENT_CMD:
    _RUNNERS.append("agent")
for _extra in sorted(CUSTOM_RUNNERS):
    if _extra not in _RUNNERS:
        _RUNNERS.append(_extra)
RUNNERS = tuple(_RUNNERS)

_ANSI_RE = re.compile(
    rb"\x1b\[[0-9;?]*[ -/]*[@-~]"
    rb"|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)"
    rb"|\x1b[@-Z\\-_]"
)


def strip_ansi(buf):
    return _ANSI_RE.sub(b"", buf).replace(b"\r\n", b"\n")


def build_argv(runner, prompt):
    if runner == "codex":
        return [
            "codex", "exec", "--skip-git-repo-check",
            "-s", "workspace-write", prompt,
        ]
    if runner == "claude":
        return ["claude", "-p", "--dangerously-skip-permissions", prompt]
    if runner == "gemini":
        return ["gemini", "-p", prompt, "-y"]
    if runner == "hermes":
        return ["hermes", "-z", prompt]
    if runner == "mochi":
        return ["mochi", "-p", "--auto", prompt]
    if runner == "agent":
        if not AGENT_CMD:
            raise ValueError("agent runner is not configured")
        q = shlex.quote(prompt)
        return shlex.split(AGENT_CMD.format(prompt=q, prompt_quoted=q))
    if runner == "shell":
        return ["bash", "-lc", prompt]
    if runner in CUSTOM_RUNNERS:
        q = shlex.quote(prompt)
        return shlex.split(CUSTOM_RUNNERS[runner].format(prompt=q, prompt_quoted=q))
    raise ValueError("unknown runner: " + runner)


def resolve_path(p):
    if not p:
        return os.path.expanduser("~")
    expanded = os.path.expanduser(p)
    if not os.path.isabs(expanded):
        expanded = os.path.join(os.path.expanduser("~"), expanded)
    return os.path.realpath(expanded)


def resolve_cwd(cwd):
    p = resolve_path(cwd)
    if not os.path.isdir(p):
        raise ValueError("cwd is not a directory: " + str(cwd))
    return p


def kill_job(job):
    p = job["proc"]
    if p.poll() is None:
        try:
            os.killpg(os.getpgid(p.pid), signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            try:
                p.kill()
            except Exception:
                pass


def _finalize_text(raw, strip):
    data = strip_ansi(bytes(raw)) if strip else bytes(raw)
    if len(data) > MAX_OUT:
        return data[-MAX_OUT:], True
    return data, False


def reader(job, stdin_data=None):
    p = job["proc"]
    if stdin_data is not None and p.stdin is not None:
        def _write_stdin():
            try:
                p.stdin.write(stdin_data)
                p.stdin.flush()
            except Exception:
                pass
            finally:
                try:
                    p.stdin.close()
                except Exception:
                    pass
        threading.Thread(target=_write_stdin, daemon=True).start()

    raw = bytearray()
    try:
        fd = p.stdout.fileno()
        while True:
            chunk = os.read(fd, 4096)
            if not chunk:
                break
            raw.extend(chunk)
            if len(raw) > MAX_OUT * 2:
                del raw[: len(raw) - MAX_OUT]
                with jobs_lock:
                    job["truncated"] = True
            out_bytes, trunc = _finalize_text(raw, job["strip"])
            with jobs_lock:
                job["out"] = out_bytes
                if trunc:
                    job["truncated"] = True
    except Exception:
        pass
    finally:
        try:
            p.stdout.close()
        except Exception:
            pass
        rc = p.wait()
        out_bytes, trunc = _finalize_text(raw, job["strip"])
        with jobs_lock:
            job["rc"] = rc
            job["out"] = out_bytes
            if trunc:
                job["truncated"] = True
            if job["status"] == "running":
                job["status"] = "done" if rc == 0 else "error"
            job["ended"] = time.time()


def start_job(runner, prompt, cwd, strip=STRIP_ANSI_DEFAULT, stdin_text=None):
    argv = build_argv(runner, prompt)
    jid = secrets.token_hex(6)
    stdin_mode = subprocess.PIPE if stdin_text is not None else subprocess.DEVNULL
    proc = subprocess.Popen(
        argv,
        cwd=cwd,
        env=ENV,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        stdin=stdin_mode,
        start_new_session=True,
    )
    job = {
        "id": jid,
        "runner": runner,
        "prompt": prompt[:200],
        "cwd": cwd,
        "status": "running",
        "out": b"",
        "rc": None,
        "started": time.time(),
        "ended": None,
        "truncated": False,
        "strip": strip,
        "proc": proc,
        "error": None,
    }
    with jobs_lock:
        jobs[jid] = job
        if len(jobs) > KEEP_JOBS:
            for k in sorted(jobs, key=lambda k: jobs[k]["started"])[:-KEEP_JOBS]:
                if jobs[k]["status"] != "running":
                    del jobs[k]
    stdin_bytes = stdin_text.encode("utf-8") if isinstance(stdin_text, str) else None
    threading.Thread(target=reader, args=(job, stdin_bytes), daemon=True).start()
    return job


def reaper():
    while True:
        time.sleep(5)
        now = time.time()
        with jobs_lock:
            for j in list(jobs.values()):
                if j["status"] == "running" and now - j["started"] > JOB_TIMEOUT:
                    kill_job(j)
                    j["status"] = "error"
                    j["error"] = "timeout after %ds" % JOB_TIMEOUT


def tunnel_url():
    for name in (
        os.path.join(ROOT, "tunnel.log"),
        os.path.join(os.path.dirname(ROOT), "bridge", "tunnel.log"),
    ):
        try:
            with open(name, "rb") as f:
                f.seek(0, 2)
                size = f.tell()
                f.seek(max(0, size - 400000))
                txt = f.read().decode("utf-8", "replace")
            m = re.findall(r"https://[a-z0-9-]+\.trycloudflare\.com", txt)
            if m:
                return m[-1]
        except OSError:
            continue
    return None


def job_public(job, with_output=False, offset=0):
    d = {
        "id": job["id"],
        "runner": job["runner"],
        "prompt": job["prompt"],
        "cwd": job["cwd"],
        "status": job["status"],
        "rc": job["rc"],
        "started": job["started"],
        "ended": job["ended"],
        "truncated": job["truncated"],
        "error": job.get("error"),
    }
    if with_output:
        text = bytes(job["out"]).decode("utf-8", "replace")
        if offset > 0:
            d["output"] = text[offset:]
            d["offset"] = offset
            d["next_offset"] = len(text)
        else:
            d["output"] = text
            d["next_offset"] = len(text)
    return d


def render_llms_txt(base_url):
    runners_str = ", ".join(RUNNERS)
    return (
        "# Skye — Remote Host Agent Bridge\n\n"
        "Skye lets any cloud or browser AI agent run commands, local coding agents,\n"
        "and file operations on the user's machine over HTTPS.\n\n"
        "Base URL: " + base_url + "\n"
        "Available runners: " + runners_str + "\n"
        "Default cwd: " + os.path.expanduser("~") + "\n\n"
        "## Authentication\n"
        "Pass the Skye token on every API call using any of:\n"
        "  Authorization: Bearer <TOKEN>\n"
        "  X-Skye-Token: <TOKEN>\n"
        "  X-Bridge-Token: <TOKEN>\n\n"
        "## Synchronous Execution (best for commands < 85s)\n"
        "POST " + base_url + "/api/exec\n"
        "Content-Type: application/json\n"
        '{"runner": "shell", "prompt": "ls -la", "cwd": "~", "timeout": 60}\n\n'
        "Returns 200 {id, status, rc, runner, cwd, output} when finished, or\n"
        "202 {id, status: \"running\", poll: \"/api/job/<id>\"} if still running.\n"
        "Optional fields: \"stdin\" (string), \"strip_ansi\" (bool).\n\n"
        "## Asynchronous Execution (for long-running jobs > 85s)\n"
        "1. Start: POST " + base_url + "/api/run\n"
        '   {"runner": "shell", "prompt": "...", "cwd": "~"}\n'
        "   -> {\"id\": \"<job_id>\", \"poll\": \"/api/job/<job_id>\"}\n"
        "2. Poll:  GET " + base_url + "/api/job/<job_id>[?offset=0]\n"
        "   -> {id, status, rc, output, next_offset, truncated, error}\n"
        "3. Stop:  POST " + base_url + "/api/stop/<job_id>\n\n"
        "## Direct File & Directory Operations\n"
        "GET  " + base_url + "/api/ls?path=~\n"
        "GET  " + base_url + "/api/file?path=~/path/to/file\n"
        "POST " + base_url + '/api/file  {"path": "~/path/to/file", "content": "...", "append": false}\n\n'
        "## Discovery\n"
        "GET " + base_url + "/api/health   (unauthenticated)\n"
        "GET " + base_url + "/api/runners  (unauthenticated)\n"
        "GET " + base_url + "/api/info     (authenticated)\n"
        "GET " + base_url + "/api/jobs     (authenticated)\n"
    )


class Handler(BaseHTTPRequestHandler):
    server_version = "skye"
    protocol_version = "HTTP/1.1"
    timeout = 65

    def log_message(self, fmt, *args):
        pass

    def _cors_headers(self):
        # Only the configured public origin gets CORS; anything else gets no
        # Access-Control-Allow-Origin, so browsers block cross-origin reads.
        # (The web UI is same-origin and API clients don't use CORS.)
        origin = self.headers.get("Origin")
        if origin and origin == _PUBLIC_ORIGIN:
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header(
                "Access-Control-Allow-Headers",
                "Authorization, Content-Type, X-Skye, X-Skye-Token, X-Bridge, X-Bridge-Token",
            )
            self.send_header("Access-Control-Max-Age", "86400")

    def _send(self, code, body, ctype="application/json", cors=True):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Frame-Options", "DENY")
        if cors:
            self._cors_headers()
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _json(self, code, obj):
        self._send(code, json.dumps(obj))

    def _token_from_headers(self):
        auth = self.headers.get("Authorization", "")
        if auth.startswith("Bearer "):
            return auth[7:].strip()
        if auth.startswith("Basic "):
            try:
                raw = base64.b64decode(auth[6:].strip()).decode("utf-8", "replace")
                return raw.split(":", 1)[-1]
            except Exception:
                return ""
        for hdr in ("X-Skye-Token", "X-Bridge-Token"):
            val = self.headers.get(hdr)
            if val:
                return val.strip()
        return ""

    def _auth_mode(self):
        """Return 'token', 'cookie', or None."""
        tok = self._token_from_headers()
        if tok and secrets.compare_digest(tok, PASSWORD):
            return "token"
        c = self.headers.get("Cookie", "")
        m = re.search(r"(?:skye_s|bs)=([a-f0-9]+)", c)
        if m and m.group(1) in sessions:
            return "cookie"
        return None

    def _check_csrf(self):
        if self.headers.get("X-Skye") == "1" or self.headers.get("X-Bridge") == "1":
            return True
        self._json(403, {"error": "missing X-Skye or X-Bridge header"})
        return False

    def _body(self):
        try:
            n = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            n = 0
        if n <= 0 or n > MAX_BODY:
            return {}
        try:
            return json.loads(self.rfile.read(n).decode("utf-8", "replace"))
        except (json.JSONDecodeError, UnicodeDecodeError):
            return {}

    def _base_url(self):
        host = self.headers.get("Host", "")
        if host and not host.startswith("127.0.0.1") and not host.startswith("localhost"):
            if _PUBLIC_ORIGIN and host == urlparse(PUBLIC_URL).netloc:
                return PUBLIC_URL
            proto = "https" if host.endswith(".trycloudflare.com") else "http"
            return proto + "://" + host
        if PUBLIC_URL:
            return PUBLIC_URL
        tun = tunnel_url()
        if tun:
            return tun
        return "http://127.0.0.1:%d" % PORT

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Content-Length", "0")
        self._cors_headers()
        self.end_headers()

    def do_GET(self):
        parsed_url = urlparse(self.path)
        path = parsed_url.path
        qs = parse_qs(parsed_url.query)

        if path in ("/", "/index.html"):
            return self._send(200, PAGE, "text/html; charset=utf-8", cors=False)
        if path == "/favicon.ico":
            return self._send(204, b"", cors=False)
        if path in ("/llms.txt", "/agent.md"):
            return self._send(200, render_llms_txt(self._base_url()), "text/plain; charset=utf-8")

        if not path.startswith("/api/"):
            return self._json(404, {"error": "not found"})

        if path == "/api/health":
            with jobs_lock:
                running = sum(1 for j in jobs.values() if j["status"] == "running")
            return self._json(200, {
                "ok": True,
                "service": "skye",
                "running": running,
                "public_url": PUBLIC_URL,
                "tunnel": PUBLIC_URL or tunnel_url(),
                "runners": list(RUNNERS),
                "cwd_default": os.path.expanduser("~"),
            })

        if path == "/api/runners":
            return self._json(200, {"runners": list(RUNNERS)})

        if path == "/api/info":
            if not self._auth_mode():
                return self._json(401, {"error": "login or bearer token required"})
            base = self._base_url()
            return self._json(200, {
                "service": "skye",
                "base_url": base,
                "runners": list(RUNNERS),
                "cwd_default": os.path.expanduser("~"),
                "max_prompt_bytes": MAX_PROMPT,
                "max_out_bytes": MAX_OUT,
                "max_file_read_bytes": MAX_FILE_READ,
                "auth": [
                    "Authorization: Bearer <token>",
                    "X-Skye-Token: <token>",
                    "X-Bridge-Token: <token>",
                ],
                "endpoints": {
                    "exec_sync": "POST /api/exec",
                    "run_async": "POST /api/run",
                    "poll_job": "GET /api/job/<id>[?offset=0]",
                    "stop_job": "POST /api/stop/<id>",
                    "clear_jobs": "POST /api/clear",
                    "list_jobs": "GET /api/jobs",
                    "list_dir": "GET /api/ls?path=~",
                    "read_file": "GET /api/file?path=...",
                    "write_file": "POST /api/file",
                    "llms_txt": "GET /llms.txt",
                },
            })

        if not self._auth_mode():
            return self._json(401, {"error": "login or bearer token required"})

        if path == "/api/jobs":
            with jobs_lock:
                js = sorted(jobs.values(), key=lambda j: -j["started"])[:25]
                return self._json(200, {"jobs": [job_public(j) for j in js]})

        m = re.match(r"^/api/job/([a-f0-9]{12})$", path)
        if m:
            try:
                offset = max(0, int(qs.get("offset", ["0"])[0]))
            except ValueError:
                offset = 0
            with jobs_lock:
                job = jobs.get(m.group(1))
                if not job:
                    return self._json(404, {"error": "no such job"})
                return self._json(200, job_public(job, with_output=True, offset=offset))

        if path == "/api/ls":
            raw_p = qs.get("path", ["~"])[0]
            p = resolve_path(raw_p)
            if not os.path.isdir(p):
                return self._json(404, {"error": "not a directory: " + raw_p})
            try:
                entries = []
                for name in sorted(os.listdir(p))[:500]:
                    fp = os.path.join(p, name)
                    try:
                        st = os.lstat(fp)
                        kind = "dir" if os.path.isdir(fp) else ("link" if os.path.islink(fp) else "file")
                        entries.append({"name": name, "type": kind, "size": st.st_size})
                    except OSError:
                        entries.append({"name": name, "type": "unknown", "size": 0})
                return self._json(200, {"path": p, "entries": entries})
            except OSError as e:
                return self._json(400, {"error": str(e)})

        if path == "/api/file":
            raw_p = qs.get("path", [""])[0]
            if not raw_p:
                return self._json(400, {"error": "missing path query param"})
            p = resolve_path(raw_p)
            if not os.path.isfile(p):
                return self._json(404, {"error": "file not found: " + raw_p})
            try:
                size = os.path.getsize(p)
                with open(p, "rb") as f:
                    data = f.read(MAX_FILE_READ)
                truncated = size > MAX_FILE_READ
                return self._json(200, {
                    "path": p,
                    "size": size,
                    "truncated": truncated,
                    "content": data.decode("utf-8", "replace"),
                })
            except OSError as e:
                return self._json(400, {"error": str(e)})

        return self._json(404, {"error": "not found"})

    def _validate_run_body(self, body):
        runner = body.get("runner", "") or "shell"
        prompt = body.get("prompt", "")
        if runner not in RUNNERS:
            return None, (400, {"error": "runner must be one of: " + "|".join(RUNNERS)})
        if not isinstance(prompt, str) or not prompt.strip() or len(prompt.encode("utf-8")) > MAX_PROMPT:
            return None, (400, {"error": "empty or oversized prompt"})
        try:
            cwd = resolve_cwd(body.get("cwd", ""))
        except ValueError as e:
            return None, (400, {"error": str(e)})
        stdin_text = body.get("stdin")
        if stdin_text is not None and not isinstance(stdin_text, str):
            return None, (400, {"error": "stdin must be a string"})
        strip = bool(body.get("strip_ansi", STRIP_ANSI_DEFAULT))
        with jobs_lock:
            running = sum(1 for j in jobs.values() if j["status"] == "running")
            if running >= MAX_JOBS:
                return None, (429, {"error": "max %d concurrent jobs" % MAX_JOBS})
        return (runner, prompt, cwd, strip, stdin_text), None

    def do_POST(self):
        path = self.path.split("?", 1)[0]
        if path == "/api/login":
            if not self._check_csrf():
                return
            ip = self.client_address[0]
            now = time.time()
            fails = [t for t in login_fails.get(ip, []) if now - t < 60]
            if len(fails) >= 8:
                return self._json(429, {"error": "too many attempts, wait a minute"})
            body = self._body()
            if secrets.compare_digest(str(body.get("password", "")), PASSWORD):
                tok = secrets.token_hex(16)
                sessions.add(tok)
                login_fails.pop(ip, None)
                payload = b'{"ok":true}'
                self.send_response(200)
                self.send_header("Set-Cookie", "skye_s=%s; Path=/; HttpOnly; SameSite=Strict" % tok)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self._cors_headers()
                self.end_headers()
                self.wfile.write(payload)
                return
            fails.append(now)
            login_fails[ip] = fails
            return self._json(401, {"error": "wrong password"})

        auth_mode = self._auth_mode()
        if not auth_mode:
            return self._json(401, {"error": "login or bearer token required"})
        if auth_mode == "cookie" and not self._check_csrf():
            return

        if path == "/api/logout":
            c = self.headers.get("Cookie", "")
            m = re.search(r"(?:skye_s|bs)=([a-f0-9]+)", c)
            if m:
                sessions.discard(m.group(1))
            return self._json(200, {"ok": True})

        if path == "/api/clear":
            with jobs_lock:
                for k in [k for k, v in jobs.items() if v["status"] != "running"]:
                    del jobs[k]
            return self._json(200, {"ok": True})

        if path == "/api/file":
            body = self._body()
            raw_p = body.get("path", "")
            content = body.get("content")
            append = bool(body.get("append", False))
            if not raw_p or not isinstance(raw_p, str):
                return self._json(400, {"error": "missing path"})
            if not isinstance(content, str):
                return self._json(400, {"error": "content must be a string"})
            p = resolve_path(raw_p)
            try:
                parent = os.path.dirname(p)
                if parent:
                    os.makedirs(parent, exist_ok=True)
                data = content.encode("utf-8")
                mode = "ab" if append else "wb"
                with open(p, mode) as f:
                    f.write(data)
                return self._json(200, {"ok": True, "path": p, "bytes": len(data)})
            except OSError as e:
                return self._json(400, {"error": str(e)})

        if path == "/api/exec":
            body = self._body()
            parsed, err = self._validate_run_body(body)
            if err:
                return self._json(err[0], err[1])
            runner, prompt, cwd, strip, stdin_text = parsed
            job = start_job(runner, prompt, cwd, strip=strip, stdin_text=stdin_text)

            raw_timeout = body.get("timeout", 85)
            try:
                max_wait = max(1, min(int(float(raw_timeout)), 1800))
            except (TypeError, ValueError):
                max_wait = 85
            host = self.headers.get("Host", "")
            if host.endswith(".trycloudflare.com") and max_wait > 90:
                max_wait = 90

            deadline = time.time() + max_wait
            while time.time() < deadline:
                with jobs_lock:
                    status = job["status"]
                if status != "running":
                    break
                time.sleep(0.25)

            with jobs_lock:
                pub = job_public(job, with_output=True)
            if pub["status"] == "running":
                return self._json(202, {
                    "id": pub["id"],
                    "status": "running",
                    "poll": "/api/job/" + pub["id"],
                    "note": "still running; GET /api/job/%s to poll" % pub["id"],
                    "output": pub["output"],
                })
            return self._json(200, pub)

        if path == "/api/run":
            body = self._body()
            parsed, err = self._validate_run_body(body)
            if err:
                return self._json(err[0], err[1])
            runner, prompt, cwd, strip, stdin_text = parsed
            job = start_job(runner, prompt, cwd, strip=strip, stdin_text=stdin_text)
            return self._json(200, {"id": job["id"], "poll": "/api/job/" + job["id"]})

        m = re.match(r"^/api/stop/([a-f0-9]{12})$", path)
        if m:
            with jobs_lock:
                job = jobs.get(m.group(1))
                if not job:
                    return self._json(404, {"error": "no such job"})
                if job["status"] == "running":
                    kill_job(job)
                    return self._json(200, {"ok": True, "stopped": job["id"]})
                return self._json(409, {"error": "job not running"})

        return self._json(404, {"error": "not found"})


PAGE = r"""<!doctype html>
<html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>skye</title>
<style>
:root{--bg:#0d1117;--fg:#e6edf3;--dim:#8b949e;--acc:#3fb950;--err:#f85149;--card:#161b22;--bd:#30363d}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--fg);
font:14px/1.5 ui-monospace,Menlo,monospace;padding:16px;max-width:940px;margin:0 auto}
h1{font-size:18px;margin:0 0 12px;display:flex;align-items:center;gap:8px;flex-wrap:wrap}
h1 span{color:var(--dim);font-size:12px;font-weight:normal}
.card{background:var(--card);border:1px solid var(--bd);border-radius:8px;padding:12px;margin-bottom:12px}
textarea,input,select{width:100%;background:#0a0d12;color:var(--fg);border:1px solid var(--bd);
border-radius:6px;padding:8px;font:inherit;margin-bottom:8px}
textarea{min-height:90px;resize:vertical}
.row{display:flex;gap:8px;flex-wrap:wrap}.row>*{flex:1;min-width:140px}
button{background:#238636;color:#fff;border:0;border-radius:6px;padding:8px 14px;font:inherit;cursor:pointer}
button.sec{background:#21262d;border:1px solid var(--bd);color:var(--fg)}
button.stop{background:#b62324}button:disabled{opacity:.5;cursor:default}
#login{position:fixed;inset:0;background:rgba(0,0,0,.85);display:flex;align-items:center;justify-content:center;z-index:10}
#login .card{width:300px}
#bar{display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap;color:var(--dim);font-size:12px;margin-bottom:12px}
#bar a{color:var(--acc)}
.job{border:1px solid var(--bd);border-radius:8px;margin-bottom:10px;overflow:hidden}
.jh{display:flex;gap:8px;align-items:center;padding:8px 10px;background:#11161d;font-size:12px;flex-wrap:wrap}
.jp{color:var(--dim);font-size:11px;padding:4px 10px;background:#0d1117;border-bottom:1px solid #21262d;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.st{padding:1px 8px;border-radius:10px;font-size:11px}
.st.running{background:#1f3a1f;color:var(--acc)}.st.done{background:#1a2a3a;color:#58a6ff}
.st.error{background:#3a1a1a;color:var(--err)}
pre{margin:0;padding:10px;white-space:pre-wrap;word-break:break-word;max-height:340px;overflow:auto;font-size:12px}
</style></head><body>
<div id="login" style="display:none"><div class="card">
<h1>skye login</h1><input id="pw" type="password" placeholder="password">
<button onclick="login()">sign in</button><div id="lerr" style="color:var(--err);font-size:12px;margin-top:6px"></div>
</div></div>
<div id="bar"><span id="stat">…</span><span id="tun"></span></div>
<h1>skye <span>universal bridge · any cloud/web agent · codex · claude · gemini · hermes · shell</span>
<button class="sec" id="cpbtn" onclick="copyAgentPrompt()" style="margin-left:auto;font-size:12px;padding:4px 10px">copy agent prompt</button>
<button class="sec" onclick="clearFinished()" style="font-size:12px;padding:4px 10px">clear done</button>
<button class="sec" onclick="logout()" style="font-size:12px;padding:4px 10px">logout</button></h1>
<div class="card">
<div class="row"><select id="runner">
<option value="shell">shell</option></select>
<input id="cwd" placeholder="working dir (default ~)"></div>
<textarea id="prompt" placeholder="shell: 'df -h /'&#10;codex / claude / gemini / hermes: 'fix the failing test'"></textarea>
<button id="run" onclick="run()">run</button> <span id="rerr" style="color:var(--err)"></span>
</div>
<div id="jobs"></div>
<script>
const BASE=location.pathname.startsWith('/bridge')?'/bridge':'';
let poll=null,curTun='',cards={};
async function api(p,opt){const r=await fetch(BASE+p,Object.assign({headers:{'X-Skye':'1'},credentials:'same-origin'},opt||{}));if(r.status===401){showLogin();throw new Error('auth')}return r}
async function health(){try{const r=await fetch(BASE+'/api/health',{credentials:'same-origin'});if(!r.ok)return;const j=await r.json();
curTun=j.public_url||j.tunnel||location.origin;
document.getElementById('stat').textContent=j.running+' job(s) running';
document.getElementById('tun').innerHTML=curTun?'<a href="'+curTun+'" target="_blank">'+curTun+'</a>':'local only';
const jr=await api('/api/jobs');if(jr.ok){document.getElementById('login').style.display='none';clearInterval(poll);poll=null;syncJobs((await jr.json()).jobs)}}catch(e){}}
function showLogin(){document.getElementById('login').style.display='flex';if(!poll)poll=setInterval(health,3000)}
async function login(){const r=await fetch(BASE+'/api/login',{method:'POST',credentials:'same-origin',
headers:{'X-Skye':'1','Content-Type':'application/json'},
body:JSON.stringify({password:document.getElementById('pw').value})});
if(r.ok){document.getElementById('lerr').textContent='';health()}else
document.getElementById('lerr').textContent='wrong password'}
async function logout(){await api('/api/logout',{method:'POST'}).catch(()=>{});showLogin()}
async function clearFinished(){await api('/api/clear',{method:'POST'});loadJobs()}
async function copyAgentPrompt(){const url=curTun||location.origin;
const txt='You have access to my local machine via Skye at '+url+'\nRead '+url+'/llms.txt for the API spec, and authenticate with Authorization: Bearer <SKYE_TOKEN>.';
try{await navigator.clipboard.writeText(txt);const b=document.getElementById('cpbtn');b.textContent='copied!';setTimeout(()=>b.textContent='copy agent prompt',1500)}catch(e){prompt('Copy this prompt for your cloud agent:',txt)}}
async function run(){const b=document.getElementById('run');b.disabled=true;
document.getElementById('rerr').textContent='';
try{const r=await api('/api/run',{method:'POST',headers:{'X-Skye':'1','Content-Type':'application/json'},
body:JSON.stringify({runner:document.getElementById('runner').value,
prompt:document.getElementById('prompt').value,cwd:document.getElementById('cwd').value})});
const j=await r.json();if(!r.ok){document.getElementById('rerr').textContent=j.error||'error'}else{loadJobs()}}
catch(e){}b.disabled=false}
async function loadJobs(){try{const r=await api('/api/jobs');const j=await r.json();syncJobs(j.jobs)}catch(e){}}
function syncJobs(list){const el=document.getElementById('jobs');
const seen=new Set(list.map(j=>j.id));
for(const id of Object.keys(cards)){if(!seen.has(id)){cards[id].el.remove();delete cards[id]}}
for(let i=0;i<list.length;i++){const job=list[i];let c=cards[job.id];
if(!c){c=createCard(job);cards[job.id]=c;el.appendChild(c.el);refresh(c,job.id)}
else{updateHeader(c,job)}
if(el.children[i]!==c.el)el.insertBefore(c.el,el.children[i]||null)}}
function createCard(job){const d=document.createElement('div');d.className='job';
const h=document.createElement('div');h.className='jh';
const p=document.createElement('div');p.className='jp';p.textContent=job.prompt;
const pre=document.createElement('pre');pre.textContent='loading…';
d.appendChild(h);d.appendChild(p);d.appendChild(pre);
const c={el:d,h:h,pre:pre,polling:false};updateHeader(c,job);return c}
function updateHeader(c,job){const dur=job.ended?((job.ended-job.started).toFixed(1)+'s'):'';
c.h.innerHTML='<span class="st '+job.status+'">'+job.status+'</span>'+
'<b>'+job.runner+'</b><span style="color:var(--dim)">'+job.cwd+'</span>'+
'<span style="color:var(--dim);margin-left:auto">'+(dur?dur+' ':'')+(job.rc!=null?'rc='+job.rc:'')+'</span>';
if(job.status==='running'){const stop=document.createElement('button');stop.className='stop';stop.textContent='stop';
stop.style.padding='2px 10px';stop.onclick=async()=>{await api('/api/stop/'+job.id,{method:'POST'});loadJobs()};
c.h.appendChild(stop)}}
async function refresh(c,id){if(c.polling)return;c.polling=true;try{const r=await api('/api/job/'+id);const j=await r.json();
updateHeader(c,j);
let t=j.output||'';if(j.truncated)t='…(truncated to last 256 KB)…\n'+t;
if(j.error)t+='\n['+j.error+']';
const atBottom=c.pre.scrollHeight-c.pre.scrollTop-c.pre.clientHeight<40;
c.pre.textContent=t||'(no output yet)';
if(atBottom)c.pre.scrollTop=c.pre.scrollHeight;
c.polling=false;
if(j.status==='running')setTimeout(()=>refresh(c,id),1000);else health()}catch(e){c.polling=false}}
document.getElementById('pw').addEventListener('keydown',e=>{if(e.key==='Enter')login()});
health();setInterval(loadJobs,5000);
(async()=>{try{const r=await fetch(BASE+'/api/runners');const j=await r.json();
const sel=document.getElementById('runner');sel.innerHTML='';
for(const rn of j.runners){const o=document.createElement('option');o.value=rn;
o.textContent=rn==='codex'?'codex exec':rn;sel.appendChild(o)}}catch(e){}})();
</script></body></html>"""

if __name__ == "__main__":
    threading.Thread(target=reaper, daemon=True).start()
    srv = ThreadingHTTPServer((BIND, PORT), Handler)
    srv.daemon_threads = True
    print("skye listening on %s:%d" % (BIND, PORT), flush=True)
    srv.serve_forever()
