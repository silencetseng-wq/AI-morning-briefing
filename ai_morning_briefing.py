#!/usr/bin/env python3
"""
全免费 GitHub + AI 行业情报早报自动化脚本（零第三方依赖，纯 Python 3 标准库）
Groq 极速主力（qwen/qwen3-32b + openai/gpt-oss-120b）+ Gemini 双引擎 15 条全中文版
"""

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import datetime
import html
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from email.utils import parsedate_to_datetime

# 1. 信源列表：GitHub 每日趋势榜 + 核心 AI 博客 + 实战社区
RSS_FEEDS = [
    ("GitHub Trending (All)", "https://mshibanami.github.io/GitHubTrendingRSS/daily/all.xml"),
    ("GitHub Trending (Python)", "https://mshibanami.github.io/GitHubTrendingRSS/daily/python.xml"),
    ("GitHub Trending (TypeScript)", "https://mshibanami.github.io/GitHubTrendingRSS/daily/typescript.xml"),
    ("Hugging Face Blog", "https://huggingface.co/blog/feed.xml"),
    ("OpenAI News", "https://openai.com/news/rss.xml"),
    ("TechCrunch AI", "https://techcrunch.com/category/artificial-intelligence/feed/"),
    ("The Verge AI", "https://www.theverge.com/rss/ai-artificial-intelligence/index.xml"),
    ("Product Hunt AI", "https://www.producthunt.com/feed?category=ai"),
    ("n8n Blog", "https://blog.n8n.io/rss/"),
    ("Reddit r/LocalLLaMA", "https://www.reddit.com/r/LocalLLaMA/top/.rss?t=day"),
    ("Reddit r/n8n", "https://www.reddit.com/r/n8n/top/.rss?t=day"),
]

# 2. Groq 免费版主力模型池 + Gemini 双保险回退链
GROQ_MODELS = (
    [os.environ["GROQ_MODEL"]]
    if os.environ.get("GROQ_MODEL")
    else ["qwen/qwen3-32b", "openai/gpt-oss-120b", "openai/gpt-oss-20b"]
)
GEMINI_MODELS = (
    [os.environ["GEMINI_MODEL"]]
    if os.environ.get("GEMINI_MODEL")
    else ["gemini-3.8-flash", "gemini-3.6-flash", "gemini-3.5-flash-lite"]
)
LOOKBACK_HOURS = int(os.environ.get("LOOKBACK_HOURS", "48"))
MAX_ITEMS_PER_FEED = 8
TARGET_ITEM_COUNT = 15
HISTORY_FILE = "sent_history.json"


def load_history() -> dict[str, str]:
    """加载历史已推送 URL 记录（格式: {url: YYYY-MM-DD}），自动清理 7 天前旧记录。"""
    if not os.path.exists(HISTORY_FILE):
        return {}
    try:
        with open(HISTORY_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        cutoff_date = (datetime.date.today() - datetime.timedelta(days=7)).isoformat()
        return {u: d for u, d in data.items() if d >= cutoff_date}
    except Exception:
        return {}


def save_history(history: dict[str, str]) -> None:
    """保存去重记录到本地。"""
    with open(HISTORY_FILE, "w", encoding="utf-8") as f:
        json.dump(history, f, ensure_ascii=False, indent=2)


def strip_html(raw_text: str, max_len: int = 240) -> str:
    """去除 HTML 标签并压缩空白，控制在 240 字内以适配 Groq 免费每分钟 Token 限额。"""
    if not raw_text:
        return ""
    text = html.unescape(raw_text)
    text = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", text, flags=re.S | re.I)
    text = re.sub(r"<[^>]+>", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text[:max_len]


def parse_pub_date(date_str: str) -> datetime.datetime | None:
    """兼容 RFC 2822 (RSS) 与 ISO 8601 (Atom) 时间格式。"""
    if not date_str:
        return None
    date_str = date_str.strip()
    try:
        dt = parsedate_to_datetime(date_str)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        return dt
    except Exception:
        pass
    try:
        iso = date_str.replace("Z", "+00:00")
        dt = datetime.datetime.fromisoformat(iso)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        return dt
    except Exception:
        return None


def fetch_rss_items(source_name: str, url: str, cutoff: datetime.datetime) -> list[dict]:
    """抓取并解析单个 RSS / Atom 源（单源超时 10 秒）。"""
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "AI-Intel-Bot/2.5 (+https://github.com)"},
    )
    with urllib.request.urlopen(req, timeout=10) as resp:
        xml_bytes = resp.read()
    return parse_feed_xml(source_name, xml_bytes, cutoff)


