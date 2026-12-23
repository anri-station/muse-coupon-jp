#!/usr/bin/env python3
"""Nightly coupon check (prototype v0.1).

Collects public RSS (Google News search feeds + PR TIMES company feeds),
scores coupon-like items for a fixed chain list, dedupes against state.json,
and writes reports/latest.json in the cron-migration report format:
{job, seq, ts, status: ok|match|error, summary, detail}

No LLM / no tokens: collection, scoring and dedupe are all here.
Muse (or the hourly patrol) only reads latest.json; status=match means
there is something worth telling the user, status=ok means stay silent.
"""
import argparse
import hashlib
import html
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime

JST = timezone(timedelta(hours=9))
BASE = os.path.dirname(os.path.abspath(__file__))
UA = "coupon-check/0.1 (personal RSS reader; once daily)"

NEGATIVE = [
    ("値上げ", -100), ("価格改定", -60), ("閉店", -100), ("決算", -100),
    ("採用", -80), ("求人", -80), ("抽選", -30), ("福袋", -25),
    ("ポイント", -15), ("新商品", -10), ("発売", -8), ("コラボ", -8),
    ("当たる", -25), ("おみくじ", -25), ("運試し", -20), ("くじ", -15),
    ("応募", -20), ("プレゼントキャンペーン", -15),
]


def load_config():
    with open(os.path.join(BASE, "config.json"), encoding="utf-8") as f:
        return json.load(f)


def fetch(url, timeout=20):
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def strip_html(s):
    s = re.sub(r"<[^>]+>", " ", s or "")
    return re.sub(r"\s+", " ", html.unescape(s)).strip()


def parse_feed(data, source_name):
    """Parse RSS 2.0 (Google News) and RDF/RSS 1.0 (PR TIMES)."""
    items = []
    root = ET.fromstring(data)
    ns = {"rss1": "http://purl.org/rss/1.0/", "dc": "http://purl.org/dc/elements/1.1/"}
    nodes = root.findall(".//item") or root.findall(".//rss1:item", ns)
    for node in nodes:
        def text(tag, nsmap=None):
            el = node.find(tag, nsmap) if nsmap else node.find(tag)
            return (el.text or "").strip() if el is not None and el.text else ""
        title = text("title") or text("rss1:title", ns)
        link = text("link") or text("rss1:link", ns)
        desc = strip_html(text("description") or text("rss1:description", ns))
        pub = text("pubDate") or text("dc:date", ns)
        published = None
        if pub:
            try:
                published = parsedate_to_datetime(pub)
            except Exception:
                try:
                    published = datetime.fromisoformat(pub.replace("Z", "+00:00"))
                except Exception:
                    published = None
        src_el = node.find("source")
        outlet = (src_el.text or "").strip() if src_el is not None and src_el.text else source_name
        if title and link:
            items.append({
                "title": title, "link": link, "description": desc[:2000],
                "published": published.astimezone(JST).isoformat(timespec="seconds") if published else None,
                "outlet": outlet, "feed": source_name,
            })
    return items


def google_news_url(query, days):
    q = f"{query} when:{days}d"
    return "https://news.google.com/rss/search?" + urllib.parse.urlencode(
        {"q": q, "hl": "ja", "gl": "JP", "ceid": "JP:ja"})


def match_chains(text, chains):
    return [c["name"] for c in chains if any(a in text for a in c["aliases"])]


def extract_expiry(text, today):
    """Best-effort expiry: earliest future 'M月D日まで' / 'M/Dまで' date."""
    cands = []
    for m in re.finditer(r"(?:(\d{4})年)?(\d{1,2})月(\d{1,2})日\s*(?:\([^)]*\))?\s*まで", text):
        y = int(m.group(1)) if m.group(1) else today.year
        try:
            d = datetime(y, int(m.group(2)), int(m.group(3)), tzinfo=JST).date()
        except ValueError:
            continue
        if not m.group(1) and d < today - timedelta(days=180):
            d = d.replace(year=y + 1)
        cands.append(d)
    for m in re.finditer(r"(\d{1,2})/(\d{1,2})\s*(?:\([^)]*\))?\s*まで", text):
        try:
            d = datetime(today.year, int(m.group(1)), int(m.group(2)), tzinfo=JST).date()
        except ValueError:
            continue
        if d < today - timedelta(days=180):
            d = d.replace(year=today.year + 1)
        cands.append(d)
    future = [d for d in cands if d >= today]
    if future:
        return min(future).isoformat()
    return cands[-1].isoformat() if cands else None


