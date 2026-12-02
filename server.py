"""本地服务：静态页面 + JSON API + 带 Range 的音频播放。"""
from __future__ import annotations

import json
import mimetypes
import os
import re
import socket
import subprocess
import sys
import threading
import time
import traceback
import urllib.parse
import urllib.request
import webbrowser
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import asr
import config
import pipeline
import sources
import summarize

ROOT = Path(__file__).resolve().parent
VENDOR = ROOT / "vendor"
if VENDOR.is_dir() and str(VENDOR) not in sys.path:
    sys.path.insert(0, str(VENDOR))
APP_DIR = ROOT / "app"
MAX_UPLOAD = 400 * 1024 * 1024

MIME = {
    ".html": "text/html; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".ico": "image/x-icon",
    ".woff2": "font/woff2",
}


def _json_bytes(obj) -> bytes:
    return json.dumps(obj, ensure_ascii=False).encode("utf-8")


SETUP_LOG = config.DATA_DIR / "setup.log"
_SETUP = {"running": False, "ok": None, "error": "", "started": 0.0}
_SETUP_LOCK = threading.Lock()


def _capabilities(cfg: dict) -> dict:
    return {
        "local_asr": asr.local_available(),
        "cloud_asr": bool(config.secret(cfg, ("asr", "cloud", "api_key"))),
        "llm": bool(config.secret(cfg, ("llm", "api_key"))),
    }


def _install_engine() -> None:
    """后台安装本地转写引擎（faster-whisper），进度写进 setup.log。"""
    config.ensure_dirs()
    vendor = ROOT / "vendor"
    vendor.mkdir(parents=True, exist_ok=True)
    with _SETUP_LOCK:
        _SETUP.update({"running": True, "ok": None, "error": "", "started": time.time()})
    try:
        cmd = [sys.executable, "-m", "pip", "install", "--upgrade", "--no-warn-script-location",
               "--disable-pip-version-check", "--target", str(vendor), "faster-whisper"]
        with open(SETUP_LOG, "w", encoding="utf-8") as fh:
            fh.write("$ " + " ".join(cmd) + "\n")
            fh.flush()
            proc = subprocess.run(cmd, stdout=fh, stderr=subprocess.STDOUT, timeout=3600)
        ok = proc.returncode == 0
        if ok:
            asr.reload_vendor()
        with _SETUP_LOCK:
            _SETUP.update({"running": False, "ok": ok,
                           "error": "" if ok else f"pip 退出码 {proc.returncode}"})
    except Exception as exc:  # noqa: BLE001
        with _SETUP_LOCK:
            _SETUP.update({"running": False, "ok": False, "error": str(exc)})


def _setup_status() -> dict:
    tail = ""
    try:
        if SETUP_LOG.exists():
            lines = SETUP_LOG.read_text(encoding="utf-8", errors="replace").splitlines()
            tail = "\n".join(lines[-12:])
    except Exception:
        pass
    with _SETUP_LOCK:
        data = dict(_SETUP)
    data["tail"] = tail
    data["local_asr"] = asr.local_available()
    return data


def _creds_from(headers) -> dict:
    """访问者浏览器带来的 Key（BYOK）：只在内存里用，不落盘。"""

    def g(name: str) -> str:
        return (headers.get(name) or "").strip()

    return {
        "llm": {"key": g("X-PN-LLM-Key"), "base": g("X-PN-LLM-Base"), "model": g("X-PN-LLM-Model")},
        "asr": {
            "key": g("X-PN-ASR-Key"),
            "base": g("X-PN-ASR-Base"),
            "model": g("X-PN-ASR-Model"),
            "language": g("X-PN-ASR-Lang"),
        },
    }


_CODE_FILES = ("server.py", "pipeline.py", "asr.py", "sources.py", "summarize.py", "config.py")


def _build_id() -> str:
    """用代码文件的修改时间当版本号：本地文件变了，就说明跑着的后台是旧代码。"""
    base = Path(__file__).resolve().parent
    try:
        return str(int(max((base / f).stat().st_mtime for f in _CODE_FILES if (base / f).exists())))
    except Exception:
        return "0"


BUILD = _build_id()


def _running_jobs() -> int:
    return sum(1 for j in pipeline._JOBS.values() if j.get("status") in ("queued", "running"))  # noqa: SLF001


