"""Simple local web research for LOGIC.

search -> download the top pages -> work out which page really answers the question
-> give LOGIC that page in depth, a short extract of the runner-up, and one-line highlights of the rest.
"""
import json
import math
import os
import re
import sys
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache
from urllib.parse import urlparse

import httpx
from ddgs import DDGS
from lxml import html as lxml_html

MAX_RESULTS = 5
FETCH_PAGES = 5        # downloaded in parallel (costs time only for the slowest one, no extra tokens)
DEEP_CHARS = 1500      # text LOGIC gets from the best page (optimized for token efficiency)
SECOND_CHARS = 600     # text from the runner-up, only if it is nearly as good
HIGHLIGHT_CHARS = 150  # one best line for every other page
TIMEOUT = 8.0
SKIP_DOMAINS = ("pinterest.", "tiktok.", "facebook.", "instagram.")
VIDEO_HOSTS = ("youtu.be", "youtube.com")
BLOCK_TAGS = ("h1", "h2", "h3", "h4", "p", "li", "tr", "dd", "pre", "blockquote")
# abbreviations that pages spell out (add your own games here)
ALIASES = {"wotr": "wrath of the righteous"}
STOPWORDS = {
    "a", "about", "an", "and", "are", "as", "at", "be", "by", "can", "could", "did", "do",
    "does", "for", "from", "get", "go", "going", "got", "happen", "happens", "her", "him",
    "his", "how", "if", "in", "is", "it", "just", "make", "me", "my", "of", "on", "one",
    "or", "out", "really", "should", "something", "that", "the", "them", "they", "thing",
    "things", "to", "up", "want", "wants", "way", "what", "where", "which", "who", "why",
    "will", "with", "would", "you", "your",
}
HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36", "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8", "Accept-Language": "en-US,en;q=0.5"}


# ---------- word matching ----------

def keywords(query):
    words = re.findall(r"[a-z0-9]+", query.lower())
    return [w for w in dict.fromkeys(words) if w not in STOPWORDS and len(w) > 1]


def phrases(query):
    words = [w for w in re.findall(r"[a-z0-9]+", query.lower()) if w not in STOPWORDS and len(w) > 1]
    return [" ".join(words[i:i + n]) for n in (3, 2) for i in range(len(words) - n + 1)]


@lru_cache(maxsize=512)
def _word_re(word):
    """Whole-word match that also accepts plurals / simple endings (duelist -> duelists, army -> armies)."""
    if len(word) <= 3:
        return re.compile(rf"\b{re.escape(word)}\b")
    if word.endswith("y"):
        return re.compile(rf"\b{re.escape(word[:-1])}(?:y|ies)\b")
    base = re.sub(r"(?:ings?|ers?|ed|es|ic|en|s)$", "", word)
    return re.compile(rf"\b{re.escape(base if len(base) >= 3 else word)}(?:ings?|ers?|ed|es|ic|en|d|s)?\b")


def has_word(text, word):
    text = text.lower()
    return bool(_word_re(word).search(text)) or (word in ALIASES and ALIASES[word] in text)


def _host(url):
    return (urlparse(url).hostname or "").lower()


def _is_pdf(url):
    return url.lower().split("?")[0].endswith(".pdf")


def _is_video(url):
    host = _host(url)
    return host in VIDEO_HOSTS or host.endswith(".youtube.com")


# ---------- search ----------

def query_variants(query):
    kw = " ".join(keywords(query))
    return list(dict.fromkeys(v for v in (query, kw) if v))


def search_once(query, n):
    import time
    for attempt in range(2):
        for backend in ("auto", "google", "brave", "bing"):
            try:
                hits = DDGS(timeout=10).text(query, region="us-en", max_results=n, backend=backend)
                if hits:
                    return hits
            except Exception as e:
                print(f"search failed ({backend}) attempt {attempt+1}: {e}", file=sys.stderr)
        if attempt == 0:
            time.sleep(2)
    return []