def parse_feed_xml(source_name: str, xml_bytes: bytes, cutoff: datetime.datetime) -> list[dict]:
    """解析 RSS 2.0 或 Atom XML 字节流。"""
    root = ET.fromstring(xml_bytes)
    items: list[dict] = []

    channel_items = root.findall(".//item")
    if channel_items:
        for item in channel_items[:MAX_ITEMS_PER_FEED]:
            title = (item.findtext("title") or "").strip()
            link = (item.findtext("link") or "").strip()
            pub_raw = item.findtext("pubDate") or ""
            desc = item.findtext("description") or ""
            pub_dt = parse_pub_date(pub_raw)
            if pub_dt and pub_dt < cutoff:
                continue
            items.append({
                "source": source_name,
                "title": strip_html(title, 160),
                "link": link,
                "published": pub_raw,
                "summary": strip_html(desc, 240),
            })
        return items

    ns = {"atom": "http://www.w3.org/2005/Atom"}
    entries = root.findall(".//atom:entry", ns) or root.findall(".//entry")
    for entry in entries[:MAX_ITEMS_PER_FEED]:
        title = (entry.findtext("atom:title", default="", namespaces=ns) or entry.findtext("title") or "").strip()
        link_el = entry.find("atom:link", ns)
        if link_el is None:
            link_el = entry.find("link")
        link = link_el.attrib.get("href", "").strip() if link_el is not None else ""
        pub_raw = (
            entry.findtext("atom:updated", default="", namespaces=ns)
            or entry.findtext("atom:published", default="", namespaces=ns)
            or entry.findtext("updated")
            or entry.findtext("published")
            or ""
        )
        desc = (
            entry.findtext("atom:summary", default="", namespaces=ns)
            or entry.findtext("atom:content", default="", namespaces=ns)
            or entry.findtext("summary")
            or entry.findtext("content")
            or ""
        )
        pub_dt = parse_pub_date(pub_raw)
        if pub_dt and pub_dt < cutoff:
            continue
        items.append({
            "source": source_name,
            "title": strip_html(title, 160),
            "link": link,
            "published": pub_raw,
            "summary": strip_html(desc, 240),
        })
    return items


def balanced_sample(items: list[dict], total_limit: int = 26) -> list[dict]:
    """按信源轮询均衡抽样，控制总 Token 在 Groq 免费层安全线内。"""
    by_source: dict[str, list[dict]] = {}
    for it in items:
        by_source.setdefault(it["source"], []).append(it)

    sampled: list[dict] = []
    while len(sampled) < total_limit and any(by_source.values()):
        for src in list(by_source.keys()):
            if by_source[src]:
                sampled.append(by_source[src].pop(0))
                if len(sampled) >= total_limit:
                    break
    return sampled


def build_prompt(items: list[dict]) -> str:
    """构造 15 条全中文精选结构化 JSON 情报分析 Prompt。"""
    sampled = balanced_sample(items, total_limit=26)
    articles_block = "\n\n".join(
        f"[{idx}] 来源: {it['source']}\n标题: {it['title']}\n链接: {it['link']}\n摘要: {it['summary']}"
        for idx, it in enumerate(sampled, 1)
    )
    return (
        f"你是资深开源技术与AI行业情报官。请阅读以下资讯，剔除纯资料合集(Awesome-xxx)和软文，"
        f"精选最有工程或商业价值的前 {TARGET_ITEM_COUNT} 条（不足则全选，优先硬核 GitHub 开源项目与 AI 突破），"
        "全部翻译并提炼为简体中文，严格输出合法纯 JSON 对象（不要包含 ```json 代码块标记）：\n"
        "{\n"
        '  "x_post": "挑最炸裂的一条，写一段90字以内、犀利有观点的中文X(Twitter)短评",\n'
        '  "items": [\n'
        "    {\n"
        '      "title": "项目名或简短中文标题（GitHub项目请保留仓库名，如 owner/repo：一句话中文说明）",\n'
        '      "category": "GitHub开源 / 模型突破 / 效率工具 三选一",\n'
        '      "stars": 5,\n'
        '      "tldr": "一句话看懂它是什么（25字内中文）",\n'
        '      "pain_point": "解决什么开发或自动化痛点，比旧方案强在哪（45字内中文）",\n'
        '      "use_case": "适用场景（如：本地部署、Agent开发、工作流自动化）",\n'
        '      "url": "原始链接"\n'
        "    }\n"
        "  ]\n"
        "}\n\n"
        f"待筛选列表：\n{articles_block}"
    )


def extract_json_from_text(raw: str) -> dict:
    """稳健提取模型返回的 JSON（自动剥离 Qwen3 思维链 <think> 标签或代码块）。"""
    cleaned = raw.strip()
    cleaned = re.sub(r"<think>.*?</think>", "", cleaned, flags=re.S).strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned)
        cleaned = re.sub(r"\s*```$", "", cleaned)
    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start != -1 and end != -1 and end > start:
        cleaned = cleaned[start : end + 1]
    return json.loads(cleaned)


