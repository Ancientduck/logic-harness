"""Simple local web research for LOGIC.

search -> download the top pages -> work out which page really answers the question
-> give LOGIC that page in depth, a short extract of the runner-up, and one-line highlights of the rest.
"""
import json
import math
import os
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed, wait
from functools import lru_cache
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse
import asyncio
import httpx
from ddgs import DDGS
from lxml import html as lxml_html

MAX_RESULTS = 5
FETCH_PAGES = 7        # downloaded in parallel (costs time only for the slowest one, no extra tokens)
DEEP_CHARS = 2200      # text LOGIC gets from the best page
SECOND_CHARS = 1100    # text from the runner-up, only if it is nearly as good
HIGHLIGHT_CHARS = 200  # one best line for every other page
TIMEOUT = 4.0
CDP_PORT = 9333        # debug port for the hidden fallback browser
HIDDEN_DESKTOP = "LogicBrowser"
DEBUG = False
SKIP_DOMAINS = ("pinterest.", "tiktok.", "facebook.", "instagram.")
VIDEO_HOSTS = ("youtu.be", "youtube.com")
OFFICIAL_SUFFIXES = (".ac.bd", ".gov.bd", ".edu.bd", ".edu", ".gov", ".ac.uk", ".ac.in", ".org.bd")
TRACKING_PARAMS = {"fbclid", "gclid", "mc_cid", "mc_eid", "ref", "si"}
BLOCK_TAGS = ("h1", "h2", "h3", "h4", "p", "li", "tr", "dd", "pre", "blockquote")
# abbreviations that pages spell out (add your own games here)

STOPWORDS = {
    "a", "about", "an", "and", "are", "as", "at", "be", "by", "can", "could", "did", "do",
    "does", "for", "from", "get", "go", "going", "got", "happen", "happens", "her", "him",
    "his", "how", "if", "in", "is", "it", "just", "make", "me", "my", "of", "on", "one",
    "or", "out", "really", "should", "something", "that", "the", "them", "they", "thing",
    "things", "to", "up", "want", "wants", "way", "what", "where", "which", "who", "why",
    "will", "with", "would", "you", "your",
}
HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36", "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8", "Accept-Language": "en-US,en;q=0.9,bn;q=0.7"}


# ---------- word matching ----------
_NUM_COMMA_RE = re.compile(r"(?<=[\d\u09E6-\u09EF]),(?=[\d\u09E6-\u09EF]{3}(?![\d\u09E6-\u09EF]))")
_TOKEN_RE = re.compile(r"[a-z0-9]+|[\u0980-\u09DF\u09E6-\u09FF\u200c\u200d]+|[^\W_]+")
_BANGLA_RE = re.compile(r"[\u0980-\u09FF]")
_BN_DIGITS = str.maketrans("০১২৩৪৫৬৭৮৯", "0123456789")
def _norm_text(text):
    return _NUM_COMMA_RE.sub("", text.lower())
def _has_bangla(text):
    return bool(_BANGLA_RE.search(text))
def _host(url):
    return (urlparse(url).hostname or "").lower()
def _is_official(url):
    host = _host(url)
    return any(host.endswith(sfx) for sfx in OFFICIAL_SUFFIXES)
def _norm_url(url):
    p = urlparse(url.strip())
    host = (p.hostname or "").lower().removeprefix("www.")
    path = p.path.rstrip("/") or "/"
    q = [(k, v) for k, v in parse_qsl(p.query, keep_blank_values=False)
         if not k.lower().startswith("utm_") and k.lower() not in TRACKING_PARAMS]
    port = f":{p.port}" if p.port and p.port not in (80, 443) else ""
    return urlunparse(("https", host + port, path, "", urlencode(q), ""))
def keywords(query):
    words = _TOKEN_RE.findall(_norm_text(query))
    return [w for w in dict.fromkeys(words) if w not in STOPWORDS and (len(w) > 1 or w.isdigit())]