def search(query, n=MAX_RESULTS):
    """Run every query variant at once, merge by URL, rank (rare words and exact phrases count more)."""
    kws, prs, merged = keywords(query), phrases(query), {}
    variants = query_variants(query)
    with ThreadPoolExecutor(len(variants)) as pool:
        for hits in pool.map(lambda q: search_once(q, n * 3), variants):
            for h in hits:
                url = (h.get("href") or "").strip()
                host = _host(url)
                if not url.startswith("http") or any(f".{d}" in f".{host}" for d in SKIP_DOMAINS):
                    continue
                item = merged.setdefault(url, {"title": h.get("title") or "", "url": url,
                                               "highlights": [(h.get("body") or "")[:240]], "seen": 0})
                item["seen"] += 1

    docs = list(merged.values())
    idf = {k: math.log((len(docs) + 1) / (1 + sum(has_word(f"{d['title']} {d['highlights'][0]}", k) for d in docs))) + 1.0
           for k in kws}
    for d in docs:
        title = d["title"].lower()
        text = f"{title} {d['highlights'][0].lower()} {d['url'].lower()}"
        d["score"] = (d["seen"] * 1.5 + sum(idf[k] for k in kws if has_word(text, k))
                      + sum(idf[k] for k in kws if has_word(title, k)) + sum(2.0 for p in prs if p in text))
    return sorted(docs, key=lambda d: -d["score"])[:n * 2]


# ---------- downloading a page ----------

def _is_ui_boilerplate(text, link_chars=0, link_count=0):
    if link_count >= 3 and link_chars > len(text) * 0.55:
        return True
    if len(re.findall(r"\[[^\]]{1,30}\]", text)) >= 3 and len(text) < 250:
        return True
    if text.count(" > ") >= 2 or text.count(" | ") >= 3:
        return True
    return False


def parse_blocks(raw_bytes):
    """HTML -> list of text blocks: the page title, then headings, paragraphs, list items, table rows."""
    if not raw_bytes or not raw_bytes.strip():
        return []
    doc = lxml_html.fromstring(raw_bytes)
    title = " ".join((doc.findtext(".//title") or "").split())
    for bad in doc.xpath("//script|//style|//nav|//header|//footer|//aside|//noscript|//form"):
        bad.drop_tree()
    blocks = []
    for node in doc.iter(*BLOCK_TAGS):
        txt = " ".join(" ".join(node.itertext()).split())[:600]
        if len(txt) <= 3:
            continue
        links = node.xpath(".//a")
        link_chars = sum(len(" ".join(a.itertext()).split()) for a in links)
        if _is_ui_boilerplate(txt, link_chars, len(links)):
            continue
        blocks.append(txt)
    return list(dict.fromkeys(b for b in [title, *blocks] if len(b) > 3))


def text_to_blocks(text):
    """Plain/markdown text (from the ddgs fallback) -> blocks."""
    text = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", text)
    out = []
    for line in text.splitlines():
        s = line.strip()[:600]
        if len(s) > 3 and not _is_ui_boilerplate(s):
            out.append(s)
    return list(dict.fromkeys(out))


def fetch_blocks(url):
    if _host(url).endswith("reddit.com"):
        url = url.replace(_host(url), "old.reddit.com", 1)   # old.reddit serves plain HTML (new reddit needs JS)
    blocks = []
    try:
        r = httpx.get(url, headers=HEADERS, timeout=TIMEOUT, follow_redirects=True)
        r.raise_for_status()
        blocks = parse_blocks(r.content)
    except Exception:
        pass
    if not blocks:                                           # blocked or empty: let ddgs try to extract it
        try:
            blocks = text_to_blocks((DDGS(timeout=6).extract(url, fmt="text_markdown") or {}).get("content") or "")
        except Exception:
            pass
    if not blocks:
        print(f"[search_net] no text from {url}", file=sys.stderr)
    return blocks


# ---------- deciding which page answers the question ----------

def term_weights(all_blocks, kws):
    """A word found on every page tells us nothing; a word found on only a few pages is what separates them."""
    texts = [" ".join(b) for b in all_blocks if b]
    return {k: math.log((len(texts) + 1) / (1 + sum(has_word(t, k) for t in texts))) + 1.0 for k in kws}


def block_score(block, weights, prs=()):
    b_low = block.lower()
    return sum(w for k, w in weights.items() if has_word(b_low, k)) + sum(2.5 for p in prs if p in b_low)


def page_score(blocks, weights, prs=()):
    """Rare words the page contains, plus how many of them appear together in its single best block."""
    text = " ".join(blocks)
    coverage = sum(w for k, w in weights.items() if has_word(text, k))
    score = coverage + 2 * max((block_score(b, weights, prs) for b in blocks), default=0)
    if len(text) < 800:
        score *= 0.5
    return score