def call_groq_free(prompt: str, api_key: str) -> dict:
    """调用 Groq 免费高速推理 API（OpenAI 兼容接口，支持 JSON 模式）。"""
    last_err = None
    for model in GROQ_MODELS:
        payload_dict: dict = {
            "model": model,
            "messages": [
                {"role": "system", "content": "你是一个只输出严格合法 JSON 的中文技术情报分析助手。"},
                {"role": "user", "content": prompt},
            ],
            "response_format": {"type": "json_object"},
            "temperature": 0.3,
        }
        if "qwen3" in model:
            payload_dict["reasoning_effort"] = "none"

        req = urllib.request.Request(
            "https://api.groq.com/openai/v1/chat/completions",
            data=json.dumps(payload_dict).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {api_key}",
                "User-Agent": "AI-Intel-Bot/2.5",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=45) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            choices = data.get("choices") or []
            if not choices:
                raise RuntimeError(f"Groq ({model}) 未返回内容: {data}")
            raw_text = choices[0]["message"]["content"]
            parsed = extract_json_from_text(raw_text)
            print(f"[OK] 使用 Groq ({model}) 秒速生成 {len(parsed.get('items', []))} 条全中文早报")
            return parsed
        except urllib.error.HTTPError as exc:
            err_body = exc.read().decode("utf-8", errors="replace")
            last_err = f"Groq ({model}) HTTP {exc.code}: {err_body}"
            if exc.code in (400, 404, 429, 500, 502, 503, 504):
                print(f"[INFO] Groq ({model}) 返回 {exc.code}，切换下一个 Groq 模型...")
                time.sleep(1)
                continue
            raise RuntimeError(last_err) from exc
        except (TimeoutError, urllib.error.URLError, json.JSONDecodeError) as exc:
            last_err = f"Groq ({model}) 异常: {exc}"
            print(f"[INFO] Groq ({model}) 解析或网络异常，切换下一个模型...")
            time.sleep(1)
            continue
    raise RuntimeError(last_err or "所有 Groq 免费模型均不可用")


def call_gemini_free(prompt: str, api_key: str) -> dict:
    """调用 Google Gemini 免费版 API 作为双保险引擎。"""
    payload = json.dumps({
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {
            "responseMimeType": "application/json",
            "temperature": 0.3,
        },
    }).encode("utf-8")
    last_err = None
    for model in GEMINI_MODELS:
        endpoint = (
            f"https://generativelanguage.googleapis.com/v1beta/models/"
            f"{model}:generateContent"
        )
        req = urllib.request.Request(
            endpoint,
            data=payload,
            headers={"Content-Type": "application/json", "x-goog-api-key": api_key},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=45) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            candidates = data.get("candidates") or []
            if not candidates:
                raise RuntimeError(f"Gemini API ({model}) 未返回内容: {data}")
            parts = candidates[0].get("content", {}).get("parts", [])
            raw_text = "".join(p.get("text", "") for p in parts).strip()
            parsed = extract_json_from_text(raw_text)
            print(f"[OK] 使用 Gemini ({model}) 生成 {len(parsed.get('items', []))} 条结构化早报")
            return parsed
        except urllib.error.HTTPError as exc:
            err_body = exc.read().decode("utf-8", errors="replace")
            last_err = f"Gemini API ({model}) HTTP {exc.code}: {err_body}"
            if exc.code in (404, 429, 500, 502, 503, 504):
                print(f"[INFO] Gemini {model} 返回 {exc.code}，2秒后继续...")
                time.sleep(2)
                continue
            raise RuntimeError(last_err) from exc
        except (TimeoutError, urllib.error.URLError, json.JSONDecodeError) as exc:
            last_err = f"Gemini API ({model}) 超时或解析异常: {exc}"
            print(f"[INFO] Gemini {model} 超时/异常，2秒后切换...")
            time.sleep(2)
            continue
    raise RuntimeError(last_err or "所有 Gemini 免费模型均暂时拥堵不可用")


def build_fallback_report(items: list[dict]) -> dict:
    """当所有大模型接口均不可用时，自动生成 15 条精选保底卡片。"""
    sampled = balanced_sample(items, total_limit=TARGET_ITEM_COUNT)
    fallback_items = []
    for it in sampled:
        src = it.get("source", "")
        cat = "GitHub开源" if "GitHub" in src else ("效率工具" if "n8n" in src or "Product Hunt" in src else "模型突破")
        summary = it.get("summary") or it.get("title") or ""
        fallback_items.append({
            "title": it.get("title", "未命名项目")[:120],
            "category": cat,
            "stars": 4,
            "tldr": summary[:60] + ("..." if len(summary) > 60 else ""),
            "pain_point": f"来源：{src}（当前免费大模型接口拥堵，已自动