class Handler(BaseHTTPRequestHandler):
    server_version = "PodNotes/1.0"
    protocol_version = "HTTP/1.1"
    timeout = 300  # 单个连接最长占用时间，避免僵死连接拖住线程

    # ------------------------------------------------------------ 基础工具
    def log_message(self, fmt, *args):  # noqa: A003
        pass

    def _send(self, code: int, body: bytes, ctype: str = "application/json; charset=utf-8", extra=None):
        try:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)
        except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError):
            # 浏览器关掉网页或取消轮询时会走到这里，不当作错误
            self.close_connection = True

    def _json(self, obj, code: int = 200):
        self._send(code, _json_bytes(obj))

    def _error(self, msg: str, code: int = 400):
        self._json({"ok": False, "error": msg}, code)

    def _read_json(self) -> dict:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if not length:
            return {}
        try:
            return json.loads(self.rfile.read(length).decode("utf-8"))
        except Exception:
            return {}

    def _cid(self) -> str:
        """每个浏览器一个匿名 ID，用于隔离任务与历史。"""
        v = (self.headers.get("X-PN-Client") or "").strip()
        if v:
            return v[:64]
        q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        return (q.get("cid") or [""])[0].strip()[:64]

    def _owned_job(self, jid: str):
        job = pipeline.get(jid)
        if not job:
            return None
        cid = self._cid()
        owner = job.get("owner") or ""
        if not owner:  # 老任务：第一次访问时认领
            if cid:
                job["owner"] = cid
                pipeline._persist(job, force=True)  # noqa: SLF001
            return job
        return job if (cid and cid == owner) else None

    # ------------------------------------------------------------ 路由
    def do_GET(self):  # noqa: N802
        try:
            parsed = urllib.parse.urlparse(self.path)
            path = urllib.parse.unquote(parsed.path)
            query = urllib.parse.parse_qs(parsed.query)
            if path == "/api/config":
                cfg = config.load()
                view = config.public_view(cfg)
                view["capabilities"] = _capabilities(cfg)
                return self._json({"ok": True, "config": view})
            if path == "/api/setup/engine":
                return self._json({"ok": True, "setup": _setup_status()})
            if path == "/api/history":
                cid = self._cid()
                if not cid:
                    return self._json({"ok": True, "items": []})
                return self._json({"ok": True, "items": pipeline.list_jobs(owner=cid)})
            if path == "/api/health":
                return self._json({"ok": True, "version": "1.0", "build": BUILD, "running": _running_jobs()})
            m = re.fullmatch(r"/api/jobs/([0-9a-zA-Z]{4,32})", path)
            if m:
                job = self._owned_job(m.group(1))
                if not job:
                    return self._error("任务不存在", 404)
                return self._json({"ok": True, "job": _job_view(job)})
            m = re.fullmatch(r"/api/jobs/([0-9a-zA-Z]{4,32})/export", path)
            if m:
                return self._export(m.group(1), query)
            m = re.fullmatch(r"/media/([0-9a-zA-Z]{4,32})", path)
            if m:
                return self._media(m.group(1))
            return self._static(path)
        except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError):
            self.close_connection = True
        except Exception as exc:  # noqa: BLE001
            traceback.print_exc()
            self._error(f"服务器错误：{exc}", 500)

    def do_HEAD(self):  # noqa: N802
        self.do_GET()

    def do_POST(self):  # noqa: N802
        try:
            parsed = urllib.parse.urlparse(self.path)
            path = urllib.parse.unquote(parsed.path)
            if path == "/api/config":
                return self._save_config(self._read_json())
            if path == "/api/resolve":
                body = self._read_json()
                info = sources.resolve(body.get("url", ""))
                return self._json({"ok": True, "episode": info})
            if path == "/api/jobs":
                return self._create_job()
            m = re.fullmatch(r"/api/jobs/([0-9a-zA-Z]{4,32})/cancel", path)
            if m:
                if not self._owned_job(m.group(1)):
                    return self._error("任务不存在", 404)
                ok = pipeline.cancel(m.group(1))
                return self._json({"ok": ok})
            m = re.fullmatch(r"/api/jobs/([0-9a-zA-Z]{4,32})/resummarize", path)
            if m:
                if not self._owned_job(m.group(1)):
                    return self._error("任务不存在", 404)
                if not pipeline.resummarize(m.group(1), _creds_from(self.headers)):
                    return self._error("任务不存在或还没有逐字稿", 400)
                return self._json({"ok": True})
            if path == "/api/setup/engine":
                with _SETUP_LOCK:
                    busy = _SETUP["running"]
                if not busy:
                    threading.Thread(target=_install_engine, daemon=True).start()
                return self._json({"ok": True, "setup": _setup_status()})
            if path == "/api/test/asr":
                cfg = config.with_creds(config.preview({}), _creds_from(self.headers))
                return self._json(asr.test_cloud(cfg))
            if path == "/api/test/llm":
                cfg = config.with_creds(config.preview({}), _creds_from(self.headers))
                return self._json(summarize.test_llm(cfg))
            return self._error("接口不存在", 404)
        except sources.ResolveError as exc:
            self._error(str(exc), 400)
        except asr.ASRError as exc:
            self._error(str(exc), 400)
        except Exception as exc:  # noqa: BLE001
            traceback.print_exc()
            self._error(f"服务器错误：{exc}", 500)

    def do_DELETE(self):  # noqa: N802
        try:
            m = re.fullmatch(r"/api/jobs/([0-9a-zA-Z]{4,32})", urllib.parse.urlparse(self.path).path)
            if not m:
                return self._error("接口不存在", 404)
            jid = m.group(1)
            job = self._owned_job(jid)
            if not job:
                return self._error("任务不存在", 404)
            path = config.JOBS_DIR / f"{jid}.json"
            if path.exists():
                path.unlink()
            pipeline._JOBS.pop(jid, None)  # noqa: SLF001
            if job and job.get("audio_file") and Path(job["audio_file"]).exists() and not job.get("episode", {}).get("id"):
                try:
                    Path(job["audio_file"]).unlink()
                except Exception:
                    pass
            return self._json({"ok": True})
        except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError):
            self.close_connection = True
        except Exception as exc:  # noqa: BLE001
            traceback.print_exc()
            self._error(f"服务器错误：{exc}", 500)

    # ------------------------------------------------------------ 具体处理
    def _save_config(self, patch: dict):
        clean = json.loads(json.dumps(patch))
        for holder, key in ((clean.get("asr", {}).get("cloud", {}), "api_key"), (clean.get("llm", {}), "api_key")):
            if isinstance(holder, dict) and isinstance(holder.get(key), str) and holder[key].startswith("****"):
                holder.pop(key, None)
        cfg = config.update(clean)
        return self._json({"ok": True, "config": config.public_view(cfg)})

    def _create_job(self):
        ctype = (self.headers.get("Content-Type") or "").lower()
        if ctype.startswith("multipart/form-data"):
            fields, files = self._parse_multipart()
            if "file" not in files:
                return self._error("没有收到音频文件")
            name, tmp_path = files["file"]
            suffix = Path(name).suffix.lower() or ".m4a"
            jid_dir = config.AUDIO_DIR
            jid_dir.mkdir(parents=True, exist_ok=True)
            target = jid_dir / f"upload_{pipeline.now_iso().replace('-', '').replace(':', '').replace(' ', '_')}{suffix}"
            os.replace(tmp_path, target)
            job = pipeline.start({"type": "file", "path": str(target), "name": name}, _creds_from(self.headers), self._cid())
            return self._json({"ok": True, "id": job["id"]})
        body = self._read_json()
        url = (body.get("url") or "").strip()
        if not url:
            return self._error("请粘贴小宇宙单集链接")
        # 没有可用的转写引擎时提前拦下，别让用户白等
        cfg = config.effective(config.load())
        caps = _capabilities(cfg)
        if not caps["local_asr"] and not caps["cloud_asr"]:
            return self._error(
                "还没有可用的转写引擎。请在首页点「一键安装本地引擎」，或在设置里填一个云端转写 Key。", 400)
        # 先同步解析一次：链接无效时立刻报错，不留下一个必然失败的任务
        info = sources.resolve(url)
        job = pipeline.start({"type": "url", "url": url, "episode": info}, _creds_from(self.headers), self._cid())
        return self._json({"ok": True, "id": job["id"], "episode": info})

    def _parse_multipart(self):
        length = int(self.headers.get("Content-Length") or 0)
        if length > MAX_UPLOAD:
            raise ValueError("文件太大（上限 400MB）")
        ctype = self.headers.get("Content-Type") or ""
        m = re.search(r"boundary=(?:\"([^\"]+)\"|([^;]+))", ctype)
        if not m:
            raise ValueError("上传格式无法识别")
        boundary = (m.group(1) or m.group(2)).strip().encode()
        body = self.rfile.read(length)
        fields: dict[str, str] = {}
        files: dict[str, tuple[str, Path]] = {}
        tmpdir = config.WORK_DIR / "_uploads"
        tmpdir.mkdir(parents=True, exist_ok=True)
        for part in body.split(b"--" + boundary)[1:]:
            if part.startswith(b"--"):
                break
            part = part[2:] if part.startswith(b"\r\n") else part
            head, _, data = part.partition(b"\r\n\r\n")
            if data.endswith(b"\r\n"):
                data = data[:-2]
            head_text = head.decode("utf-8", "ignore")
            name_m = re.search(r'name="([^"]*)"', head_text)
            file_m = re.search(r'filename="([^"]*)"', head_text)
            if not name_m:
                continue
            field = name_m.group(1)
            if file_m:
                fname = Path(file_m.group(1)).name
                tmp = tmpdir / f"up_{os.urandom(6).hex()}{Path(fname).suffix}"
                tmp.write_bytes(data)
                files[field] = (fname, tmp)
            else:
                fields[field] = data.decode("utf-8", "ignore")
        return fields, files

    def _export(self, jid: str, query: dict):
        job = self._owned_job(jid)
        if not job:
            return self._error("任务不存在", 404)
        fmt = (query.get("format") or ["md"])[0]
        with_ts = (query.get("transcript") or ["1"])[0] not in ("0", "false")
        md = job.get("markdown") or ""
        if not md:
            md = summarize.compose_markdown(
                job.get("episode") or {}, job.get("summary") or {}, job.get("segments") or [], with_ts
            )
        if fmt == "txt":
            body = summarize.plain_transcript(job.get("segments") or [], with_ts)
            ext, ctype = "txt", "text/plain; charset=utf-8"
        else:
            body, ext, ctype = md, "md", "text/markdown; charset=utf-8"
        title = (job.get("episode") or {}).get("title") or "podcast-notes"
        safe = re.sub(r"[\\/:*?\"<>|\r\n]+", "_", title)[:60]
        return self._send(
            200,
            body.encode("utf-8"),
            ctype,
            {"Content-Disposition": f"attachment; filename*=UTF-8''{urllib.parse.quote(safe)}.{ext}"},
        )

    def _media(self, jid: str):
        job = self._owned_job(jid)
        if not job or not job.get("audio_file"):
            return self._error("没有可播放的音频", 404)
        path = Path(job["audio_file"])
        if not path.exists():
            return self._error("音频文件已被清理", 404)
        size = path.stat().st_size
        ctype = mimetypes.guess_type(str(path))[0] or "audio/mp4"
        range_header = self.headers.get("Range")
        start, end = 0, size - 1
        code = 200
        if range_header:
            m = re.match(r"bytes=(\d*)-(\d*)", range_header)
            if m:
                if m.group(1):
                    start = int(m.group(1))
                if m.group(2):
                    end = min(int(m.group(2)), size - 1)
                if start >= size or start > end:
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{size}")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                code = 206
        length = end - start + 1
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(length))
        if code == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.end_headers()
        try:
            with open(path, "rb") as fh:
                fh.seek(start)
                left = length
                while left > 0:
                    buf = fh.read(min(262144, left))
                    if not buf:
                        break
                    self.wfile.write(buf)
                    left -= len(buf)
        except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError):
            self.close_connection = True

    def _static(self, path: str):
        if path in ("/", ""):
            path = "/index.html"
        if path.startswith("/static/"):
            path = path[len("/static"):]
        target = (APP_DIR / path.lstrip("/")).resolve()
        if not str(target).startswith(str(APP_DIR.resolve())) or not target.exists() or target.is_dir():
            return self._send(404, b"Not Found", "text/plain; charset=utf-8")
        ctype = MIME.get(target.suffix.lower()) or mimetypes.guess_type(str(target))[0] or "application/octet-stream"
        self._send(200, target.read_bytes(), ctype)