def best_passages(blocks, weights, max_chars, prs=()):
    """Best-scoring blocks, each with its neighbours (the heading above / the answer below), in page order."""
    scored = sorted(((block_score(b, weights, prs), i) for i, b in enumerate(blocks)), key=lambda s: (-s[0], s[1]))
    chosen, total = set(), 0
    for rank, (score, i) in enumerate(scored):
        if score == 0 or (score < 0.25 * scored[0][0] and total > max_chars * 0.5):
            break
        near = (i - 1, i, i + 1, i + 2) if rank < 3 else (i, i + 1) if (blocks[i].endswith(":") or len(blocks[i]) < 120) else (i,)
        for idx in near:
            if 0 <= idx < len(blocks) and idx not in chosen and total + len(blocks[idx]) + 1 <= max_chars:
                chosen.add(idx)
                total += len(blocks[idx]) + 1
    if total < max_chars * 0.6 and scored:
        # Fill remaining budget with contiguous body blocks after the top-scoring block
        top_i = scored[0][1]
        for idx in range(top_i + 1, len(blocks)):
            if idx not in chosen and len(blocks[idx]) > 30 and total + len(blocks[idx]) + 1 <= max_chars:
                chosen.add(idx)
                total += len(blocks[idx]) + 1
    for i in sorted(chosen):                                  # a block ending in ":" introduces a list: keep the list
        j = i + 1
        while blocks[i].endswith(":") and j < len(blocks) and j - i <= 8 and len(blocks[j]) < 120 \
                and j not in chosen and total + len(blocks[j]) + 1 <= max_chars:
            chosen.add(j)
            total += len(blocks[j]) + 1
            j += 1
    return "\n".join(blocks[i] for i in sorted(chosen))


def best_line(blocks, weights, prs=()):
    return max(blocks, key=lambda b: block_score(b, weights, prs), default="")[:HIGHLIGHT_CHARS]


# ---------- main ----------

def web_research(query, max_results=MAX_RESULTS, fetch_pages=FETCH_PAGES, **_ignored):
    kws, prs = keywords(query), phrases(query)
    hits = search(query, max_results)
    # Sort hits by snippet keyword match before choosing candidates to fetch
    kws_lower = [w.lower() for w in kws]
    hits.sort(key=lambda h: sum(1 for kw in kws_lower if kw in (h.get('title', '') + ' ' + ' '.join(h.get('highlights', []))).lower()), reverse=True)
    valid_hits = [h for h in hits if not _is_pdf(h["url"]) and not _is_video(h["url"])]
    # Fetch all valid hits up to max_results so page_score can evaluate them properly
    candidates = valid_hits[:max_results]

    with ThreadPoolExecutor(max(len(candidates), 1)) as pool:
        all_blocks = list(pool.map(lambda h: fetch_blocks(h["url"]), candidates))
    weights = term_weights(all_blocks, kws)

    scored = sorted(((page_score(b, weights, prs), h, b) for h, b in zip(candidates, all_blocks) if b),
                    key=lambda s: -s[0])
    pages, used, used_domains = [], set(), set()
    for score, hit, blocks in scored:
        domain = urlparse(hit["url"]).netloc.lower().removeprefix("www.")
        if domain in used_domains:
            continue
        rank = len(pages)
        if rank == 1 and score < 0.5 * scored[0][0]:       # runner-up only counts if it is reasonably good
            break
        text = " ".join(blocks)
        pages.append({"title": hit["title"], "url": hit["url"],
                      "content": best_passages(blocks, weights, DEEP_CHARS if rank == 0 else SECOND_CHARS, prs),
                      "missing_terms": [k for k in kws if not has_word(text, k)]})
        used.add(hit["url"])
        used_domains.add(domain)
        if len(pages) == 2:
            break

    # everything else: the best line of the page if we downloaded it, else the search-engine snippet
    lines = {h["url"]: best_line(b, weights, prs) for h, b in zip(candidates, all_blocks) if b}
    others = [{"title": h["title"], "url": h["url"], "highlights": [lines.get(h["url"]) or " ".join(h["highlights"])]}
              for h in hits if h["url"] not in used]
    return {
        "query": query,
        "found_all_terms": bool(pages) and not pages[0]["missing_terms"],
        "pages": pages,
        "results": others,
        "pdf_links": [{"title": h["title"], "url": h["url"]} for h in hits if _is_pdf(h["url"])],
        "youtube_links": [{"title": h["title"], "url": h["url"]} for h in hits if _is_video(h["url"])],
    }


if __name__ == "__main__":
    query = " ".join(sys.argv[1:]).strip() or ""
    if not query:
        print("SCRIPT_ERROR: No query provided.", file=sys.stderr)
        sys.exit(1)
    try:
        print("SCRIPT_RESULT:", json.dumps(web_research(query), ensure_ascii=False), flush=True)
        os._exit(0)  # result is printed; don't wait for leftover downloads
    except Exception as e:
        print("SCRIPT_ERROR:", str(e))
        sys.exit(1)
