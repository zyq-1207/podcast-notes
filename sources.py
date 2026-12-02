"""小宇宙链接解析、音频下载与转码分片。"""
from __future__ import annotations

import json
import re
import ssl
import time
import urllib.error
import urllib.request
from pathlib import Path

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
_CTX = ssl.create_default_context()

_EID_RE = re.compile(r"[0-9a-f]{24}")
_URL_RE = re.compile(r"https?://[^\s<>\"'，。！？、）】]+")


class ResolveError(Exception):
    pass


def _http_open(url: str, headers: dict | None = None, timeout: int = 30):
    req = urllib.request.Request(url, headers={"User-Agent": UA, **(headers or {})})
    return urllib.request.urlopen(req, timeout=timeout, context=_CTX)


def extract_episode_id(raw: str) -> str | None:
    text = (raw or "").strip()
    if not text:
        return None
    m = re.search(r"/episode/([0-9a-zA-Z]+)", text)
    if m:
        return m.group(1)
    m = re.search(r"\b([0-9a-f]{24})\b", text)
    if m:
        return m.group(1)
    return None


def short_link_target(raw: str) -> str | None:
    """处理 xyzfm.link 短链，返回重定向后的真实地址。"""
    m = _URL_RE.search(raw or "")
    if not m:
        return None
    url = m.group(0)
    if "xyzfm.link" not in url:
        return None
    try:
        with _http_open(url, timeout=20) as resp:
            return resp.geturl()
    except Exception as exc:  # noqa: BLE001
        raise ResolveError(f"短链接解析失败：{exc}") from exc


def _strip_html(text: str) -> str:
    text = re.sub(r"(?is)<(script|style).*?</\1>", " ", text or "")
    text = re.sub(r"(?i)<br\s*/?>", "\n", text)
    text = re.sub(r"(?i)</p>", "\n", text)
    text = re.sub(r"<[^>]+>", "", text)
    text = (
        text.replace("&nbsp;", " ")
        .replace("&amp;", "&")
        .replace("&lt;", "<")
        .replace("&gt;", ">")
        .replace("&quot;", '"')
        .replace("&#39;", "'")
    )
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def fetch_episode(eid: str) -> dict:
    page_url = f"https://www.xiaoyuzhoufm.com/episode/{eid}"
    try:
        with _http_open(page_url) as resp:
            html = resp.read().decode("utf-8", "ignore")
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            raise ResolveError("没有找到这一集，链接可能已失效或不是公开单集。") from exc
        raise ResolveError(f"打开单集页面失败（HTTP {exc.code}）") from exc
    except Exception as exc:  # noqa: BLE001
        raise ResolveError(f"网络请求失败：{exc}") from exc

    episode = None
    m = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', html, re.S)
    if m:
        try:
            payload = json.loads(m.group(1))
            episode = payload.get("props", {}).get("pageProps", {}).get("episode")
        except Exception:
            episode = None

    if not episode:
        raise ResolveError("页面数据结构有变化，暂时无法解析这一集。")

    podcast = episode.get("podcast") or {}
    enclosure = episode.get("enclosure") or {}
    media = episode.get("media") or {}
    audio_url = enclosure.get("url") or (media.get("source") or {}).get("url") or ""
    if not audio_url:
        raise ResolveError("未能从页面中提取到音频地址。")

    cover = ""
    for cand in ((episode.get("image") or {}).get("picUrl"), (podcast.get("image") or {}).get("picUrl")):
        if cand:
            cover = cand
            break

    return {
        "id": episode.get("eid") or eid,
        "pid": episode.get("pid") or podcast.get("pid", ""),
        "title": (episode.get("title") or "").strip() or "未命名单集",
        "podcast": (podcast.get("title") or "").strip(),
        "author": (podcast.get("author") or "").strip(),
        "cover": cover,
        "duration": int(episode.get("duration") or 0),
        "pub_date": episode.get("pubDate") or "",
        "description": _strip_html(episode.get("description") or ""),
        "shownotes": _strip_html(episode.get("shownotes") or ""),
        "audio_url": audio_url,
        "audio_size": int(media.get("size") or 0),
        "pay_type": episode.get("payType") or "",
        "is_private": bool(episode.get("isPrivateMedia")),
        "page_url": page_url,
    }


def resolve(raw: str) -> dict:
    text = (raw or "").strip()
    if not text:
        raise ResolveError("请先粘贴小宇宙单集链接。")
    eid = extract_episode_id(text)
    if not eid:
        target = short_link_target(text)
        if target:
            eid = extract_episode_id(target)
    if not eid:
        raise ResolveError("没识别出单集 ID，请粘贴形如 https://www.xiaoyuzhoufm.com/episode/xxxx 的链接。")
    info = fetch_episode(eid)
    if info.get("is_private"):
        raise ResolveError("这一集是私密音频，无法直接下载转写。")
    return info