def _job_view(job: dict) -> dict:
    """裁剪给前端的任务视图：转写完成后才回传逐字稿，避免轮询时反复传大 JSON。"""
    done = job.get("status") == "done"
    return {
        "id": job.get("id"),
        "status": job.get("status"),
        "step": job.get("step"),
        "step_label": job.get("step_label"),
        "progress": job.get("progress", 0),
        "message": job.get("message", ""),
        "error": job.get("error", ""),
        "warning": job.get("warning", ""),
        "logs": (job.get("logs") or [])[-30:],
        "episode": job.get("episode") or {},
        "segments": (job.get("segments") or []) if done else [],
        "summary": job.get("summary") or {},
        "stats": job.get("stats") or {},
        "created_text": job.get("created_text", ""),
        "created": job.get("created") or 0,
        "audio_url": f"/media/{job.get('id')}" if job.get("audio_file") else "",
    }


def _free_port(host: str, start: int) -> int:
    for port in range(start, start + 30):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                s.bind((host, port))
                return port
            except OSError:
                continue
    raise RuntimeError("找不到可用端口")


class QuietServer(ThreadingHTTPServer):
    """浏览器关页面/取消轮询时的连接重置不该刷一屏 traceback。"""

    daemon_threads = True

    def handle_error(self, request, client_address):
        exc = sys.exc_info()[1]
        if isinstance(exc, (ConnectionResetError, ConnectionAbortedError, BrokenPipeError, TimeoutError)):
            return
        super().handle_error(request, client_address)