def phrases(query):
    words = [w for w in _TOKEN_RE.findall(_norm_text(query)) if w not in STOPWORDS and (len(w) > 1 or w.isdigit())]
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
    text = _norm_text(text)
    if word.isascii():
        if _word_re(word).search(text):
            return True
        if word.isdigit() and re.search(rf"(?<!\d){re.escape(word)}(?!\d)", text.translate(_BN_DIGITS)):
            return True
        return False
    # Non-ASCII scripts (e.g. Bangla): avoid broken regex \b around vowel signs and allow inflections
    if word in text:
        return True
    bn_digits = word.translate(_BN_DIGITS)
    return bn_digits != word and bn_digits.isdigit() and bool(re.search(rf"(?<!\d){re.escape(bn_digits)}(?!\d)", text.translate(_BN_DIGITS)))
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
    regions = ("bd-bn", "us-en") if _has_bangla(query) else ("us-en",)
    backends = ("bing", "google")

    def _run(backend, region):
        try:
            hits = DDGS(timeout=3.5).text(query, region=region, max_results=n, backend=backend)
            return [h for h in (hits or []) if (h.get("href") or "").startswith("http")]
        except Exception as e:
            msg = str(e).lower()
            if DEBUG and "no results found" not in msg:
                print(f"search failed ({backend}/{region}): {e}", file=sys.stderr)
            return []

    for region in regions:
        pool = ThreadPoolExecutor(len(backends))
        try:
            futs = [pool.submit(_run, b, region) for b in backends]
            for f in as_completed(futs):
                valid = f.result()
                if valid:
                    return valid
        finally:
            pool.shutdown(wait=False, cancel_futures=True)
    return []
def search(query, n=MAX_RESULTS):
    """Run every query variant at once, merge by normalized URL, rank (rare words, exact phrases, official sites)."""
    kws, prs, merged = keywords(query), phrases(query), {}
    variants = query_variants(query)
    with ThreadPoolExecutor(max(len(variants), 1)) as pool:
        for hits in pool.map(lambda q: search_once(q, n * 3), variants):
            for rank, h in enumerate(hits):
                url = (h.get("href") or "").strip()
                host = _host(url)
                if not url.startswith("http") or any(f".{d}" in f".{host}" for d in SKIP_DOMAINS):
                    continue
                key = _norm_url(url)
                body = (h.get("body") or "")[:280]
                if key not in merged:
                    merged[key] = {"title": h.get("title") or "", "url": url,
                                   "highlights": [body], "seen": 1, "best_rank": rank}
                else:
                    item = merged[key]
                    item["seen"] += 1
                    item["best_rank"] = min(item["best_rank"], rank)
                    if url.startswith("https://") and item["url"].startswith("http://"):
                        item["url"] = url
                    if len(body) > len(item["highlights"][0]):
                        item["highlights"][0] = body
    docs = list(merged.values())
    idf = {k: math.log((len(docs) + 1) / (1 + sum(has_word(f"{d['title']} {d['highlights'][0]}", k) for d in docs))) + 1.0
           for k in kws}
    for d in docs:
        title = _norm_text(d["title"])
        text = f"{title} {_norm_text(d['highlights'][0])} {d['url'].lower()}"
        official_boost = 2.5 if _is_official(d["url"]) else 0.0
        rank_boost = 3.0 / (d["best_rank"] + 1)
        d["score"] = (d["seen"] * 1.5 + official_boost + rank_boost
                      + sum(idf[k] for k in kws if has_word(text, k))
                      + sum(idf[k] for k in kws if has_word(title, k))
                      + sum(2.0 for p in prs if p in text))
    return sorted(docs, key=lambda d: -d["score"])[:n * 2]
# ---------- downloading a page ----------

