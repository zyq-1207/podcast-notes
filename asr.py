"""语音转写：OpenAI 兼容云端接口 + 本地 faster-whisper。"""
from __future__ import annotations

import importlib.util
import json
import os
import re
import ssl
import sys
import time
import urllib.error
import urllib.request
import uuid
import wave
from pathlib import Path

_CTX = ssl.create_default_context()
_MODEL_CACHE: dict[tuple[str, str], object] = {}
_VENDOR = Path(__file__).resolve().parent / "vendor"


def local_available() -> bool:
    """本地转写引擎是否就绪（不真正加载模型，只查依赖在不在）。"""
    if _VENDOR.is_dir() and str(_VENDOR) not in sys.path:
        sys.path.insert(0, str(_VENDOR))
    try:
        return importlib.util.find_spec("faster_whisper") is not None
    except Exception:
        return False


def reload_vendor() -> None:
    """装完依赖后让新装的包立刻可用。"""
    if _VENDOR.is_dir() and str(_VENDOR) not in sys.path:
        sys.path.insert(0, str(_VENDOR))
    _MODEL_CACHE.clear()

# 云端转写按音频时长计费，这里累计本次任务送出去的音频秒数
_ASR_USAGE = {"seconds": 0.0, "chunks": 0}


def reset_usage() -> None:
    _ASR_USAGE.update({"seconds": 0.0, "chunks": 0})


def usage() -> dict:
    return dict(_ASR_USAGE)


def _add_usage(payload: dict, fallback_seconds: float) -> None:
    secs = 0.0
    u = payload.get("usage") if isinstance(payload.get("usage"), dict) else {}
    for key in ("seconds", "duration", "audio_seconds"):
        try:
            if u.get(key) is not None:
                secs = float(u[key])
                break
        except Exception:
            pass
    if not secs:
        try:
            secs = float(payload.get("duration") or 0)
        except Exception:
            secs = 0.0
    _ASR_USAGE["seconds"] += secs or fallback_seconds
    _ASR_USAGE["chunks"] += 1


class ASRError(Exception):
    pass


# ------------------------------------------------------------------ 云端


def _multipart(fields: dict, file_field: str, file_path: Path, mime: str = "audio/mpeg"):
    boundary = "----podnote" + uuid.uuid4().hex
    lines: list[bytes] = []
    for name, value in fields.items():
        lines.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n'.encode())
        lines.append(str(value).encode("utf-8"))
        lines.append(b"\r\n")
    filename = file_path.name
    lines.append(
        f'--{boundary}\r\nContent-Disposition: form-data; name="{file_field}"; filename="{filename}"\r\n'
        f"Content-Type: {mime}\r\n\r\n".encode()
    )
    lines.append(file_path.read_bytes())
    lines.append(b"\r\n")
    lines.append(f"--{boundary}--\r\n".encode())
    body = b"".join(lines)
    return body, f"multipart/form-data; boundary={boundary}"


def _mime_for(path: Path) -> str:
    return {".mp3": "audio/mpeg", ".wav": "audio/wav", ".m4a": "audio/mp4", ".ogg": "audio/ogg"}.get(
        path.suffix.lower(), "application/octet-stream"
    )


def _sentences(text: str) -> list[str]:
    parts = re.split(r"(?<=[。！？!?；;])\s*|\n+", text)
    return [p.strip() for p in parts if p and p.strip()]


def _distribute(text: str, start: float, end: float) -> list[dict]:
    sents = _sentences(text)
    if not sents:
        return []
    if len(sents) == 1:
        return [{"start": start, "end": end, "text": sents[0]}]
    total = sum(len(s) for s in sents) or 1
    cursor = start
    out = []
    span = max(end - start, 0.1)
    for s in sents:
        share = span * len(s) / total
        out.append({"start": round(cursor, 2), "end": round(cursor + share, 2), "text": s})
        cursor += share
    return out


def _provider_message(exc) -> str:
    try:
        raw = exc.read().decode("utf-8", "ignore")
    except Exception:
        return ""
    try:
        obj = json.loads(raw)
    except Exception:
        return raw.strip()[:200]
    err = obj.get("error")
    if isinstance(err, dict):
        return str(err.get("message") or err.get("code") or "")[:300]
    if isinstance(err, str):
        return err[:300]
    return str(obj.get("message") or "")[:300]


