"""任务编排：解析 → 下载 → 分片 → 转写 → 总结，并把状态落盘。"""
from __future__ import annotations

import json
import re
import threading
import time
import traceback
import uuid
from datetime import datetime
from pathlib import Path

import asr
import config
import sources
import summarize

_JOBS: dict[str, dict] = {}
_CANCEL: dict[str, threading.Event] = {}
# 访问者自带的 Key：只存在内存，任务结束即丢，永不写盘
_CREDS: dict[str, dict] = {}
_LOCK = threading.RLock()
_LAST_SAVE: dict[str, float] = {}

STEP_LABELS = {
    "queued": "排队中",
    "resolve": "解析链接",
    "download": "下载音频",
    "prepare": "解码分片",
    "transcribe": "语音转写",
    "summarize": "提炼要点",
    "done": "完成",
    "error": "出错",
}


def now_iso() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _job_path(jid: str) -> Path:
    return config.JOBS_DIR / f"{jid}.json"


def _persist(job: dict, force: bool = False) -> None:
    jid = job["id"]
    last = _LAST_SAVE.get(jid, 0)
    if not force and time.time() - last < 0.7:
        return
    _LAST_SAVE[jid] = time.time()
    data = dict(job)
    data.pop("_cancel", None)
    try:
        tmp = _job_path(jid).with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        tmp.replace(_job_path(jid))
    except Exception:
        pass


def log(job: dict, msg: str, level: str = "info") -> None:
    job.setdefault("logs", []).append({"t": now_iso(), "level": level, "msg": msg})
    job["logs"] = job["logs"][-200:]
    job["message"] = msg


def _set(job: dict, step: str | None = None, progress: float | None = None, message: str | None = None) -> None:
    if step:
        job["step"] = step
        job["step_label"] = STEP_LABELS.get(step, step)
    if progress is not None:
        job["progress"] = round(max(0.0, min(1.0, progress)), 4)
    if message:
        job["message"] = message
    job["updated"] = time.time()
    _persist(job)


def create(source: dict, owner: str = "") -> dict:
    jid = uuid.uuid4().hex[:12]
    job = {
        "id": jid,
        "created": time.time(),
        "updated": time.time(),
        "created_text": now_iso(),
        "status": "queued",
        "step": "queued",
        "step_label": STEP_LABELS["queued"],
        "progress": 0.0,
        "message": "已创建任务",
        "logs": [],
        "source": source,
        "owner": owner,
        "episode": source.get("episode") or {},
        "segments": [],
        "summary": {},
        "markdown": "",
        "stats": {},
        "error": "",
        "audio_file": "",
    }
    with _LOCK:
        _JOBS[jid] = job
        _CANCEL[jid] = threading.Event()
    _persist(job, force=True)
    return job


def get(jid: str) -> dict | None:
    with _LOCK:
        if jid in _JOBS:
            return _JOBS[jid]
    path = _job_path(jid)
    if path.exists():
        try:
            job = json.loads(path.read_text(encoding="utf-8"))
            with _LOCK:
                _JOBS[jid] = job
                _CANCEL.setdefault(jid, threading.Event())
            return job
        except Exception:
            return None
    return None


def cancel(jid: str) -> bool:
    ev = _CANCEL.get(jid)
    if not ev:
        return False
    ev.set()
    job = get(jid)
    if job:
        log(job, "收到取消请求")
    return True


def _cancelled(jid: str) -> bool:
    ev = _CANCEL.get(jid)
    return bool(ev and ev.is_set())


def list_jobs(limit: int = 30, owner: str | None = None) -> list[dict]:
    items = []
    for path in sorted(config.JOBS_DIR.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True)[:limit]:
        try:
            job = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            continue
        # 按浏览器隔离：老任务没有 owner，第一次被访问时认领给当前浏览器
        job_owner = job.get("owner") or ""
        if owner:
            if not job_owner:
                job["owner"] = owner
                job_owner = owner
                try:
                    path.write_text(json.dumps(job, ensure_ascii=False), encoding="utf-8")
                except Exception:
                    pass
            elif job_owner != owner:
                continue
        ep = job.get("episode") or {}
        items.append(
            {
                "id": job.get("id"),
                "title": ep.get("title") or (job.get("source") or {}).get("name") or "未命名",
                "podcast": ep.get("podcast", ""),
                "cover": ep.get("cover", ""),
                "duration": ep.get("duration", 0),
                "status": job.get("status"),
                "created_text": job.get("created_text", ""),
                "progress": job.get("progress", 0),
                "tldr": (job.get("summary") or {}).get("tldr", ""),
            }
        )
    return items