def _is_ui_boilerplate(text, link_chars=0, link_count=0):
    if link_count >= 3 and link_chars > len(text) * 0.45:
        return True
    if link_count >= 5 and len(text) > 100 and not any(p in text for p in (". ", "! ", "? ")):
        return True
    if len(re.findall(r"\[[^\]]{1,30}\]", text)) >= 3 and len(text) < 250:
        return True
    if text.count(" > ") >= 2 or text.count(" | ") >= 3:
        return True
    return False


def parse_blocks(raw_bytes, encoding=None, max_block_chars=800):
    """HTML -> list of text blocks: the page title, then headings, paragraphs, list items, table rows."""
    if not raw_bytes or not raw_bytes.strip():
        return []
    parser = lxml_html.HTMLParser(encoding=encoding) if encoding else None
    doc = lxml_html.fromstring(raw_bytes, parser=parser)
    title = " ".join((doc.findtext(".//title") or "").split())
    for bad in doc.xpath(
        "//script|//style|//nav|//header|//footer|//aside|//noscript|//form|"
        "//*[@role='navigation' or @role='banner' or @role='contentinfo' or @role='complementary' or @role='menu']|"
        "//*[@aria-hidden='true']"
    ):
        bad.drop_tree()
    _NAV_ATTR_RE = re.compile(
        r"(?:^|[-_\s])(?:mega[-_]?menu|navbar|sub[-_]?menu|dropdown[-_]?menu|site[-_]?header|site[-_]?footer|"
        r"breadcrumb|sidebar|cookie[-_]?banner|newsletter|social[-_]?share)(?:$|[-_\s])",
        re.I,
    )
    for el in list(doc.xpath("//*[@class or @id]")):
        if el.getparent() is None:
            continue
        if el.tag in ("html", "body", "main", "article"):
            continue
        attr = f"{el.get('class', '')} {el.get('id', '')}"
        if _NAV_ATTR_RE.search(attr):
            if el.xpath(".//main | .//article"):
                continue
            el.drop_tree()
    blocks = []
    for node in doc.iter(*BLOCK_TAGS):
        if any(anc.tag in BLOCK_TAGS for anc in node.iterancestors()):
            continue
        full_txt = " ".join(" ".join(node.itertext()).split())
        if len(full_txt) <= 3:
            continue
        links = node.xpath(".//a")
        link_chars = sum(len(" ".join(a.itertext()).split()) for a in links)
        if _is_ui_boilerplate(full_txt, link_chars, len(links)):
            continue
        blocks.append(full_txt[:max_block_chars] if max_block_chars else full_txt)
    return list(dict.fromkeys(b for b in [title, *blocks] if len(b) > 3))


def text_to_blocks(text):
    """Plain/markdown text (from the ddgs fallback) -> blocks."""
    text = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", text)
    out = []
    for line in text.splitlines():
        s = line.strip()[:800]
        if len(s) > 3 and not _is_ui_boilerplate(s):
            out.append(s)
    return list(dict.fromkeys(out))


_JUNK_MARKERS = (
    "welcome to reddit",
    "just a moment...",
    "security check",
    "checking your connection",
    "verify you are human",
    "attention required",
    "access denied",
    "enable javascript",
    "you have asked not to see",
    "some nudity or sexual content",
    "prove your humanity",
    "[ community ]",
)
def _is_junk_blocks(blocks):
    if not blocks:
        return True
    text = " ".join(blocks)
    low = text.lower()
    if len(blocks) <= 2 and len(text) < 250:
        return True
    if len(text) < 150:
        return True
    if any(m in low for m in (
        "this game contains content you have asked not to see",
        "some nudity or sexual content",
        "just a moment...",
        "checking your connection",
        "prove your humanity",
    )):
        return True
    if len(text) < 1500 and any(m in low for m in _JUNK_MARKERS):
        return True
    return False
