"""personal_news.py - fast personalized news aggregator.
Concurrent Google News RSS fetch, dedup, recency filter, real-link resolution, noise filtering, and a seen-ledger.
Run:   python personal_news.py
Reset: python personal_news.py --reset
"""
import requests, json, os, re, sys, hashlib
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone, timedelta
from email.utils import parsedate_to_datetime
from urllib.parse import quote

# ---- CONFIG: edit these ----
def get_location():
    try:
        r = requests.get("http://ip-api.com/json/?fields=city,country", timeout=4)
        if r.status_code == 200:
            data = r.json()
            return data.get("country", ""), data.get("city", "")
    except Exception:
        pass
    return "", ""

def build_feeds():
    country, city = get_location()
    feeds = [("Global", "https://news.google.com/rss?hl=en-US&gl=US&ceid=US:en")]
    if country:
        feeds.insert(0, (country, f"https://news.google.com/rss/search?q={quote(country)}&hl=en-US&gl=US&ceid=US:en"))
    if city:
        feeds.insert(1 if country else 0, (city, f"https://news.google.com/rss/search?q={quote(city)}&hl=en-US&gl=US&ceid=US:en"))
    return feeds

FEEDS = build_feeds()


MAX_AGE_HOURS = 24          # hard ceiling; SAME_DAY_ONLY is stricter
SAME_DAY_ONLY = True        # only stories published today (local date)

USE_CORE_TERMS = False
CORE_TERMS = []

RESOLVE_REAL_LINKS = False  # Set True to follow Google News redirects (slower)
SHOW_SEEN = True            # False = show all fetched within window, True = only new since last run
MAX_PER_FEED = 3            # max stories to keep per feed
# -----------------------------

news_path = os.path.join(os.path.dirname(os.path.dirname(__file__)), "logs/personal_news.json")
headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) LogicNews/2.0"}

def load_json():
    if os.path.exists(news_path):
        try:
            with open(news_path, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return {"seen": [], "digest": []}

def save_json(path, data):
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)

def clean_title(title):
    # Google News appends ' - SourceName' at the end of titles
    if " - " in title:
        parts = title.rsplit(" - ", 1)
        if len(parts[0]) > 10:
            return parts[0]
    return title

def parse_date(date_str):
    if not date_str:
        return None
    try:
        dt = parsedate_to_datetime(date_str)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except Exception:
        return None

def fetch_feed(label, url):
    items = []
    try:
        resp = requests.get(url, headers=headers, timeout=8)
        if resp.status_code != 200:
            return label, items, f"HTTP {resp.status_code}"
        
        root = ET.fromstring(resp.content)
        channel = root.find("channel")
        if channel is None:
            return label, items, "No channel tag"

        for item in channel.findall("item"):
            title_el = item.find("title")
            link_el = item.find("link")
            pub_el = item.find("pubDate")
            source_el = item.find("source")

            title = title_el.text if title_el is not None and title_el.text else ""
            link = link_el.text if link_el is not None and link_el.text else ""
            pub_date = pub_el.text if pub_el is not None and pub_el.text else ""
            
            source = label
            if source_el is not None and source_el.text:
                source = source_el.text
            elif " - " in title:
                possible_source = title.rsplit(" - ", 1)[-1]
                if len(possible_source) < 30:
                    source = possible_source

            title = clean_title(title)
            dt = parse_date(pub_date)

            items.append({
                "title": title,
                "link": link,
                "source": source,
                "dt": dt,
                "pub_str": pub_date
            })
        return label, items, None
    except Exception as e:
        return label, items, str(e)

def resolve_redirect(url):
    try:
        r = requests.head(url, headers=headers, allow_redirects=True, timeout=3)
        return r.url
    except Exception:
        return url

def get_news(quiet=False):
    if "--reset" in sys.argv:
        if os.path.exists(news_path):
            os.remove(news_path)
        print("Reset seen news ledger.")

    data = load_json()
    seen = set(data.get("seen", []))
    digest = data.get("digest", [])

    results = []
    errors = {}
    now = datetime.now(timezone.utc)
    local_today = datetime.now().date()

    with ThreadPoolExecutor(max_workers=len(FEEDS)) as executor:
        futures = [executor.submit(fetch_feed, label, url) for label, url in FEEDS]
        for f in as_completed(futures):
            label, items, err = f.result()
            if err:
                errors[label] = err
            feed_count = 0
            for item in items:
                # Recency filtering
                if item["dt"]:
                    age = (now - item["dt"]).total_seconds() / 3600
                    if age > MAX_AGE_HOURS:
                        continue
                    if SAME_DAY_ONLY and item["dt"].astimezone().date() != local_today:
                        continue
                

                # Hash dedup
                h = hashlib.md5(item["title"].encode("utf-8")).hexdigest()
                item["hash"] = h
                results.append(item)
                feed_count += 1
                if feed_count >= MAX_PER_FEED:
                    break

    # Deduplicate within results
    seen_hashes = set()
    unique_results = []
    for r in results:
        if r["hash"] not in seen_hashes:
            seen_hashes.add(r["hash"])
            unique_results.append(r)
    results = unique_results

    # Resolve real links optionally
    if RESOLVE_REAL_LINKS and results:
        with ThreadPoolExecutor(max_workers=10) as executor:
            future_to_item = {executor.submit(resolve_redirect, r["link"]): r for r in results}
            for f in as_completed(future_to_item):
                item = future_to_item[f]
                item["real_link"] = f.result()
    else:
        for r in results:
            r["real_link"] = r["link"]

    new_items = [r for r in results if r["hash"] not in seen]
    show = new_items if SHOW_SEEN else results

    out = [f"=== Personal News  |  {len(new_items)} new / {len(results)} total  |  last {MAX_AGE_HOURS}h ===", ""]
    for r in show:
        ts = r["dt"].astimezone().strftime("%d %b %H:%M") if r["dt"] else "  ?  "
        out.append(f"[{ts}] {r['title']}")
        out.append(f"         {r['source']}")
        link = r.get("real_link", "")
        if link and "news.google.com" not in link:
            out.append(f"         {link}")

    if errors:
        out += ["", "-- fetch errors --"] + [f"  {q}: {e}" for q, e in errors.items()]

    text = "\n".join(out)

    seen.update(r["hash"] for r in results)
    if show:
        digest.append({
            "ts": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "new": len(new_items), "total": len(results), "text": text,
        })
        digest = digest[-200:]

    save_json(news_path, {"seen": list(seen), "digest": digest})
    
    result = text if show else f"(no new news in the last {MAX_AGE_HOURS}h)"
    if not quiet:
        print(result)
        if show:
            print(f"\n  saved -> {news_path}")
    return result

if __name__ == "__main__":
    print(get_news(quiet=True))
