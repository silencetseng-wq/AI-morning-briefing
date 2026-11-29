#!/usr/bin/env python3
"""
全免费 AI 行业情报早报自动化脚本（零第三方依赖，纯 Python 3 标准库）
-------------------------------------------------------------------------
工作流程：
1. 抓取多个免费 RSS 资讯源（无需付费爬虫）
2. 过滤最近 48 小时内的新内容，并清洗 HTML 标签省 Token
3. 调用 Google Gemini 免费版 API（Google AI Studio 免费申请 Key）提炼中文早报
4. 自动保存为本地 Markdown 文件，并可选推送到飞书 / Slack / Discord 机器人

快速试跑（本地 Mac/Windows/Linux）：
  export GEMINI_API_KEY="你的免费Gemini_API_Key"
  export WEBHOOK_URL="可选_飞书或Slack机器人Webhook"
  python3 ai_morning_briefing.py

无 Key 先测试抓取与清洗效果：
  python3 ai_morning_briefing.py --dry-run
"""

import argparse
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

# 1. 可自由增删的免费 AI / 效率工具 RSS 源
RSS_FEEDS = [
    ("TechCrunch AI", "https://techcrunch.com/category/artificial-intelligence/feed/"),
    ("The Verge AI", "https://www.theverge.com/rss/ai-artificial-intelligence/index.xml"),
    ("Product Hunt AI", "https://www.producthunt.com/feed?category=ai"),
    ("OpenAI News", "https://openai.com/news/rss.xml"),
    ("Hugging Face Blog", "https://huggingface.co/blog/feed.xml"),
    ("n8n Blog", "https://blog.n8n.io/rss/"),
    ("Zapier Blog", "https://zapier.com/blog/feeds/latest/"),
    ("Reddit r/n8n", "https://www.reddit.com/r/n8n/top/.rss?t=day"),
    ("Reddit r/productivity", "https://www.reddit.com/r/productivity/top/.rss?t=day"),
    ("Reddit r/ChatGPT", "https://www.reddit.com/r/ChatGPT/top/.rss?t=day"),
]

# 2. Gemini 免费模型配置（Google AI Studio 免费额度）
GEMINI_MODELS = [os.environ["GEMINI_MODEL"]] if os.environ.get("GEMINI_MODEL") else ["gemini-3.8-flash", "gemini-3.6-flash", "gemini-3.5-flash-lite"]
LOOKBACK_HOURS = int(os.environ.get("LOOKBACK_HOURS", "48"))
MAX_ITEMS_PER_FEED = 3


def strip_html(raw_text: str) -> str:
    """去除 HTML 标签并压缩空白，大幅减少大模型输入 Token。"""
    if not raw_text:
        return ""
    text = html.unescape(raw_text)
    text = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", text, flags=re.S | re.I)
    text = re.sub(r"<[^>]+>", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text[:300]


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
    """抓取并解析单个 RSS / Atom 源，返回时间窗口内的条目。"""
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "AI-Morning-Briefing/1.0 (+https://x.com)"},
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        xml_bytes = resp.read()
    return parse_feed_xml(source_name, xml_bytes, cutoff)


def parse_feed_xml(source_name: str, xml_bytes: bytes, cutoff: datetime.datetime) -> list[dict]:
    """解析 RSS 2.0 或 Atom XML 字节流（纯函数，便于离线测试）。"""
    root = ET.fromstring(xml_bytes)
    items: list[dict] = []

    # RSS 2.0: <rss><channel><item>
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
                "title": strip_html(title),
                "link": link,
                "published": pub_raw,
                "summary": strip_html(desc),
            })
        return items

    # Atom: <feed xmlns="http://www.w3.org/2005/Atom"><entry>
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
            "title": strip_html(title),
            "link": link,
            "published": pub_raw,
            "summary": strip_html(desc),
        })
    return items