def _find_chromium_and_profile():
    import shutil
    base_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    profile = os.path.join(base_dir, "Logic_Net_Browser_Profile")
    os.makedirs(profile, exist_ok=True)

    exe = None
    rel_paths = (
        ("BraveSoftware", "Brave-Browser", "Application", "brave.exe"),
        ("Google", "Chrome", "Application", "chrome.exe"),
        ("Microsoft", "Edge", "Application", "msedge.exe"),
        ("Opera", "opera.exe"),
        ("Opera", "launcher.exe"),
        ("Programs", "Opera", "opera.exe"),
        ("Programs", "Opera GX", "opera.exe"),
        ("Vivaldi", "Application", "vivaldi.exe"),
    )
    for env in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA"):
        base = os.environ.get(env, "")
        if not base:
            continue
        for parts in rel_paths:
            cand = os.path.join(base, *parts)
            if os.path.isfile(cand):
                exe = cand
                break
        if exe:
            break
    if not exe:
        for name in ("brave-browser", "brave", "google-chrome", "chromium", "chromium-browser", "microsoft-edge", "opera", "vivaldi"):
            found = shutil.which(name)
            if found:
                exe = found
                break
    return exe, profile


# ---------- hidden browser (Windows) ----------

def _browser_alive():
    try:
        return httpx.get(f"http://127.0.0.1:{CDP_PORT}/json/version", timeout=0.5, trust_env=False).is_success
    except Exception:
        return False


def _launch_hidden(exe, args):
    """Start the browser on an invisible desktop, inside a job object.

    Returns a function that closes the job, which kills every browser process.
    Windows also closes it by itself if this script dies.
    """
    import ctypes
    import subprocess
    from ctypes import wintypes as w

    class STARTUPINFO(ctypes.Structure):
        _fields_ = [("cb", w.DWORD), ("lpReserved", w.LPWSTR), ("lpDesktop", w.LPWSTR), ("lpTitle", w.LPWSTR)] + \
                   [(n, w.DWORD) for n in ("dwX", "dwY", "dwXSize", "dwYSize", "dwXCountChars",
                                           "dwYCountChars", "dwFillAttribute", "dwFlags")] + \
                   [("wShowWindow", w.WORD), ("cbReserved2", w.WORD), ("lpReserved2", ctypes.c_void_p),
                    ("hStdInput", w.HANDLE), ("hStdOutput", w.HANDLE), ("hStdError", w.HANDLE)]

    class PROCESS_INFORMATION(ctypes.Structure):
        _fields_ = [("hProcess", w.HANDLE), ("hThread", w.HANDLE),
                    ("dwProcessId", w.DWORD), ("dwThreadId", w.DWORD)]

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    user32.CreateDesktopW.restype = w.HANDLE
    user32.CloseDesktop.argtypes = [w.HANDLE]
    kernel32.CreateJobObjectW.restype = w.HANDLE
    kernel32.SetInformationJobObject.argtypes = [w.HANDLE, ctypes.c_int, ctypes.c_void_p, w.DWORD]
    kernel32.AssignProcessToJobObject.argtypes = [w.HANDLE, w.HANDLE]
    kernel32.ResumeThread.argtypes = [w.HANDLE]
    kernel32.TerminateProcess.argtypes = [w.HANDLE, w.UINT]
    kernel32.CloseHandle.argtypes = [w.HANDLE]

    desktop = user32.CreateDesktopW(HIDDEN_DESKTOP, None, None, 0, 0x10000000, None)
    if not desktop:
        raise ctypes.WinError(ctypes.get_last_error())
    job = kernel32.CreateJobObjectW(None, None)

    def close():
        kernel32.CloseHandle(job)
        user32.CloseDesktop(desktop)

    try:
        limits = (ctypes.c_byte * (144 if ctypes.sizeof(ctypes.c_void_p) == 8 else 112))()
        w.DWORD.from_buffer(limits, 16).value = 0x2000  # kill all processes when the job closes
        if not kernel32.SetInformationJobObject(job, 9, limits, len(limits)):
            raise ctypes.WinError(ctypes.get_last_error())

        si, pi = STARTUPINFO(), PROCESS_INFORMATION()
        si.cb = ctypes.sizeof(si)
        si.lpDesktop = HIDDEN_DESKTOP
        cmd = ctypes.create_unicode_buffer(subprocess.list2cmdline([exe, *args]))
        # 0x4 = start suspended, so no child process can escape the job
        if not kernel32.CreateProcessW(None, cmd, None, None, False, 0x4, None, None,
                                       ctypes.byref(si), ctypes.byref(pi)):
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            if not kernel32.AssignProcessToJobObject(job, pi.hProcess):
                error = ctypes.WinError(ctypes.get_last_error())
                kernel32.TerminateProcess(pi.hProcess, 1)
                raise error
            kernel32.ResumeThread(pi.hThread)
        finally:
            kernel32.CloseHandle(pi.hProcess)
            kernel32.CloseHandle(pi.hThread)
    except Exception:
        close()
        raise
    return close


