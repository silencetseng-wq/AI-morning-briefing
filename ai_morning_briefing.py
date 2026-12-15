#!/usr/bin/env python3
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
    if not os.path.exists(HISTORY_FILE):
        return {}
    try:
        with open(HISTORY_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        cutoff = (datetime.date.today() - datetime.timedelta(days=7)).isoformat()
        return {u: d for u, d in data.items() if d >= cutoff}
    except Exception:
        return {}


def save_history(history: dict[str, str]) -> None:
    with open(HISTORY_FILE, "w", encoding="utf-8") as f:
        json.dump(history, f, ensure_ascii=False, indent=2)


def strip_html(raw_text: str, max_len: int = 240) -> str:
    if not raw_text:
        return ""
    text = html.unescape(raw_text)
    text = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", text, flags=re.S | re.I)
    text = re.sub(r"<[^>]+>", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text[:max_len]


def parse_pub_date(date_str: str) -> datetime.datetime | None:
    if not date_str:
        return None
    date_str = date_str.strip()
    try:
        dt = parsedate_to_datetime(date_str)
        return dt if dt.tzinfo else dt.replace(tzinfo=datetime.timezone.utc)
    except Exception:
        pass
    try:
        dt = datetime.datetime.fromisoformat(date_str.replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=datetime.timezone.utc)
    except Exception:
        return None


def fetch_rss_items(source_name: str, url: str, cutoff: datetime.datetime) -> list[dict]:
    req = urllib.request.Request(
        url, headers={"User-Agent": "AI-Intel-Bot/2.6 (+https://github.com)"}
    )
    with urllib.request.urlopen(req, timeout=10) as resp:
        xml_bytes = resp.read()
    return parse_feed_xml(source_name, xml_bytes, cutoff)


def parse_feed_xml(source_name: str, xml_bytes: bytes, cutoff: datetime.datetime) -> list[dict]:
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
            "summary": strip_html(desc, 240),
        })
    return items


def balanced_sample(items: list[dict], total_limit: int = 26) -> list[dict]:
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
    sampled = balanced_sample(items, total_limit=26)
    blocks = []
    for idx, it in enumerate(sampled, 1):
        blocks.append(
            f"[{idx}] Source: {it['source']}\n"
            f"Title: {it['title']}\n"
            f"URL: {it['link']}\n"
            f"Summary: {it['summary']}"
        )
    articles_block = "\n\n".join(blocks)
    return (
        f"You are a senior AI & Open-Source intelligence editor. Select the top {TARGET_ITEM_COUNT} "
        "highest-value items (skip Awesome-xxx lists and fluff; prioritize hard-core GitHub repos "
        "and AI breakthroughs). Translate and summarize ALL fields into Simplified Chinese (简体中文). "
        "Output ONLY valid raw JSON (no markdown fences):\n"
        "{\n"
        '  "x_post": "A punchy Simplified Chinese X/Twitter commentary under 90 Chinese chars on the biggest story",\n'
        '  "items": [\n'
        "    {\n"
        '      "title": "Keep GitHub repo name + short Chinese title (e.g. owner/repo: 中文简介)",\n'
        '      "category": "Pick one in Chinese: GitHub开源 / 模型突破 / 效率工具",\n'
        '      "stars": 5,\n'
        '      "tldr": "One-sentence Chinese summary under 25 Chinese chars",\n'
        '      "pain_point": "What engineering pain point it solves in Chinese under 45 chars",\n'
        '      "use_case": "Use cases in Chinese (e.g. 本地部署、Agent开发、工作流自动化)",\n'
        '      "url": "Original URL"\n'
        "    }\n"
        "  ]\n"
        "}\n\n"
        f"Articles:\n{articles_block}"
    )


def extract_json_from_text(raw: str) -> dict:
    cleaned = raw.strip()
    cleaned = re.sub(r"<think>.*?</think>", "", cleaned, flags=re.S).strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned)
        cleaned = re.sub(r"\s*```$", "", cleaned)
    start, end = cleaned.find("{"), cleaned.rfind("}")
    if start != -1 and end != -1 and end > start:
        cleaned = cleaned[start : end + 1]
    return json.loads(cleaned)