def build_prompt(items: list[dict]) -> str:
    """构造置顶教程同款中文早报 Prompt。"""
    items = items[:15]
    articles_block = "\n\n".join(
        f"[{idx}] 来源: {it['source']}\n标题: {it['title']}\n链接: {it['link']}\n摘要: {it['summary']}"
        for idx, it in enumerate(items, 1)
    )
    return (
        "请扮演我的 AI 与效率工具行业情报官。阅读以下英文资讯，筛选出 3 星及以上的重点，按以下清爽排版输出中文早报：\n"
        "每条格式严格如下：\n"
        "### 1. 简短中文标题（[查看原文](原文URL)）\n"
        "**看懂**：一句话说清这是什么（25字内，不要在末尾写字数统计）\n"
        "**提效**：它能解决什么具体办公或自动化痛点\n"
        "**推荐**：⭐⭐⭐⭐（用星号数量表示 3-5 星）\n\n"
        "最后加一段：\n"
        "### 💡 今日 X 转评选题建议\n"
        "> 挑上面最有料的一条，写一段不超过 80 字、可直接发 X 的犀利中文短评。\n\n"
        "要求：禁止使用 #### 四级标题，禁止输出 (24字) 这类字数标注，禁止输出 --- 分割线，不要废话。\n\n"
        f"待处理资讯列表：\n{articles_block}"
    )