def fetch_blocks_browser(urls, max_block_chars=800, max_polls=15, overall_timeout=10.0):
    """Single batched zendriver fallback for blocked/JS-only URLs. The browser is killed afterwards."""
    results = {}
    urls = list(dict.fromkeys(urls))
    if not urls or os.name != "nt":
        return results
    try:
        import zendriver as uc
    except Exception:
        return results
    exe, profile = _find_chromium_and_profile()
    if not exe:
        return results

    async def _fetch_one(browser, url):
        try:
            page = await browser.get(url, new_tab=True)
            for _ in range(max_polls):  # poll up to ~4.5s of sleeps by default, exit the instant content is ready
                await page.sleep(0.3)
                try:
                    title = (await page.evaluate("document.title") or "").lower()
                    if any(w in title for w in ("just a moment", "security check", "attention required")):
                        continue
                    body_len = await page.evaluate("document.body ? document.body.innerText.length : 0") or 0
                    if body_len >= 400:
                        break
                except Exception:
                    continue
            html = await page.evaluate("document.documentElement.outerHTML") or ""
            blocks = parse_blocks(html.encode("utf-8", errors="ignore"), encoding="utf-8", max_block_chars=max_block_chars)
            if not _is_junk_blocks(blocks):
                results[url] = blocks
        except Exception as e:
            if DEBUG:
                print(f"[search_net] browser failed {url}: {e}", file=sys.stderr)

    async def _run():
        import asyncio
        import shutil
        close_job = browser = None
        try:
            if not _browser_alive():
                # a killed browser would otherwise try to restore its old tabs
                for _rel in (
                    "Default/Sessions", "Default/Cache", "Default/Code Cache",
                    "Default/Service Worker", "Default/GPUCache",
                    "Default/DawnWebGPUCache", "Default/DawnGraphiteCache",
                    "Default/adblock_cache", "component_crx_cache",
                    "BrowserMetrics", "OnDeviceHeadSuggestModel",
                ):
                    shutil.rmtree(os.path.join(profile, _rel), ignore_errors=True)
                close_job = _launch_hidden(exe, [
                    f"--remote-debugging-port={CDP_PORT}",
                    f"--user-data-dir={profile}",
                    "--disable-extensions",
                    "--disk-cache-size=10485760",
                    "--media-cache-size=10485760",
                    "--disable-component-update",
                    "--disable-background-networking",
                    "--disable-application-cache",
                    "--disable-gpu-shader-disk-cache",
                    "--disable-session-crashed-bubble",
                    "--hide-crash-restore-bubble",
                    "--no-first-run",
                    "--no-default-browser-check",
                    "--disable-background-mode",
                    "--disable-background-timer-throttling",
                    "--disable-renderer-backgrounding",
                    "--disable-backgrounding-occluded-windows",
                    "about:blank",
                ])
                for _ in range(50):  # wait up to ~5s for the debug port
                    if _browser_alive():
                        break
                    await asyncio.sleep(0.1)
                else:
                    raise RuntimeError("hidden browser did not open its debug port")
            browser = await uc.start(host="127.0.0.1", port=CDP_PORT)
            await asyncio.wait_for(asyncio.gather(*(_fetch_one(browser, u) for u in urls)), timeout=overall_timeout)
        finally:
            if browser:
                try:
                    await asyncio.wait_for(browser.connection.send(uc.cdp.browser.close()), timeout=2.0)
                except Exception:
                    pass
            if close_job:
                close_job()

    try:
        asyncio.run(_run())
    except Exception as e:
        if DEBUG:
            print(f"[search_net] zendriver error: {e}", file=sys.stderr)
    return results


