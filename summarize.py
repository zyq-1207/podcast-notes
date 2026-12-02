"""用 OpenAI 兼容的大模型把转写稿整理成结构化笔记。"""
from __future__ import annotations

import json
import re
import ssl
import time
import urllib.error
import urllib.request

_CTX = ssl.create_default_context()

# 累计一次总结里所有大模型调用的 token 用量（含分段归并的多次调用）
_USAGE = {"prompt_tokens": 0, "completion_tokens": 0, "calls": 0}


def reset_usage() -> None:
    _USAGE.update({"prompt_tokens": 0, "completion_tokens": 0, "calls": 0})


def usage() -> dict:
    return dict(_USAGE)


def _add_usage(body: dict) -> None:
    u = body.get("usage") or {}
    try:
        _USAGE["prompt_tokens"] += int(u.get("prompt_tokens") or 0)
        _USAGE["completion_tokens"] += int(u.get("completion_tokens") or 0)
    except Exception:
        pass
    _USAGE["calls"] += 1

SYSTEM_PROMPT = (
    "你是知识管理专家，擅长把一期播客的口语内容重构成可以直接背诵、复盘的思维导图。"
    "你只依据给定转写稿，绝不编造事实。"
    "你的原则是：先想清楚这期在论证什么，再把论证拆成层级分明的判断，而不是按说话顺序复述。"
)


class SummarizeError(Exception):
    pass


def fmt_ts(seconds: float) -> str:
    seconds = max(0, int(seconds or 0))
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    return f"{h:02d}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


def build_digest(segments: list[dict], block_seconds: int = 40) -> str:
    lines: list[str] = []
    buf: list[str] = []
    block_start = None
    for seg in segments:
        if block_start is None:
            block_start = seg["start"]
        buf.append(seg["text"])
        if seg["end"] - block_start >= block_seconds:
            lines.append(f"[{fmt_ts(block_start)}] " + "".join(buf).strip())
            buf, block_start = [], None
    if buf and block_start is not None:
        lines.append(f"[{fmt_ts(block_start)}] " + "".join(buf).strip())
    return "\n".join(lines)


def _split_text(text: str, limit: int) -> list[str]:
    if len(text) <= limit:
        return [text]
    parts, buf, size = [], [], 0
    for line in text.splitlines():
        if size + len(line) + 1 > limit and buf:
            parts.append("\n".join(buf))
            buf, size = [], 0
        buf.append(line)
        size += len(line) + 1
    if buf:
        parts.append("\n".join(buf))
    return parts