def call_gemini_free(prompt: str, api_key: str) -> str:
    """调用 Google Gemini 免费版 REST API（支持新项目免费模型自动回退）。"""
    payload = json.dumps({
        "contents": [{"parts": [{"text": prompt}]}],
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
            with urllib.request.urlopen(req, timeout=120) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            candidates = data.get("candidates") or []
            if not candidates:
                raise RuntimeError(f"Gemini API ({model}) 未返回内容: {data}")
            parts = candidates[0].get("content", {}).get("parts", [])
            print(f"[OK] 使用模型 {model} 生成早报")
            return "".join(p.get("text", "") for p in parts).strip()
        except urllib.error.HTTPError as exc:
            err_body = exc.read().decode("utf-8", errors="replace")
            last_err = f"Gemini API ({model}) HTTP {exc.code}: {err_body}"
            if exc.code in (404, 429, 500, 502, 503, 504):
                print(f"[INFO] {model} 返回 {exc.code}，2秒后尝试下一个免费模型...")
                time.sleep(2)
                continue
            raise RuntimeError(last_err) from exc
        except (TimeoutError, urllib.error.URLError) as exc:
            last_err = f"Gemini API ({model}) 网络/超时异常: {exc}"
            print(f"[INFO] {model} 超时，尝试下一个免费模型...")
            time.sleep(2)
            continue
    raise RuntimeError(last_err or "所有 Gemini 免费模型均不可用")


def call_openrouter_free(prompt: str, api_key: str) -> str:
    """调用 OpenRouter 免费模型路由 (openrouter/free) 作为兜底备胎。"""
    payload = json.dumps({
        "model": "openrouter/free",
        "messages": [{"role": "user", "content": prompt}],
    }).encode("utf-8")
    req = urllib.request.Request(
        "https://openrouter.ai/api/v1/chat/completions",
        data=payload,
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
            "User-Agent": "AI-Morning-Briefing/1.0",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=120) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        choices = data.get("choices") or []
        if not choices:
            raise RuntimeError(f"OpenRouter 未返回内容: {data}")
        used_model = data.get("model", "openrouter/free")
        print(f"[OK] 使用备用模型 {used_model} 生成早报")
        return choices[0]["message"]["content"].strip()
    except urllib.error.HTTPError as exc:
        err_body = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"OpenRouter HTTP {exc.code}: {err_body}") from exc


def split_text_chunks(text: str, limit: int = 1850) -> list[str]:
    """按换行边界切分长文本，防止超出 Discord 单条 2000 字限制被截断。"""
    if len(text) <= limit:
        return [text]
    chunks: list[str] = []
    cur = ""
    for line in text.splitlines(keepends=True):
        if len(cur) + len(line) > limit:
            if cur:
                chunks.append(cur.rstrip())
                cur = ""
            while len(line) > limit:
                chunks.append(line[:limit])
                line = line[limit:]
        cur += line
    if cur.strip():
        chunks.append(cur.rstrip())
    return chunks


def _post_json(url: str, body: dict) -> None:
    req = urllib.request.Request(
        url,
        data=json.dumps(body).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "User-Agent": "DiscordBot (https://github.com, 1.0)",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            if resp.status >= 300:
                raise RuntimeError(f"Webhook 推送失败，状态码: {resp.status}")
    except urllib.error.HTTPError as exc:
        err_body = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"Webhook 推送 HTTP {exc.code}: {err_body}") from exc


def push_webhook(webhook_url: str, title: str, content: str) -> None:
    """自动识别飞书 / Slack / Discord Webhook 格式并推送（Discord 支持超长自动分段）。"""
    if "discord.com" in webhook_url:
        for idx, chunk in enumerate(split_text_chunks(content, limit=3800)):
            embed_title = title if idx == 0 else f"{title} (续 {idx + 1})"
            _post_json(webhook_url, {
                "embeds": [{
                    "title": embed_title,
                    "description": chunk,
                    "color": 1013518,
                }]
            })
        return
    if "open.feishu.cn" in webhook_url:
        _post_json(webhook_url, {"msg_type": "text", "content": {"text": f"{title}\n\n{content}"}})
    else:
        _post_json(webhook_url, {"text": f"*{title}*\n\n{content}"})


def main() -> int:
    parser = argparse.ArgumentParser(description="全免费 AI 行业情报早报流水线")
    parser.add_argument("--dry-run", action="store_true", help="仅抓取并清洗 RSS，不调用大模型")
    args = parser.parse_args()

    now = datetime.datetime.now(datetime.timezone.utc)
    cutoff = now - datetime.timedelta(hours=LOOKBACK_HOURS)

    all_items: list[dict] = []
    for name, url in RSS_FEEDS:
        try:
            fetched = fetch_rss_items(name, url, cutoff)
            print(f"[OK] {name}: 获取 {len(fetched)} 条近期内容")
            all_items.extend(fetched)
        except Exception as exc:
            print(f"[WARN] {name} 抓取失败: {exc}", file=sys.stderr)

    if not all_items:
        print("未抓取到时间窗口内的新增资讯，流程结束。")
        return 0

    if args.dry_run:
        print("\n=== DRY-RUN 清洗结果预览 ===")
        for i, item in enumerate(all_items[:5], 1):
            print(f"{i}. [{item['source']}] {item['title']}\n   {item['link']}\n   {item['summary'][:120]}...")
        return 0

    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    or_key = os.environ.get("OPENROUTER_API_KEY", "").strip()
    if not api_key and not or_key:
        print("错误：未检测到 GEMINI_API_KEY 或 OPENROUTER_API_KEY。", file=sys.stderr)
        return 1

    prompt = build_prompt(all_items)
    briefing = None
    if api_key:
        try:
            briefing = call_gemini_free(prompt, api_key)
        except Exception as exc:
            print(f"[WARN] Gemini 主力调用失败: {exc}", file=sys.stderr)
            if not or_key:
                raise
    if briefing is None:
        print("[INFO] 切换至 OpenRouter 免费备用引擎...")
        briefing = call_openrouter_free(prompt, or_key)

    today_str = datetime.date.today().strftime("%Y%m%d")
    out_file = f"briefing_{today_str}.md"
    with open(out_file, "w", encoding="utf-8") as f:
        f.write(f"# AI 行业情报早报 ({today_str})\n\n{briefing}\n")
    print(f"\n[OK] 早报已保存至 {out_file}\n")
    print(briefing)

    webhook_url = os.environ.get("WEBHOOK_URL", "").strip()
    if webhook_url:
        push_webhook(webhook_url, f"AI 行业情报早报 ({today_str})", briefing)
        print("\n[OK] 已推送到 Webhook 群聊")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