def fetch_blocks(url, timeout=None, max_block_chars=800):
    blocks = []
    try:
        r = httpx.get(url, headers=HEADERS, timeout=TIMEOUT if timeout is None else timeout, follow_redirects=True)
        r.raise_for_status()
        blocks = parse_blocks(r.content, encoding=r.encoding or "utf-8", max_block_chars=max_block_chars)
    except Exception:
        pass
    if _is_junk_blocks(blocks):
        return []
    return blocks

def fetch_all(urls, deadline=5.0):
    pool = ThreadPoolExecutor(max(len(urls), 1))
    futs = {pool.submit(fetch_blocks, u): i for i, u in enumerate(urls)}
    out = [[] for _ in urls]
    done, _ = wait(futs, timeout=deadline)
    for f in done:
        try:
            out[futs[f]] = f.result()
        except Exception:
            pass
    pool.shutdown(wait=False, cancel_futures=True)
    return out


# ---------- deciding which page answers the question ----------

def term_weights(all_blocks, kws):
    """A word found on every page tells us nothing; a word found on only a few pages is what separates them."""
    texts = [" ".join(b) for b in all_blocks if b]
    return {k: math.log((len(texts) + 1) / (1 + sum(has_word(t, k) for t in texts))) + 1.0 for k in kws}


def block_score(block, weights, prs=()):
    b_norm = _norm_text(block)
    return sum(w for k, w in weights.items() if has_word(b_norm, k)) + sum(2.5 for p in prs if p in b_norm)