def _cloud_chunk(path: Path, cfg: dict, fallback_seconds: float = 0.0) -> tuple[str, list[dict], float]:
    cloud = cfg["asr"]["cloud"]
    base = (cloud.get("base_url") or "").rstrip("/")
    if not base:
        raise ASRError("未配置云端转写地址。")
    url = base + "/audio/transcriptions"
    fields = {
        "model": cloud.get("model") or "whisper-1",
        "response_format": "verbose_json",
        "temperature": "0",
    }
    lang = (cloud.get("language") or "").strip()
    if lang and lang != "auto":
        fields["language"] = lang
    body, ctype = _multipart(fields, "file", path, _mime_for(path))
    req = urllib.request.Request(
        url,
        data=body,
        headers={"Authorization": f"Bearer {cloud.get('api_key','')}", "Content-Type": ctype},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=600, context=_CTX) as resp:
        raw = resp.read().decode("utf-8", "ignore")
    try:
        data = json.loads(raw)
    except Exception:
        return raw.strip(), [], 0.0
    _add_usage(data, fallback_seconds)
    text = (data.get("text") or "").strip()
    segments = []
    for seg in data.get("segments") or []:
        try:
            segments.append(
                {"start": float(seg.get("start", 0)), "end": float(seg.get("end", 0)), "text": (seg.get("text") or "").strip()}
            )
        except Exception:
            continue
    return text, segments, float(data.get("duration") or 0.0)


def transcribe_cloud(chunks: list[dict], cfg: dict, on_progress=None, should_cancel=None) -> list[dict]:
    if not (cfg["asr"]["cloud"].get("api_key") or "").strip():
        raise ASRError("没有配置云端转写 API Key。")
    out: list[dict] = []
    total = len(chunks)
    for i, chunk in enumerate(chunks):
        if should_cancel and should_cancel():
            raise RuntimeError("已取消")
        attempt = 0
        while True:
            try:
                text, segments, _dur = _cloud_chunk(
                    Path(chunk["path"]), cfg, fallback_seconds=float(chunk["end"]) - float(chunk["start"])
                )
                break
            except urllib.error.HTTPError as exc:
                detail = _provider_message(exc)
                if exc.code in (401, 403):
                    key = (cfg["asr"]["cloud"].get("api_key") or "").strip()
                    hint = "云端转写 Key 无效或没有权限。"
                    if exc.code == 401 and key and not key.startswith("sk-"):
                        hint += "（提示：你填的 Key 不是以 sk- 开头）"
                    raise ASRError(f"{hint}服务器返回：{detail}") from exc
                if exc.code == 413:
                    raise ASRError("音频分片过大，请在设置里调小“分片时长”。") from exc
                if exc.code in (429, 500, 502, 503, 504) and attempt < 4:
                    attempt += 1
                    time.sleep(min(2 ** attempt, 20))
                    continue
                raise ASRError(f"云端转写失败（HTTP {exc.code}）：{detail}") from exc
            except Exception as exc:  # noqa: BLE001
                if attempt < 4:
                    attempt += 1
                    time.sleep(min(2 ** attempt, 20))
                    continue
                raise ASRError(f"云端转写请求出错：{exc}") from exc

        start, end = chunk["start"], chunk["end"]
        if segments:
            for seg in segments:
                out.append(
                    {
                        "start": round(start + seg["start"], 2),
                        "end": round(start + min(seg["end"], end - start), 2),
                        "text": seg["text"],
                    }
                )
        elif text:
            out.extend(_distribute(text, start, end))
        if on_progress:
            on_progress((i + 1) / total, i + 1, total)
    return [s for s in out if s["text"]]


# ------------------------------------------------------------------ 本地