def call_groq_free(prompt: str, api_key: str) -> dict:
    last_err = None
    for model in GROQ_MODELS:
        payload_dict: dict = {
            "model": model,
            "messages": [
                {"role": "system", "content": "Output strictly valid JSON in Simplified Chinese."},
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
                "User-Agent": "AI-Intel-Bot/2.6",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=45) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            choices = data.get("choices") or []
            if not choices:
                raise RuntimeError(f"Groq ({model}) empty response")
            parsed = extract_json_from_text(choices[0]["message"]["content"])
            print(f"[OK] Groq ({model}) generated {len(parsed.get('items', []))} Chinese items")
            return parsed
        except urllib.error.HTTPError as exc:
            err_body = exc.read().decode("utf-8", errors="replace")
            last_err = f"Groq ({model}) HTTP {exc.code}: {err_body}"
            if exc.code in (400, 404, 429, 500, 502, 503, 504):
                print(f"[INFO] Groq ({model}) HTTP {exc.code}, trying next model...")
                time.sleep(1)
                continue
            raise RuntimeError(last_err) from exc
        except (TimeoutError, urllib.error.URLError, json.JSONDecodeError) as exc:
            last_err = f"Groq ({model}) error: {exc}"
            print(f"[INFO] Groq ({model}) error, trying next model...")
            time.sleep(1)
            continue
    raise RuntimeError(last_err or "All Groq models unavailable")


def call_gemini_free(prompt: str, api_key: str) -> dict:
    payload = json.dumps({
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {"responseMimeType": "application/json", "temperature": 0.3},
    }).encode("utf-8")
    last_err = None
    for model in GEMINI_MODELS:
        endpoint = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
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
                raise RuntimeError(f"Gemini ({model}) empty response")
            parts = candidates[0].get("content", {}).get("parts", [])
            parsed = extract_json_from_text("".join(p.get("text", "") for p in parts))
            print(f"[OK] Gemini ({model}) generated {len(parsed.get('items', []))} items")
            return parsed
        except urllib.error.HTTPError as exc:
            err_body = exc.read().decode("utf-8", errors="replace")
            last_err = f"Gemini ({model}) HTTP {exc.code}: {err_body}"
            if exc.code in (404, 429, 500, 502, 503, 504):
                print(f"[INFO] Gemini ({model}) HTTP {exc.code}, switching...")
                time.sleep(2)
                continue
            raise RuntimeError(last_err) from exc
        except (TimeoutError, urllib.error.URLError, json.JSONDecodeError) as exc:
            last_err = f"Gemini ({model}) error: {exc}"
            time.sleep(2)
            continue
    raise RuntimeError(last_err or "All Gemini models unavailable")


def build_fallback_report(items: list[dict]) -> dict:
    sampled = balanced_sample(items, total_limit=TARGET_ITEM_COUNT)
    fallback_items = []
    for it in sampled:
        src = it.get("source", "")
        cat = "GitHub\u5f00\u6e90" if "GitHub" in src else (
            "\u6548\u7387\u5de5\u5177" if ("n8n" in src or "Product Hunt" in src) else "\u6a21\u578b\u7a81\u7834"
        )
        summary = it.get("summary") or it.get("title") or ""
        tldr = summary[:60] + ("..." if len(summary) > 60 else "")
        fallback_items.append({
            "title": it.get("title", "Untitled")[:120],
            "category": cat,
            "stars": 4,
            "tldr": tldr,
            "pain_point": f"\u6765\u6e90\uff1a{src}\uff08\u63a5\u53e3\u4e34\u65f6\u62e5\u5835\uff0c\u5df2\u81ea\u52a8\u76f4\u51fa\u539f\u6587\u7cbe\u9009\uff09",
            "use_case": src,
            "url": it.get("link", ""),
        })
    return {
        "x_post": "\u4eca\u65e5\u514d\u8d39AI\u63a5\u53e3\u4e34\u65f6\u62e5\u5835\uff0c\u5df2\u81ea\u52a8\u76f4\u51fa15\u6761\u6838\u5fc3\u4fe1\u6e90\u7cbe\u9009\u901f\u89c8\u3002",
        "items": fallback_items,
    }


def render_markdown(today_str: str, report: dict) -> str:
    lines = [f"# GitHub & AI Intel Briefing ({today_str})\n"]
    for idx, it in enumerate(report.get("items", []), 1):
        stars = "*" * max(1, min(5, int(it.get("stars", 4))))
        lines.append(f"### {idx}. [{it.get('title', 'Untitled')}]({it.get('url', '')})")
        lines.append(f"- Category: `{it.get('category', 'AI')}` | Rating: {stars}")
        lines.append(f"- TLDR: {it.get('tldr', '')}")
        lines.append(f"- Pain Point: {it.get('pain_point', '')}")
        lines.append(f"- Use Case: {it.get('use_case', '')}\n")
    if report.get("x_post"):
        lines.append("### X Post Idea")
        lines.append(f"> {report['x_post']}\n")
    return "\n".join(lines)


def _post_json(url: str, body: dict) -> None:
    req = urllib.request.Request(
        url,
        data=json.dumps(body).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "User-Agent": "DiscordBot (https://github.com, 2.6)",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            if resp.status >= 300:
                raise RuntimeError(f"Webhook failed: {resp.status}")
    except urllib.error.HTTPError as exc:
        err_body = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"Webhook HTTP {exc.code}: {err_body}") from exc


def push_webhook(webhook_url: str, today_str: str, report: dict, md_content: str) -> None:
    if "discord.com" in webhook_url:
        color_map = {
            "GitHub\u5f00\u6e90": 3066993,
            "\u6a21\u578b\u7a81\u7834": 15158332,
            "\u6548\u7387\u5de5\u5177": 3447003,
        }
        embeds = []
        for idx, it in enumerate(report.get("items", [])[:TARGET_ITEM_COUNT], 1):
            cat = it.get("category", "GitHub\u5f00\u6e90")
            color = 3066993 if "GitHub" in cat else color_map.get(cat, 3447003)
            stars = "\u2b50" * max(1, min(5, int(it.get("stars", 4))))
            desc = (
                f"**\u770b\u61c2**\uff1a{it.get('tldr', '')}\n"
                f"**\u75db\u70b9**\uff1a{it.get('pain_point', '')}\n"
                f"**\u573a\u666f**\uff1a`{it.get('use_case', '')}` | {stars}"
            )
            embeds.append({
                "title": f"{idx}. {it.get('title', '')}"[:250],
                "url": it.get("url", ""),
                "description": desc[:4000],
                "color": color,
                "footer": {"text": f"\u5206\u7c7b\uff1a{cat}"},
            })

        if report.get("x_post"):
            embeds.append({
                "title": "\u4eca\u65e5 X (Twitter) \u7206\u6b3e\u8f6c\u8bc4\u7075\u611f",
                "description": f"> {report['x_post']}",
                "color": 15844367,
            })

        batch_size = 8
        total_batches = (len(embeds) + batch_size - 1) // batch_size
        for b_idx in range(total_batches):
            chunk = embeds[b_idx * batch_size : (b_idx + 1) * batch_size]
            header = (
                f"**GitHub & AI \u6bcf\u65e5\u60c5\u62a5\u7b80\u62a5 ({today_str}) - \u5171 {len(report.get('items', []))} \u6761**"
                if b_idx == 0
                else f"**\u60c5\u62a5\u7b80\u62a5 ({today_str}) - \u7eed ({b_idx + 1}/{total_batches})**"
            )
            _post_json(webhook_url, {"content": header, "embeds": chunk})
            if b_idx < total_batches - 1:
                time.sleep(1)
        return

    if "open.feishu.cn" in webhook_url:
        _post_json(webhook_url, {"msg_type": "text", "content": {"text": md_content}})
    else:
        _post_json(webhook_url, {"text": md_content})


def main() -> int:
    parser = argparse.ArgumentParser(description="GitHub + AI Briefing Pipeline")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    now = datetime.datetime.now(datetime.timezone.utc)
    cutoff = now - datetime.timedelta(hours=LOOKBACK_HOURS)
    history = load_history()

    all_items: list[dict] = []
    seen_in_run: set[str] = set()

    with ThreadPoolExecutor(max_workers=8) as pool:
        future_map = {
            pool.submit(fetch_rss_items, name, url, cutoff): name
            for name, url in RSS_FEEDS
        }
        for future in as_completed(future_map):
            name = future_map[future]
            try:
                fetched = future.result()
                fresh = []
                for item in fetched:
                    link = item["link"]
                    if not link or link in history or link in seen_in_run:
                        continue
                    seen_in_run.add(link)
                    fresh.append(item)
                print(f"[OK] {name}: fetched {len(fetched)}, fresh {len(fresh)}")
                all_items.extend(fresh)
            except Exception as exc:
                print(f"[WARN] {name} failed: {exc}", file=sys.stderr)

    if not all_items:
        print("No new items found.")
        return 0

    if args.dry_run:
        for i, item in enumerate(balanced_sample(all_items, TARGET_ITEM_COUNT), 1):
            print(f"{i}. [{item['source']}] {item['title']} -> {item['link']}")
        return 0

    groq_key = os.environ.get("GROQ_API_KEY", "").strip()
    gemini_key = os.environ.get("GEMINI_API_KEY", "").strip()
    print(f"[INFO] Engine check -> GROQ: {'OK' if groq_key else 'MISSING'} | GEMINI: {'OK' if gemini_key else 'MISSING'}")

    if not groq_key and not gemini_key:
        print("Error: Missing GROQ_API_KEY and GEMINI_API_KEY.", file=sys.stderr)
        return 1

    prompt = build_prompt(all_items)
    report = None

    if groq_key:
        try:
            report = call_groq_free(prompt, groq_key)
        except Exception as exc:
            print(f"[WARN] Groq failed: {exc}", file=sys.stderr)

    if report is None and gemini_key:
        try:
            print("[INFO] Switching to Gemini fallback...")
            report = call_gemini_free(prompt, gemini_key)
        except Exception as exc:
            print(f"[WARN] Gemini failed: {exc}", file=sys.stderr)

    if report is None:
        print("[INFO] Using fallback report...")
        report = build_fallback_report(all_items)

    today_str = datetime.date.today().strftime("%Y%m%d")
    today_iso = datetime.date.today().isoformat()
    md_content = render_markdown(today_str, report)

    out_file = f"briefing_{today_str}.md"
    with open(out_file, "w", encoding="utf-8") as f:
        f.write(md_content)
    print(f"[OK] Saved {out_file}")

    webhook_url = os.environ.get("WEBHOOK_URL", "").strip()
    if webhook_url:
        push_webhook(webhook_url, today_str, report, md_content)
        print("[OK] Pushed to Discord")

    for it in report.get("items", []):
        if it.get("url"):
            history[it["url"]] = today_iso
    save_history(history)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