def score_item(item, chains, today):
    text = item["title"] + " " + item["description"]
    matched = match_chains(text, chains)
    if not matched:
        return None
    score, reasons = 0, []
    if "半額" in text:
        score += 50; reasons.append("半額")
    if re.search(r"無料(引換|クーポン|券|で|！|!)", text) or "1個買うと1個" in text or "もう1個" in text:
        score += 40; reasons.append("無料/1+1")
    yen = [int(x.replace(",", "")) for x in re.findall(r"([\d,]+)\s*円\s*(?:引き|お得|OFF|オフ)", text)]
    if yen:
        best = max(yen)
        add = 40 if best >= 300 else 25 if best >= 100 else 10 if best >= 50 else 0
        if add:
            score += add; reasons.append(f"{best}円引き級")
    pct = [int(x) for x in re.findall(r"(\d{1,3})\s*(?:%|％)\s*(?:OFF|オフ|引き)", text, re.I)]
    if pct:
        best = max(pct)
        add = 40 if best >= 30 else 25 if best >= 20 else 10 if best >= 10 else 0
        if add:
            score += add; reasons.append(f"{best}%OFF級")
    if "クーポン" in text:
        score += 25; reasons.append("クーポン")
    if "割引" in text or "セール" in text:
        score += 15; reasons.append("割引/セール")
    if "キャンペーン" in text:
        score += 8; reasons.append("キャンペーン")
    soft = {"ポイント", "新商品", "発売", "コラボ"}
    for word, delta in NEGATIVE:
        if word in text:
            if word in soft and score >= 75:
                continue
            score += delta; reasons.append(f"-{word}")
    expiry = extract_expiry(text, today)
    if expiry and expiry < today.isoformat():
        return None
    if expiry:
        days_left = (datetime.fromisoformat(expiry).date() - today).days
        if days_left <= 2:
            score += 10; reasons.append("期限間近")
    item = dict(item)
    item.update({"chains": matched, "score": score, "reasons": reasons, "expiry": expiry})
    return item


def item_id(item):
    title = re.sub(r"\s*[-|｜]\s*[^-|｜]{1,30}$", "", item["title"])
    title = re.sub(r"[（(][^）)]{1,30}[）)]\s*$", "", title)
    norm = re.sub(r"[\s\-‐‑‒–—|｜:：!！?？「」『』【】()（）]", "", title)
    norm = re.sub(r"(PRTIMES|プレスリリース).*$", "", norm)
    return hashlib.sha256(norm.encode("utf-8")).hexdigest()[:16]


def collect(cfg):
    items, errors = [], []
    feeds = []
    for q in cfg["google_news_queries"]:
        feeds.append(("google-news", google_news_url(q, cfg["lookback_days"])))
    for c in cfg.get("prtimes_company_ids", []):
        feeds.append((f"prtimes:{c['name']}",
                      f"https://prtimes.jp/companyrdf.php?company_id={c['company_id']}"))
    for i, (name, url) in enumerate(feeds):
        if i:
            time.sleep(cfg.get("request_interval_sec", 1.0))
        try:
            items.extend(parse_feed(fetch(url), name))
        except Exception as e:
            errors.append({"feed": name, "error": f"{type(e).__name__}: {e}"})
    return items, errors, len(feeds)