def _reconcile_jobs() -> None:
    """上次非正常退出时遗留的 running/queued 任务，启动时标记为中断。"""
    for path in config.JOBS_DIR.glob("*.json"):
        try:
            job = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            continue
        if job.get("status") in ("running", "queued"):
            job["status"] = "error"
            job["error"] = "上次运行被中断（服务已重启），请重新发起任务。"
            job["message"] = job["error"]
            job["step_label"] = "已中断"
            try:
                path.write_text(json.dumps(job, ensure_ascii=False), encoding="utf-8")
            except Exception:
                pass


def _pid_file() -> Path:
    return config.DATA_DIR / "server.pid"


def _write_pid() -> None:
    try:
        _pid_file().write_text(str(os.getpid()), encoding="ascii")
    except Exception:
        pass


def _clear_pid() -> None:
    try:
        if _pid_file().exists() and _pid_file().read_text(encoding="ascii").strip() == str(os.getpid()):
            _pid_file().unlink()
    except Exception:
        pass


def _probe(host: str, port: int) -> bool:
    try:
        with urllib.request.urlopen(f"http://{host}:{port}/api/health", timeout=2.5) as r:
            return bool(json.loads(r.read().decode()).get("ok"))
    except Exception:
        return False


def _ensure_std_streams() -> None:
    """pythonw 启动时 stdout/stderr 是 None，print 会直接崩，这里兜底到日志文件。"""
    if sys.stdout is not None and sys.stderr is not None:
        return
    log = config.DATA_DIR / "server.out"
    log.parent.mkdir(parents=True, exist_ok=True)
    if sys.stdout is None:
        sys.stdout = open(log, "a", encoding="utf-8", buffering=1)
    if sys.stderr is None:
        sys.stderr = open(log, "a", encoding="utf-8", buffering=1)


