"""配置管理：读写 config.json，支持环境变量覆盖密钥。"""
from __future__ import annotations

import copy
import json
import os
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DATA_DIR = ROOT / "data"
JOBS_DIR = DATA_DIR / "jobs"
AUDIO_DIR = DATA_DIR / "audio"
WORK_DIR = DATA_DIR / "work"
MODEL_DIR = DATA_DIR / "models"
CONFIG_PATH = ROOT / "config.json"

DEFAULTS = {
    "asr": {
        "mode": "auto",  # auto | cloud | local
        "cloud": {
            "base_url": "https://api.siliconflow.cn/v1",
            "api_key": "",
            "model": "FunAudioLLM/SenseVoiceSmall",
            "language": "zh",
            "chunk_seconds": 600,
        },
        "local": {
            "model": "small",
            "language": "zh",
            "compute_type": "int8",
            "hf_endpoint": "https://hf-mirror.com",
            "vad": True,
            "initial_prompt": "这是一段普通话播客，请用简体中文转写。",
        },
    },
    "llm": {
        "base_url": "https://api.deepseek.com/v1",
        "api_key": "",
        "model": "deepseek-chat",
        "temperature": 0.3,
        "max_input_chars": 52000,
        "language": "zh",
    },
    "server": {"host": "127.0.0.1", "port": 8765, "auto_open": True},
    "output": {"keep_audio": True, "keep_wav": False},
}

_ENV_KEYS = {
    ("asr", "cloud", "api_key"): ("PODNOTE_ASR_KEY", "PODNOTE_SHARED_ASR_KEY", "SILICONFLOW_API_KEY"),
    ("llm", "api_key"): ("PODNOTE_LLM_KEY", "PODNOTE_SHARED_LLM_KEY", "DEEPSEEK_API_KEY"),
}

# 部署者提供额度时用：网站访问者什么都不用填
_SHARED_ENV = {
    "asr": {"key": "PODNOTE_SHARED_ASR_KEY", "base": "PODNOTE_SHARED_ASR_BASE", "model": "PODNOTE_SHARED_ASR_MODEL"},
    "llm": {"key": "PODNOTE_SHARED_LLM_KEY", "base": "PODNOTE_SHARED_LLM_BASE", "model": "PODNOTE_SHARED_LLM_MODEL"},
}

_lock = threading.Lock()


def _merge(base: dict, override: dict) -> dict:
    out = copy.deepcopy(base)
    for k, v in (override or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge(out[k], v)
        else:
            out[k] = v
    return out


def ensure_dirs() -> None:
    for d in (DATA_DIR, JOBS_DIR, AUDIO_DIR, WORK_DIR, MODEL_DIR):
        d.mkdir(parents=True, exist_ok=True)


def load() -> dict:
    cfg = copy.deepcopy(DEFAULTS)
    if CONFIG_PATH.exists():
        try:
            cfg = _merge(cfg, json.loads(CONFIG_PATH.read_text(encoding="utf-8")))
        except Exception:
            pass
    # 容器/服务器部署时用环境变量覆盖监听地址
    if os.environ.get("PODNOTE_HOST"):
        cfg["server"]["host"] = os.environ["PODNOTE_HOST"].strip()
    if os.environ.get("PODNOTE_PORT"):
        try:
            cfg["server"]["port"] = int(os.environ["PODNOTE_PORT"])
        except ValueError:
            pass
    if os.environ.get("PODNOTE_NO_OPEN"):
        cfg["server"]["auto_open"] = False
    return cfg


def save(cfg: dict) -> None:
    with _lock:
        tmp = CONFIG_PATH.with_suffix(".tmp")
        tmp.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, CONFIG_PATH)


def update(patch: dict) -> dict:
    with _lock:
        cfg = load()
        cfg = _merge(cfg, patch)
        tmp = CONFIG_PATH.with_suffix(".tmp")
        tmp.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, CONFIG_PATH)
        return cfg


def preview(patch: dict) -> dict:
    """合并但不落盘：用于「测试连接」这类不该写入配置的操作。"""
    return effective(_merge(load(), patch or {}))