def page_score(blocks, weights, prs=(), url="", search_rank=None):
    """Rare words the page contains, plus how many appear together in its best block (boost official sites, keep concise notices)."""
    text = " ".join(blocks)
    title_norm = _norm_text(blocks[0]) if blocks else ""
    matched = sum(1 for k in weights if has_word(text, k))
    coverage = sum(w for k, w in weights.items() if has_word(text, k))
    title_bonus = sum(w * w for k, w in weights.items() if has_word(title_norm, k))
    url_norm = _norm_text(url.replace("-", " ").replace("_", " ").replace("/", " ")) if url else ""
    url_bonus = sum(w * w for k, w in weights.items() if has_word(url_norm, k))
    score = coverage + 1.5 * title_bonus + 0.75 * url_bonus + 2 * max((block_score(b, weights, prs) for b in blocks), default=0)
    if weights:
        score *= (matched / len(weights))
    official = bool(url) and _is_official(url)
    if official:
        score *= 1.25
    if len(text) < (120 if official else 200):
        score *= 0.6
    if search_rank is not None:
        score += 1.5 / (search_rank + 1)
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
    valid_hits = [h for h in hits if not _is_pdf(h["url"]) and not _is_video(h["url"])]
    # Preserve search() IDF/phrase/official-domain ranking when picking candidates to fetch
    candidates = valid_hits[:fetch_pages]
    t_fetch = time.perf_counter()
    all_blocks = fetch_all([h["url"] for h in candidates], deadline=5.0)
    if DEBUG:
        print(f"[search_net] fetch_all: {time.perf_counter() - t_fetch:.2f}s ({sum(map(bool, all_blocks))}/{len(candidates)} ok)", file=sys.stderr)
    need = sum(map(bool, all_blocks)) < 3 or (all_blocks and not all_blocks[0])
    blocked_idx = []
    if need:
        seen_dom = set()
        for i, b in enumerate(all_blocks):
            if b:
                seen_dom.add(urlparse(candidates[i]["url"]).netloc.lower().removeprefix("www."))
        # Pick distinct domains first so browser fallback doesn't waste slots on duplicates
        for i, b in enumerate(all_blocks):
            if not b:
                dom = urlparse(candidates[i]["url"]).netloc.lower().removeprefix("www.")
                if dom not in seen_dom:
                    blocked_idx.append(i)
                    seen_dom.add(dom)
                if len(blocked_idx) == 4:
                    break
    browser_res = {}
    if blocked_idx:
        t_br = time.perf_counter()
        browser_res = fetch_blocks_browser([candidates[i]["url"] for i in blocked_idx])
        if DEBUG:
            print(f"[search_net] browser: {time.perf_counter() - t_br:.2f}s ({len(browser_res)}/{len(blocked_idx)} ok)", file=sys.stderr)
        for i in blocked_idx:
            u = candidates[i]["url"]
            if u in browser_res:
                all_blocks[i] = browser_res[u]
    weights = term_weights(all_blocks, kws)
    scored = sorted(((page_score(b, weights, prs, h["url"], h.get("best_rank")), h, b) for h, b in zip(candidates, all_blocks) if b),
                    key=lambda s: -s[0])
    pages, used, used_domains = [], set(), set()
    for score, hit, blocks in scored:
        domain = urlparse(hit["url"]).netloc.lower().removeprefix("www.")
        if domain in used_domains:
            continue
        rank = len(pages)
        if rank >= 1 and score < 0.15 * scored[0][0]:      # runner-up only counts if it is reasonably good
            break
        text = " ".join(blocks)
        pages.append({"title": hit["title"], "url": hit["url"],
                      "content": best_passages(blocks, weights, DEEP_CHARS if rank == 0 else SECOND_CHARS, prs),
                      "missing_terms": [k for k in kws if not has_word(text, k)]})
        used.add(hit["url"])
        used_domains.add(domain)
        if len(pages) == 3:
            break

    # everything else: the best line of the page if we downloaded it, else the search-engine snippet
    lines = {h["url"]: best_line(b, weights, prs) for h, b in zip(candidates, all_blocks) if b}
    others = [{"title": h["title"], "url": h["url"], "highlights": [lines.get(h["url"]) or " ".join(h["highlights"])]}
              for h in hits if h["url"] not in used]
    browser_sites = ", ".join(_host(u).removeprefix("www.") for u in browser_res)
    return {
        "query": query,
        "found_all_terms": f"{len(kws) - len(pages[0]['missing_terms'])}/{len(kws)}" if pages and kws else f"0/{len(kws)}",
        "Browser_used": browser_sites or "none",
        "pages": pages,
        "results": others,
        "pdf_links": [{"title": h["title"], "url": h["url"]} for h in hits if _is_pdf(h["url"])],
        "youtube_links": [{"title": h["title"], "url": h["url"]} for h in hits if _is_video(h["url"])],
    }


if __name__ == "__main__":
    query = " ".join(sys.argv[1:]).strip() or ""
    if not query and sys.stdin.isatty():
        try:
            query = input("Search query: ").strip()
        except (EOFError, KeyboardInterrupt):
            query = ""
    if not query:
        print("SCRIPT_ERROR: No query provided.", file=sys.stderr)
        sys.exit(1)
    try:
        print("SCRIPT_RESULT:", json.dumps(web_research(query), ensure_ascii=False), flush=True)
        os._exit(0)  # result is printed; don't wait for leftover downloads
    except Exception as e:
        print("SCRIPT_ERROR:", str(e))
        sys.exit(1)