def _setup_crash_log() -> None:
    """把未捕获异常和致命错误写进 data/server.log，崩了也能查原因。"""
    log_path = config.DATA_DIR / "server.log"

    def write(text: str) -> None:
        try:
            with open(log_path, "a", encoding="utf-8") as f:
                f.write(text)
        except Exception:
            pass

    write(f"\n===== {datetime.now():%Y-%m-%d %H:%M:%S} 启动 =====\n")

    def hook(exc_type, exc, tb):
        stamp = f"[{datetime.now():%Y-%m-%d %H:%M:%S}]"
        write(f"{stamp} 未捕获异常 {exc_type.__name__}: {exc}\n" + "".join(traceback.format_exception(exc_type, exc, tb)))

    sys.excepthook = hook
    threading.excepthook = lambda args: hook(args.exc_type, args.exc_value, args.exc_traceback)
    try:
        import faulthandler

        _fh = open(log_path, "a", encoding="utf-8")
        faulthandler.enable(file=_fh, all_threads=True)
    except Exception:
        pass


def _existing_instance(host: str, port: int) -> str | None:
    try:
        with urllib.request.urlopen(f"http://{host}:{port}/api/health", timeout=1.5) as r:
            if json.loads(r.read().decode()).get("ok"):
                return f"http://{host}:{port}/"
    except Exception:
        return None
    return None