def secret(cfg: dict, path: tuple[str, ...]) -> str:
    """取密钥：环境变量优先（部署者意图），其次 config.json。"""
    for name in _ENV_KEYS.get(path, ()):
        v = os.environ.get(name, "").strip()
        if v:
            return v
    node = cfg
    for key in path:
        node = (node or {}).get(key, {}) if isinstance(node, dict) else {}
    value = node if isinstance(node, str) else ""
    return value.strip()


def shared_mode(cfg: dict) -> dict:
    """部署者是否提供了共享额度；返回给前端用于隐藏输入框。"""
    asr_key = os.environ.get(_SHARED_ENV["asr"]["key"], "").strip()
    llm_key = os.environ.get(_SHARED_ENV["llm"]["key"], "").strip()
    return {
        "asr": bool(asr_key),
        "llm": bool(llm_key),
        "asr_base": os.environ.get(_SHARED_ENV["asr"]["base"], "").strip(),
        "asr_model": os.environ.get(_SHARED_ENV["asr"]["model"], "").strip(),
        "llm_base": os.environ.get(_SHARED_ENV["llm"]["base"], "").strip(),
        "llm_model": os.environ.get(_SHARED_ENV["llm"]["model"], "").strip(),
    }


def effective(cfg: dict) -> dict:
    """把环境变量里的共享额度合并进配置，供实际调用使用（不写盘）。"""
    out = copy.deepcopy(cfg)
    shared = shared_mode(cfg)
    if shared["asr"]:
        out["asr"]["cloud"]["api_key"] = os.environ[_SHARED_ENV["asr"]["key"]].strip()
        if shared["asr_base"]:
            out["asr"]["cloud"]["base_url"] = shared["asr_base"]
        if shared["asr_model"]:
            out["asr"]["cloud"]["model"] = shared["asr_model"]
        out["asr"]["mode"] = "cloud"
    if shared["llm"]:
        out["llm"]["api_key"] = os.environ[_SHARED_ENV["llm"]["key"]].strip()
        if shared["llm_base"]:
            out["llm"]["base_url"] = shared["llm_base"]
        if shared["llm_model"]:
            out["llm"]["model"] = shared["llm_model"]
    return out


def with_creds(cfg: dict, creds: dict | None) -> dict:
    """把「访问者自带」的 Key 合并进配置。creds 只存在于内存，绝不写盘。"""
    out = copy.deepcopy(cfg)
    if not creds:
        return out
    llm = creds.get("llm") or {}
    if llm.get("key"):
        out["llm"]["api_key"] = llm["key"]
    if llm.get("base"):
        out["llm"]["base_url"] = llm["base"]
    if llm.get("model"):
        out["llm"]["model"] = llm["model"]
    asr_c = creds.get("asr") or {}
    if asr_c.get("key"):
        out["asr"]["cloud"]["api_key"] = asr_c["key"]
        out["asr"]["mode"] = "cloud"
    if asr_c.get("base"):
        out["asr"]["cloud"]["base_url"] = asr_c["base"]
    if asr_c.get("model"):
        out["asr"]["cloud"]["model"] = asr_c["model"]
    if asr_c.get("language"):
        out["asr"]["cloud"]["language"] = asr_c["language"]
    return out


def public_view(cfg: dict) -> dict:
    """给前端的配置视图：隐藏完整密钥，只给掩码与是否已配置。"""
    view = copy.deepcopy(cfg)
    for path in (("asr", "cloud", "api_key"), ("llm", "api_key")):
        key = secret(cfg, path)
        node = view
        for part in path[:-1]:
            node = node[part]
        node[path[-1]] = ("*" * 8 + key[-4:]) if key else ""
    shared = shared_mode(cfg)
    if shared["llm_base"]:
        view["llm"]["base_url"] = shared["llm_base"]
    if shared["llm_model"]:
        view["llm"]["model"] = shared["llm_model"]
    if shared["asr_base"]:
        view["asr"]["cloud"]["base_url"] = shared["asr_base"]
    if shared["asr_model"]:
        view["asr"]["cloud"]["model"] = shared["asr_model"]
    view["_has_asr_key"] = bool(secret(cfg, ("asr", "cloud", "api_key")))
    view["_has_llm_key"] = bool(secret(cfg, ("llm", "api_key")))
    view["_shared"] = {"asr": shared["asr"], "llm": shared["llm"]}
    return view