def _load_local_model(cfg: dict):
    local = cfg["asr"]["local"]
    size = local.get("model") or "small"
    compute = local.get("compute_type") or "int8"
    key = (size, compute)
    if key in _MODEL_CACHE:
        return _MODEL_CACHE[key]
    endpoint = (local.get("hf_endpoint") or "").strip()
    if endpoint:
        os.environ.setdefault("HF_ENDPOINT", endpoint)
        os.environ["HF_ENDPOINT"] = endpoint
    try:
        from faster_whisper import WhisperModel
    except Exception as exc:  # noqa: BLE001
        raise ASRError(
            "本地转写组件未安装。请双击运行 setup.bat 安装，或在设置里改用云端转写。"
        ) from exc
    from pathlib import Path as _P

    root = _P(__file__).resolve().parent / "data" / "models"
    root.mkdir(parents=True, exist_ok=True)
    model = WhisperModel(size, device="cpu", compute_type=compute, download_root=str(root))
    _MODEL_CACHE[key] = model
    return model


def _wav_to_array(path: str):
    """直接把 16k 单声道 wav 读成 float32 数组，绕开 PyAV 解码接口的版本差异。"""
    import numpy as np

    with wave.open(str(path), "rb") as wf:
        frames = wf.readframes(wf.getnframes())
    data = np.frombuffer(frames, dtype=np.int16).astype(np.float32) / 32768.0
    return data


def transcribe_local(chunks: list[dict], cfg: dict, on_progress=None, should_cancel=None) -> list[dict]:
    model = _load_local_model(cfg)
    local = cfg["asr"]["local"]
    lang = local.get("language") or "zh"
    out: list[dict] = []
    total = len(chunks)
    for i, chunk in enumerate(chunks):
        if should_cancel and should_cancel():
            raise RuntimeError("已取消")
        source = chunk.get("wav") or chunk["path"]
        try:
            audio = _wav_to_array(source)
        except Exception:
            audio = source
        kwargs = {
            "language": None if lang == "auto" else lang,
            "beam_size": 5,
            "vad_filter": bool(local.get("vad", True)),
            "condition_on_previous_text": False,
        }
        prompt = (local.get("initial_prompt") or "").strip()
        if prompt and lang in ("zh", "zh-cn", "cmn"):
            # 引导模型输出简体中文，避免出现繁体字形
            kwargs["initial_prompt"] = prompt
        segments, _info = model.transcribe(audio, **kwargs)
        offset = chunk["start"]
        for seg in segments:
            text = (seg.text or "").strip()
            if text:
                out.append({"start": round(offset + seg.start, 2), "end": round(offset + seg.end, 2), "text": text})
        if on_progress:
            on_progress((i + 1) / total, i + 1, total)
    return out


# ------------------------------------------------------------------ 调度


def transcribe(chunks: list[dict], cfg: dict, on_progress=None, should_cancel=None) -> tuple[list[dict], str]:
    reset_usage()
    mode = cfg["asr"].get("mode") or "auto"
    has_key = bool((cfg["asr"]["cloud"].get("api_key") or "").strip())
    if mode == "cloud" or (mode == "auto" and has_key):
        return transcribe_cloud(chunks, cfg, on_progress, should_cancel), "cloud"
    return transcribe_local(chunks, cfg, on_progress, should_cancel), "local"


def _silence_wav(path: Path, seconds: float = 1.2) -> None:
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(16000)
        wf.writeframes(b"\x00\x00" * int(16000 * seconds))


def test_cloud(cfg: dict) -> dict:
    if not (cfg["asr"]["cloud"].get("api_key") or "").strip():
        return {"ok": False, "message": "还没有配置云端转写 Key（不填也能用本地转写）。"}
    tmp = Path(__file__).resolve().parent / "data" / "work" / "_asr_test.wav"
    tmp.parent.mkdir(parents=True, exist_ok=True)
    _silence_wav(tmp)
    t0 = time.time()
    try:
        text, _seg, _d = _cloud_chunk(tmp, cfg)
        return {"ok": True, "message": f"连接成功（{time.time()-t0:.1f}s），返回示例长度 {len(text)} 字符。"}
    except urllib.error.HTTPError as exc:
        return {"ok": False, "message": f"HTTP {exc.code}：{_provider_message(exc)}"}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "message": str(exc)}