def _post_chat(cfg: dict, messages: list[dict], json_mode: bool = True, timeout: int = 300) -> str:
    llm = cfg["llm"]
    base = (llm.get("base_url") or "").rstrip("/")
    if not base:
        raise SummarizeError("未配置大模型接口地址。")
    url = base + "/chat/completions"
    payload = {
        "model": llm.get("model") or "gpt-4o-mini",
        "messages": messages,
        "temperature": float(llm.get("temperature", 0.3)),
        "stream": False,
    }
    if json_mode:
        payload["response_format"] = {"type": "json_object"}
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        headers={
            "Authorization": f"Bearer {(llm.get('api_key') or '').strip()}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout, context=_CTX) as resp:
        body = json.loads(resp.read().decode("utf-8", "ignore"))
    _add_usage(body)
    return (body.get("choices") or [{}])[0].get("message", {}).get("content", "") or ""


def _provider_message(exc) -> str:
    """把各家五花八门的错误 JSON 压成一句人话。"""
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
    return str(obj.get("message") or obj.get("msg") or "")[:300]


def _call_with_retry(cfg: dict, messages: list[dict], json_mode: bool = True) -> str:
    last = None
    for attempt in range(4):
        try:
            return _post_chat(cfg, messages, json_mode=json_mode)
        except urllib.error.HTTPError as exc:
            msg = _provider_message(exc)
            last = f"HTTP {exc.code}：{msg}"
            if exc.code in (401, 403):
                hint = "API Key 无效或没有权限。"
                key = (cfg["llm"].get("api_key") or "").strip()
                if exc.code == 401 and key and not key.startswith("sk-"):
                    hint += "（提示：你填的 Key 不是以 sk- 开头的，DeepSeek 的 Key 形如 sk-xxxxxxxx，共 35 位）"
                raise SummarizeError(f"{hint}服务器返回：{msg}") from exc
            if exc.code == 402:
                raise SummarizeError(f"账户余额不足，请到平台充值后再试。服务器返回：{msg}") from exc
            if exc.code == 400 and json_mode:
                return _call_with_retry(cfg, messages, json_mode=False)
            if exc.code in (429, 500, 502, 503, 504):
                time.sleep(min(2 ** (attempt + 1), 20))
                continue
            raise SummarizeError(f"大模型调用失败：{last}") from exc
        except Exception as exc:  # noqa: BLE001
            last = str(exc)
            time.sleep(min(2 ** (attempt + 1), 20))
    raise SummarizeError(f"大模型调用失败：{last}")


def _extract_json(text: str) -> dict | None:
    text = (text or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```[a-zA-Z]*\n?", "", text)
        text = re.sub(r"\n?```$", "", text).strip()
    try:
        obj = json.loads(text)
        return obj if isinstance(obj, dict) else None
    except Exception:
        pass
    start = text.find("{")
    end = text.rfind("}")
    if start >= 0 and end > start:
        try:
            obj = json.loads(text[start : end + 1])
            return obj if isinstance(obj, dict) else None
        except Exception:
            return None
    return None


def _map_notes(cfg: dict, chunk: str, idx: int, total: int) -> str:
    prompt = (
        f"下面是一期播客转写稿的第 {idx}/{total} 段。请把它读成一段文章，抽出其中的"
        "「论点—论据」清单：每条写成『判断：支撑它的例子/数字/机制』，"
        "保留具体数字、人名、案例，不要按时间顺序复述，不要写“主持人和嘉宾讨论了”，最多 12 条。\n\n" + chunk
    )
    return _call_with_retry(cfg, [{"role": "system", "content": SYSTEM_PROMPT}, {"role": "user", "content": prompt}], json_mode=False)


def _final_prompt(meta: dict, body: str, condensed: bool) -> list[dict]:
    kind = "分段论点清单（已压缩）" if condensed else "转写稿"
    desc = (meta.get("description") or "")[:1000]
    shownotes = (meta.get("shownotes") or "")[:1500]
    user = f"""节目：{meta.get('podcast','')}｜单集：{meta.get('title','')}
节目简介：{desc}
节目自述的时间轴：
{shownotes}

【{kind}】
{body}

任务：不要按时间线复述。把这份逐字稿当成一篇文章来读，识别它的论证结构，重构成一张思维导图。
禁止出现“主持人问/嘉宾答”“第一部分”“首先/然后/最后”“本期节目讨论了”这类流水账表述。

只输出严格 JSON（不要 markdown 代码块、不要任何解释）：
{{
  "core_question": "这期真正在回答的问题，≤20 字（名词短语或问句）",
  "thesis": "核心结论，一句话，≤45 字，必须是一个明确判断",
  "branches": [
    {{
      "label": "一级论点，≤14 字，必须是判断句/名词短语，不是话题名",
      "detail": "一句话展开，≤40 字，可留空",
      "children": [
        {{"label": "支撑点，≤18 字", "detail": "论据：案例/数字/机制/反例，≤70 字"}}
      ]
    }}
  ],
  "insights": ["3-5 条最值得记住的洞见，每条 ≤40 字"],
  "anchors": ["2-4 个记忆锚点：类比、关键数字、金句，≤40 字/条"],
  "questions": ["2-3 个由此引申、值得继续追问的问题"],
  "tags": ["3-6 个主题标签"]
}}

硬性要求：
1. branches 3-6 个，每个 2-4 个 children，整张图总节点不超过 22 个；
2. 一级论点之间要有真实的逻辑关系（并列/递进/因果/对照），按论证推进排列，不是时间顺序；
3. label 必须能独立成立（如“制造业外迁是转折点”），而不是“制造业”“关于贸易”这类空话题；
4. detail 必须保留可记住的具体物：数字、人物、公司、案例、机制。这是记忆的挂钩，不要抽象成套话；
5. 原稿里的反例、限定条件、争议、未定论之处必须保留，不要一律归纳成正面结论；
6. 若某分支证据不足，children 可以只留 1 个，不要硬凑；
7. 全部使用简体中文。"""
    return [{"role": "system", "content": SYSTEM_PROMPT}, {"role": "user", "content": user}]


def summarize(meta: dict, segments: list[dict], cfg: dict, on_progress=None) -> dict:
    if not segments:
        raise SummarizeError("转写结果为空，无法总结。")
    reset_usage()
    digest = build_digest(segments)
    limit = int(cfg["llm"].get("max_input_chars") or 52000)
    condensed = False
    if len(digest) > limit:
        parts = _split_text(digest, max(int(limit * 0.55), 6000))
        notes = []
        for i, part in enumerate(parts, 1):
            if on_progress:
                on_progress(i / (len(parts) + 1))
            notes.append(_map_notes(cfg, part, i, len(parts)))
        digest = "\n\n".join(notes)
        condensed = True
        if len(digest) > limit:
            digest = digest[:limit]
    if on_progress:
        on_progress(0.8)
    raw = _call_with_retry(cfg, _final_prompt(meta, digest, condensed))
    obj = _extract_json(raw)
    if not obj:
        raise SummarizeError("大模型没有返回可解析的 JSON，请稍后重试或更换模型。")

    def norm_node(raw, depth: int) -> dict | None:
        if isinstance(raw, str):
            raw = {"label": raw}
        if not isinstance(raw, dict):
            return None
        label = str(raw.get("label") or raw.get("title") or raw.get("name") or "").strip()
        if not label:
            return None
        detail = str(raw.get("detail") or raw.get("summary") or raw.get("desc") or "").strip()
        node = {"label": label[:60], "detail": detail[:220], "children": []}
        if depth < 2:
            for child in (raw.get("children") or [])[:5]:
                cn = norm_node(child, depth + 1)
                if cn:
                    node["children"].append(cn)
        return node

    branches = []
    for b in (obj.get("branches") or obj.get("outline") or [])[:7]:
        nb = norm_node(b, 0)
        if nb:
            branches.append(nb)
    if not branches:
        # 模型没按新结构返回时，退回到旧的要点结构，至少别让用户看到空白
        for p in (obj.get("key_points") or [])[:6]:
            nb = norm_node(p, 0)
            if nb:
                branches.append(nb)

    def str_list(key: str, limit: int) -> list[str]:
        out = []
        for item in obj.get(key) or []:
            if isinstance(item, str) and item.strip():
                out.append(item.strip()[:120])
        return out[:limit]

    summary = {
        "core_question": str(obj.get("core_question") or "").strip()[:80],
        "thesis": str(obj.get("thesis") or obj.get("tldr") or "").strip()[:160],
        "branches": branches,
        "insights": str_list("insights", 6),
        "anchors": str_list("anchors", 5),
        "questions": str_list("questions", 4),
        "tags": str_list("tags", 8),
        "condensed": condensed,
        "usage": usage(),
    }
    if on_progress:
        on_progress(1.0)
    return summary


def compose_markdown(meta: dict, summary: dict, segments: list[dict], include_transcript: bool = True) -> str:
    lines: list[str] = []
    title = meta.get("title") or "播客笔记"
    lines.append(f"# {title}")
    lines.append("")
    meta_bits = [b for b in [meta.get("podcast"), meta.get("pub_date", "")[:10], fmt_ts(meta.get("duration") or 0)] if b]
    if meta_bits:
        lines.append("> " + " · ".join(meta_bits))
    if meta.get("page_url"):
        lines.append(f"> 原文链接：{meta['page_url']}")
    lines.append("")

    if summary.get("core_question"):
        lines += [f"**核心问题：{summary['core_question']}**", ""]
    if summary.get("thesis"):
        lines += ["> " + summary["thesis"], ""]

    branches = summary.get("branches") or []
    if branches:
        lines += ["## 知识结构", ""]
        for b in branches:
            head = b.get("label", "")
            detail = b.get("detail", "")
            lines.append(f"- **{head}**" + (f" —— {detail}" if detail else ""))
            for c in b.get("children") or []:
                lines.append(f"  - {c.get('label','')}" + (f"：{c['detail']}" if c.get("detail") else ""))
                for g in c.get("children") or []:
                    lines.append(f"    - {g.get('label','')}" + (f"：{g['detail']}" if g.get("detail") else ""))
        lines.append("")

    if summary.get("insights"):
        lines += ["## 值得记住的洞见", ""]
        lines += [f"{i}. {t}" for i, t in enumerate(summary["insights"], 1)]
        lines.append("")

    if summary.get("anchors"):
        lines += ["## 记忆锚点", ""]
        lines += [f"- {t}" for t in summary["anchors"]]
        lines.append("")

    if summary.get("questions"):
        lines += ["## 延伸问题", ""]
        lines += [f"- {t}" for t in summary["questions"]]
        lines.append("")

    if summary.get("tags"):
        lines += ["标签：" + " ".join(f"`#{t}`" for t in summary["tags"]), ""]

    if include_transcript and segments:
        lines += ["## 逐字稿", ""]
        for seg in segments:
            lines.append(f"**[{fmt_ts(seg['start'])}]** {seg['text']}")
        lines.append("")

    return "\n".join(lines)


def plain_transcript(segments: list[dict], with_ts: bool = True) -> str:
    if with_ts:
        return "\n".join(f"[{fmt_ts(s['start'])}] {s['text']}" for s in segments)
    return "\n".join(s["text"] for s in segments)


def test_llm(cfg: dict) -> dict:
    if not (cfg["llm"].get("api_key") or "").strip():
        return {"ok": False, "message": "还没有配置 API Key。首次使用会弹出配置窗口，填一次即可。"}
    t0 = time.time()
    try:
        text = _post_chat(
            cfg,
            [{"role": "user", "content": "用一句中文回答：你是什么模型？"}],
            json_mode=False,
            timeout=60,
        )
        return {"ok": True, "message": f"连接成功（{time.time()-t0:.1f}s）：{(text or '').strip()[:80]}"}
    except urllib.error.HTTPError as exc:
        return {"ok": False, "message": f"HTTP {exc.code}：{_provider_message(exc)}"}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "message": str(exc)}