def run(dry_run=False):
    cfg = load_config()
    today = datetime.now(JST).date()
    raw, errors, n_feeds = collect(cfg)
    cutoff = (today - timedelta(days=cfg["lookback_days"] + 1)).isoformat()
    raw = [it for it in raw if not it["published"] or it["published"][:10] >= cutoff]
    scored = [s for s in (score_item(it, cfg["chains"], today) for it in raw) if s]
    by_id = {}
    for it in scored:
        iid = item_id(it)
        it["id"] = iid
        cur = by_id.get(iid)
        bonus = 5 if it["feed"].startswith("prtimes") else 0
        if cur is None or it["score"] + bonus > cur["score"]:
            by_id[iid] = it
    candidates = sorted(by_id.values(), key=lambda x: -x["score"])

    state_path = os.path.join(BASE, "state.json")
    state = {}
    if os.path.exists(state_path):
        try:
            state = json.load(open(state_path, encoding="utf-8"))
        except Exception:
            state = {}
    seen = state.get("seen", {})
    fresh = [c for c in candidates
             if c["score"] >= cfg["notify_threshold"] and c["id"] not in seen]
    notify, used_chains = [], set()
    for c in fresh:
        if c["chains"][0] in used_chains:
            continue
        notify.append(c)
        used_chains.add(c["chains"][0])
        if len(notify) >= cfg["max_notify"]:
            break

    if errors and len(errors) == n_feeds:
        status, summary = "error", f"全フィード取得失敗 ({len(errors)}/{n_feeds})"
    elif notify:
        status = "match"
        summary = "使えるクーポン候補: " + " / ".join(
            f"{c['chains'][0]}「{c['title'][:40]}」" for c in notify)
    else:
        status = "ok"
        summary = f"新規の有力クーポンなし (候補{len(candidates)}件)"
    for c in candidates:
        c["description"] = c["description"][:300]
    detail = {
        "notify": notify,
        "candidates": candidates[:10],
        "counts": {"raw": len(raw), "scored": len(scored),
                   "unique": len(candidates), "fresh_over_threshold": len(fresh)},
        "errors": errors,
        "threshold": cfg["notify_threshold"],
    }
    seq = int(state.get("seq", 0)) + 1
    report = {"job": "coupon-check", "seq": seq,
              "ts": datetime.now(JST).isoformat(timespec="seconds"),
              "status": status, "summary": summary, "detail": detail}
    if not dry_run:
        for c in fresh:
            seen[c["id"]] = today.isoformat()
        cutoff = (today - timedelta(days=60)).isoformat()
        seen = {k: v for k, v in seen.items() if v >= cutoff}
        state.update({"seq": seq, "seen": seen})
        reports = os.path.join(BASE, "reports")
        os.makedirs(reports, exist_ok=True)
        tmp = os.path.join(reports, "latest.json.tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(report, f, ensure_ascii=False, indent=1)
        os.replace(tmp, os.path.join(reports, "latest.json"))
        with open(state_path, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=1)
    print(json.dumps(report, ensure_ascii=False, indent=1))
    return report


def self_test():
    cfg = load_config()
    today = datetime.now(JST).date()
    cases = [
        ("【から好し】半額クーポン延長戦を6日間限定で開催", "すかいらーくアプリ限定クーポン", True),
        ("ローソン マチカフェ各種が55円引きになるクーポン配信", "", False),
        ("セブン-イレブン 対象チキン2個で50円引き", "", False),
        ("マクドナルド 公式アプリでバリューセット100円引きクーポン", "", False),
        ("吉野家 牛丼が値上げ 価格改定のお知らせ", "クーポン", False),
        ("すき家 新商品発売キャンペーン", "", False),
    ]
    ok = True
    for title, desc, expect_notify in cases:
        it = score_item({"title": title, "link": "x", "description": desc,
                         "published": None, "outlet": "test", "feed": "test"},
                        cfg["chains"], today)
        got = bool(it and it["score"] >= cfg["notify_threshold"])
        mark = "OK" if got == expect_notify else "NG"
        if got != expect_notify:
            ok = False
        print(f"{mark} score={it['score'] if it else None} notify={got} {title}")
    print("self-test", "PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="do not write state/report")
    ap.add_argument("--self-test", action="store_true")
    args = ap.parse_args()
    sys.exit(self_test() if args.self_test else (0 if run(args.dry_run)["status"] != "error" else 1))