def start(source: dict, creds: dict | None = None, owner: str = "") -> dict:
    job = create(source, owner)
    if creds:
        _CREDS[job["id"]] = creds
    thread = threading.Thread(target=_run, args=(job["id"],), daemon=True)
    thread.start()
    return job


def _safe_slug(text: str, fallback: str = "audio") -> str:
    text = re.sub(r"[\\/:*?\"<>|\r\n\t]+", "_", text or "").strip(" ._")
    return (text[:60] or fallback)


def _run(jid: str) -> None:
    job = get(jid)
    if not job:
        return
    cfg = config.with_creds(config.effective(config.load()), _CREDS.get(jid))
    job["status"] = "running"
    started = time.time()
    try:
        _step_resolve_and_download(job, cfg)
        _step_prepare(job, cfg)
        _step_transcribe(job, cfg)
        try:
            _step_summarize(job, cfg)
        except Exception as exc:  # 总结失败不该让整份逐字稿作废
            job["warning"] = f"要点总结没做完：{exc}"
            log(job, job["warning"], "warn")
        job["status"] = "done"
        job["stats"]["elapsed"] = round(time.time() - started, 1)
        _set(job, step="done", progress=1.0, message="已完成" if not job.get("warning") else "转写完成（总结未完成）")
    except RuntimeError as exc:
        if "已取消" in str(exc):
            job["status"] = "canceled"
            log(job, "任务已取消", "warn")
            _persist(job, force=True)
            return
        _fail(job, exc)
    except Exception as exc:  # noqa: BLE001
        _fail(job, exc, traceback.format_exc())
        return
    finally:
        _CREDS.pop(jid, None)  # 任务结束立刻丢弃访问者的 Key
    if job["status"] == "done":
        try:
            job["markdown"] = summarize.compose_markdown(
                job["episode"], job["summary"], job["segments"], include_transcript=True
            )
        except Exception:
            pass
        _persist(job, force=True)


def resummarize(jid: str, creds: dict | None = None) -> bool:
    """已经转写完成的旧任务，只补做总结，不重新下载和转写。"""
    job = get(jid)
    if not job or not job.get("segments"):
        return False
    if creds:
        _CREDS[jid] = creds

    def run() -> None:
        cfg = config.with_creds(config.effective(config.load()), _CREDS.get(jid))
        job["status"] = "running"
        job["warning"] = ""
        _set(job, step="summarize", progress=0.86, message="正在补做要点总结…")
        try:
            _step_summarize(job, cfg)
            job["markdown"] = summarize.compose_markdown(
                job["episode"], job["summary"], job["segments"], include_transcript=True
            )
            job["status"] = "done"
            _set(job, step="done", progress=1.0, message="已完成")
        except Exception as exc:  # noqa: BLE001
            job["warning"] = f"要点总结没做完：{exc}"
            job["status"] = "done"
            log(job, job["warning"], "warn")
            _set(job, step="done", progress=1.0, message="总结仍未完成")
        finally:
            _CREDS.pop(jid, None)
        _persist(job, force=True)

    threading.Thread(target=run, daemon=True).start()
    return True


def _fail(job: dict, exc: Exception, tb: str = "") -> None:
    job["status"] = "error"
    job["error"] = str(exc) or exc.__class__.__name__
    log(job, f"出错：{job['error']}", "error")
    if tb:
        job.setdefault("traceback", tb[-3000:])
    _set(job, step="error", message=job["error"])
    _persist(job, force=True)


def _step_resolve_and_download(job: dict, cfg: dict) -> None:
    jid = job["id"]
    src = job["source"]
    if src.get("type") == "file":
        path = Path(src["path"])
        job["episode"] = {
            "title": src.get("name") or path.stem,
            "podcast": "本地文件",
            "duration": 0,
            "audio_url": "",
            "page_url": "",
            "description": "",
            "shownotes": "",
            "cover": "",
            "pub_date": "",
        }
        job["audio_file"] = str(path)
        _set(job, step="resolve", progress=0.05, message="读取本地音频")
        log(job, f"使用本地文件：{path.name}")
        return

    _set(job, step="resolve", progress=0.01, message="正在解析单集链接…")
    info = src.get("episode") or sources.resolve(src.get("url", ""))
    job["episode"] = info
    log(job, f"已解析：{info['podcast']}｜{info['title']}")
    if info.get("duration"):
        log(job, f"音频时长约 {summarize.fmt_ts(info['duration'])}")

    dest = config.AUDIO_DIR / f"{_safe_slug(info.get('id') or jid)}.m4a"
    job["audio_file"] = str(dest)
    if dest.exists() and info.get("audio_size") and dest.stat().st_size == info["audio_size"]:
        log(job, "本地已缓存音频，跳过下载")
        _set(job, progress=0.24, message="使用已缓存的音频")
        return

    _set(job, step="download", progress=0.03, message="开始下载音频…")
    last_log = [0.0]

    def on_progress(frac: float, done: int, total: int, speed: float) -> None:
        _set(job, progress=0.03 + frac * 0.2, message=f"下载音频 {done/1e6:.1f}/{total/1e6:.1f} MB")
        if time.time() - last_log[0] > 15:
            last_log[0] = time.time()
            log(job, f"已下载 {done/1e6:.0f} MB（{speed/1e6:.1f} MB/s）")

    sources.download(
        info["audio_url"],
        dest,
        expected_size=info.get("audio_size") or 0,
        progress=on_progress,
        should_cancel=lambda: _cancelled(jid),
    )
    log(job, f"音频下载完成（{dest.stat().st_size/1e6:.1f} MB）")
    _set(job, progress=0.24, message="音频下载完成")