def main() -> None:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    config.ensure_dirs()
    _ensure_std_streams()
    _setup_crash_log()
    _reconcile_jobs()
    cfg = config.load()
    host = cfg["server"].get("host") or "127.0.0.1"
    preferred = int(cfg["server"].get("port") or 8765)
    running = _existing_instance(host, preferred)
    if running:
        print("=" * 56)
        print(f"  已经有一个实例在运行：{running}")
        print("  不用重复启动，直接用它就好。")
        print("=" * 56)
        webbrowser.open(running)
        return
    port = _free_port(host, preferred)
    httpd = QuietServer((host, port), Handler)
    httpd.daemon_threads = True
    _write_pid()
    url = f"http://{host}:{port}/"
    try:
        (config.DATA_DIR / "server.url").write_text(url, encoding="utf-8")
    except Exception:
        pass
    print("=" * 56)
    print("  播客笔记 · 语音转文字与要点提炼")
    print(f"  已启动：{url}")
    if os.environ.get("PODNOTE_DAEMON") == "1":
        print("  正在后台运行，要停止请双击 stop.bat")
    else:
        print("  关闭这个窗口即可停止服务")
    print("=" * 56)
    if cfg["server"].get("auto_open", True) and not os.environ.get("PODNOTE_NO_OPEN"):
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止。")
    finally:
        httpd.server_close()
        _clear_pid()


def _pid_on_port(port: int) -> int | None:
    """pid 文件丢了也能找到占着端口的进程。"""
    import subprocess

    try:
        if os.name == "nt":
            out = subprocess.run(
                ["netstat", "-ano", "-p", "TCP"], capture_output=True, text=True, timeout=6
            ).stdout
            for line in out.splitlines():
                if f":{port}" in line and "LISTENING" in line.upper():
                    return int(line.split()[-1])
        else:
            out = subprocess.run(["lsof", "-ti", f"tcp:{port}"], capture_output=True, text=True, timeout=6).stdout
            first = out.strip().splitlines()
            if first:
                return int(first[0])
    except Exception:
        return None
    return None


def _stop_instance(port: int) -> bool:
    killed = False
    try:
        if _pid_file().exists():
            os.kill(int(_pid_file().read_text(encoding="ascii").strip()), 9)
            killed = True
    except Exception:
        pass
    if not killed:
        pid = _pid_on_port(port)
        if pid:
            try:
                os.kill(pid, 9)
                killed = True
            except Exception:
                pass
    if killed:
        time.sleep(1.0)
    try:
        _pid_file().unlink(missing_ok=True)
    except Exception:
        pass
    return killed


def _cli() -> None:
    args = sys.argv[1:]
    if "--ensure" in args:
        cfg = config.load()
        host = cfg["server"].get("host") or "127.0.0.1"
        port = int(cfg["server"].get("port") or 8765)
        try:
            with urllib.request.urlopen(f"http://{host}:{port}/api/health", timeout=2.5) as r:
                info = json.loads(r.read().decode())
        except Exception:
            raise SystemExit(1)  # 没有实例在跑，需要启动
        if info.get("build") == BUILD:
            raise SystemExit(0)  # 已经是最新代码，直接打开页面
        if int(info.get("running") or 0) > 0:
            raise SystemExit(0)  # 有任务在跑，先别打断
        _stop_instance(port)  # 旧代码且空闲：停掉，让 start.bat 用新代码重新拉起
        raise SystemExit(1)
    if "--url" in args:
        url_file = config.DATA_DIR / "server.url"
        if url_file.exists():
            print(url_file.read_text(encoding="utf-8").strip())
            raise SystemExit(0)
        raise SystemExit(1)
    if "--probe" in args:
        cfg = config.load()
        host = cfg["server"].get("host") or "127.0.0.1"
        port = int(cfg["server"].get("port") or 8765)
        raise SystemExit(0 if _probe(host, port) else 1)
    if "--stop" in args:
        if not _pid_file().exists():
            print("没有找到运行中的实例（没有 server.pid）")
            raise SystemExit(1)
        try:
            pid = int(_pid_file().read_text(encoding="ascii").strip())
            os.kill(pid, 9)
            time.sleep(0.6)
            _pid_file().unlink(missing_ok=True)
            print(f"已停止（PID {pid}）")
            raise SystemExit(0)
        except ProcessLookupError:
            _pid_file().unlink(missing_ok=True)
            print("进程已不存在，已清理记录")
            raise SystemExit(0)
        except Exception as exc:  # noqa: BLE001
            print(f"停止失败：{exc}")
            raise SystemExit(1)
    main()


if __name__ == "__main__":
    _cli()