def download(url: str, dest: Path, expected_size: int = 0, progress=None, should_cancel=None) -> Path:
    """流式下载，支持断点续传与进度回调。"""
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_suffix(dest.suffix + ".part")
    have = part.stat().st_size if part.exists() else 0
    if expected_size and have == expected_size:
        part.replace(dest)
        return dest
    if dest.exists() and expected_size and dest.stat().st_size == expected_size:
        return dest

    headers = {"Accept": "*/*"}
    if have:
        headers["Range"] = f"bytes={have}-"
    with _http_open(url, headers=headers, timeout=60) as resp:
        total = int(resp.headers.get("content-length") or 0) + have
        mode = "ab" if have and resp.status == 206 else "wb"
        if mode == "wb":
            have = 0
        done = have
        t0 = time.time()
        with open(part, mode) as fh:
            while True:
                if should_cancel and should_cancel():
                    raise RuntimeError("已取消")
                chunk = resp.read(262144)
                if not chunk:
                    break
                fh.write(chunk)
                done += len(chunk)
                if progress and total:
                    speed = done / max(time.time() - t0, 0.001)
                    progress(min(done / total, 0.999), done, total, speed)
    if expected_size and part.stat().st_size != expected_size:
        raise RuntimeError("音频下载不完整，请重试。")
    part.replace(dest)
    return dest


# ---------------------------------------------------------------- 音频处理


def _resample_to_wav(src: Path, out_wav: Path, progress=None) -> float:
    import av

    container = av.open(str(src))
    stream = container.streams.audio[0]
    duration = float(container.duration or 0) / 1e6 if container.duration else 0.0
    resampler = av.AudioResampler(format="s16", layout="mono", rate=16000)
    written = 0
    with open(out_wav, "wb") as raw:
        import wave

        with wave.open(raw, "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(16000)
            for frame in container.decode(stream):
                for rf in resampler.resample(frame):
                    data = rf.to_ndarray().tobytes()
                    wf.writeframes(data)
                    written += rf.samples
                if progress and duration:
                    progress(min((frame.time or 0) / duration, 0.99))
            for rf in resampler.resample(None):
                wf.writeframes(rf.to_ndarray().tobytes())
                written += rf.samples
    container.close()
    return duration or written / 16000.0


def wav_duration(path: Path) -> float:
    import wave

    with wave.open(str(path), "rb") as wf:
        return wf.getnframes() / float(wf.getframerate() or 16000)


def _encode_mp3(wav_path: Path, mp3_path: Path, bitrate: int = 64000) -> bool:
    try:
        import av

        inp = av.open(str(wav_path))
        in_stream = inp.streams.audio[0]
        out = av.open(str(mp3_path), "w", format="mp3")
        out_stream = out.add_stream("libmp3lame", rate=16000)
        out_stream.bit_rate = bitrate
        out_stream.layout = "mono"
        pts = 0
        for frame in inp.decode(in_stream):
            frame.pts = pts
            pts += frame.samples
            for packet in out_stream.encode(frame):
                out.mux(packet)
        for packet in out_stream.encode(None):
            out.mux(packet)
        out.close()
        inp.close()
        return mp3_path.exists() and mp3_path.stat().st_size > 0
    except Exception:
        return False


def prepare_chunks(src: Path, work_dir: Path, chunk_seconds: int = 600, progress=None) -> tuple[list[dict], float]:
    """解码为 16k 单声道，再切成固定时长的小片（优先 mp3，失败退回 wav）。"""
    work_dir.mkdir(parents=True, exist_ok=True)
    wav_path = work_dir / "audio16k.wav"
    if not wav_path.exists() or wav_path.stat().st_size < 1000:
        duration = _resample_to_wav(src, wav_path, progress)
    else:
        duration = wav_duration(wav_path)

    import wave

    with wave.open(str(wav_path), "rb") as wf:
        rate = wf.getframerate()
        total_frames = wf.getnframes()
        per_chunk = int(chunk_seconds * rate)
        chunks: list[dict] = []
        index = 0
        start_frame = 0
        while start_frame < total_frames:
            frames = min(per_chunk, total_frames - start_frame)
            wf.setpos(start_frame)
            data = wf.readframes(frames)
            seg_start = start_frame / rate
            seg_end = (start_frame + frames) / rate
            base = work_dir / f"chunk_{index:03d}.wav"
            chunk_path = base
            if not base.exists():
                with wave.open(str(base), "wb") as out:
                    out.setnchannels(1)
                    out.setsampwidth(2)
                    out.setframerate(rate)
                    out.writeframes(data)
            mp3_path = base.with_suffix(".mp3")
            if not mp3_path.exists() or mp3_path.stat().st_size == 0:
                if _encode_mp3(base, mp3_path):
                    chunk_path = mp3_path
            else:
                chunk_path = mp3_path
            chunks.append(
                {
                    "index": index,
                    "path": str(chunk_path),
                    "wav": str(base),
                    "start": seg_start,
                    "end": seg_end,
                }
            )
            index += 1
            start_frame += frames
    return chunks, duration