def _step_prepare(job: dict, cfg: dict) -> None:
    jid = job["id"]
    # 同一集的音频复用同一份解码结果，重跑时省掉 1 分钟左右的解码
    work = config.WORK_DIR / (job["episode"].get("id") or jid)
    _set(job, step="prepare", progress=0.25, message="正在解码并切分音频…")
    chunk_seconds = int(cfg["asr"]["cloud"].get("chunk_seconds") or 600)
    last = [0.0]

    def on_progress(frac: float) -> None:
        _set(job, progress=0.25 + frac * 0.08, message="正在解码音频…")
        if time.time() - last[0] > 20:
            last[0] = time.time()
            log(job, f"解码进度 {frac*100:.0f}%")

    chunks, duration = sources.prepare_chunks(
        Path(job["audio_file"]), work, chunk_seconds=chunk_seconds, progress=on_progress
    )
    job["chunks"] = chunks
    job["stats"]["duration"] = round(duration, 1)
    if not job["episode"].get("duration"):
        job["episode"]["duration"] = int(duration)
    log(job, f"切分为 {len(chunks)} 段（每段 ≤{chunk_seconds//60} 分钟）")
    _set(job, progress=0.33, message=f"已切分 {len(chunks)} 段")


def _step_transcribe(job: dict, cfg: dict) -> None:
    jid = job["id"]
    _set(job, step="transcribe", progress=0.34, message="正在转写…")
    mode = cfg["asr"].get("mode") or "auto"
    has_key = bool((cfg["asr"]["cloud"].get("api_key") or "").strip())
    will_cloud = mode == "cloud" or (mode == "auto" and has_key)
    log(job, "使用云端转写" if will_cloud else "使用本地 Whisper 模型转写")
    if not will_cloud:
        try:
            has_model = any(config.MODEL_DIR.iterdir())
        except Exception:
            has_model = False
        if not has_model:
            log(job, "首次使用需要下载语音模型（small 约 480MB），可能要等几分钟，进度看下面这条消息")
            _set(job, message="正在下载语音模型（约 480MB），请稍候…")

    def on_progress(frac: float, idx: int, total: int) -> None:
        _set(
            job,
            progress=0.34 + frac * 0.49,
            message=f"转写中 {idx}/{total} 段" if will_cloud else f"本地转写中…（第 {idx}/{total} 段）",
        )

    segments, used = asr.transcribe(
        job["chunks"], cfg, on_progress=on_progress, should_cancel=lambda: _cancelled(jid)
    )
    if not segments:
        raise RuntimeError("没有识别到有效语音内容。")
    job["segments"] = segments
    job["stats"]["asr_mode"] = used
    job["stats"]["asr_usage"] = asr.usage()
    job["stats"]["segment_count"] = len(segments)
    chars = sum(len(s["text"]) for s in segments)
    job["stats"]["chars"] = chars
    log(job, f"转写完成：{len(segments)} 句，约 {chars} 字")
    _set(job, progress=0.83, message="转写完成")


def _step_summarize(job: dict, cfg: dict) -> None:
    _set(job, step="summarize", progress=0.85, message="正在提炼要点…")
    llm_key = (cfg["llm"].get("api_key") or "").strip()
    if not llm_key:
        raise RuntimeError("还没有配置大模型 API Key，无法生成要点总结。请点右上角「设置」填写，或设置环境变量 PODNOTE_LLM_KEY。")

    def on_progress(frac: float) -> None:
        _set(job, progress=0.85 + frac * 0.14, message="正在提炼要点…")

    summary = summarize.summarize(job["episode"], job["segments"], cfg, on_progress=on_progress)
    job["summary"] = summary
    job.setdefault("stats", {})["tokens"] = summary.get("usage") or {}
    log(job, "要点提炼完成")
    _set(job, progress=0.99, message="整理笔记…")
