"""Local web page scraper reusing search_net's httpx + hidden zendriver pipeline."""
import asyncio
import os
import re
import shutil
import sys
from urllib.parse import urlparse

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

from search_net import (
    CDP_PORT,
    _browser_alive,
    _find_chromium_and_profile,
    _launch_hidden,
    fetch_blocks,
    fetch_blocks_browser,
)

HTTP_TIMEOUT = 10.0
BROWSER_MAX_POLLS = 30
BROWSER_TIMEOUT = 25.0
REDDIT_MAX_EXPAND_ROUNDS = 5

_REDDIT_COMMENT_URL_RE = re.compile(r"/r/[^/]+/comments/[^/]+", re.I)


def _is_reddit_thread(url):
    try:
        p = urlparse(url)
        host = (p.hostname or "").lower()
        return (host == "reddit.com" or host.endswith(".reddit.com")) and bool(
            _REDDIT_COMMENT_URL_RE.search(p.path or "")
        )
    except Exception:
        return False


def _scrape_reddit_thread(url):
    """Render a Reddit thread in the hidden browser, wait for shreddit-comments, expand replies, and format."""
    if os.name != "nt":
        return []
    try:
        import zendriver as uc
    except Exception:
        return []
    exe, profile = _find_chromium_and_profile()
    if not exe:
        return []

    async def _run():
        close_job = browser = None
        try:
            if not _browser_alive():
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
                for _ in range(50):
                    if _browser_alive():
                        break
                    await asyncio.sleep(0.1)
                else:
                    raise RuntimeError("hidden browser did not open its debug port")

            browser = await uc.start(host="127.0.0.1", port=CDP_PORT)
            page = await browser.get(url, new_tab=True)

            # Wait for post AND initial comments (up to ~12s)
            saw_post = False
            post_wait = 0
            for _ in range(40):
                await page.sleep(0.3)
                try:
                    title = (await page.evaluate("document.title") or "").lower()
                    if any(w in title for w in ("just a moment", "security check", "attention required")):
                        continue
                    sc = await page.evaluate("document.querySelectorAll('shreddit-comment').length") or 0
                    has_post = await page.evaluate("!!document.querySelector('shreddit-post')")
                    if sc > 0:
                        break
                    if has_post:
                        saw_post = True
                        post_wait += 1
                        if post_wait >= 10:  # ~3s after post appeared with 0 comments (might genuinely have none)
                            break
                except Exception:
                    continue

            if not saw_post and (await page.evaluate("document.querySelectorAll('shreddit-comment').length") or 0) == 0:
                return []

            # Expand "more replies" / "view more comments" buttons & scroll for lazy comments
            expected = await page.evaluate(
                "parseInt(document.querySelector('shreddit-post')?.getAttribute('comment-count') || '0', 10)"
            ) or 0
            for _ in range(REDDIT_MAX_EXPAND_ROUNDS):
                cur = await page.evaluate("document.querySelectorAll('shreddit-comment').length") or 0
                clicked = await page.evaluate("""
                    (() => {
                        let n = 0;
                        for (const btn of document.querySelectorAll('button')) {
                            const t = (btn.innerText || '').trim().toLowerCase();
                            if (/\\b(\\d+\\s+more\\s+repl|more\\s+replies|view\\s+more\\s+comments)\\b/.test(t)) {
                                btn.click();
                                n++;
                            }
                        }
                        window.scrollTo(0, document.body.scrollHeight);
                        return n;
                    })()
                """) or 0
                await page.sleep(1.2)
                after = await page.evaluate("document.querySelectorAll('shreddit-comment').length") or 0
                if clicked == 0 and after == cur:
                    break
                if expected and after >= expected:
                    break

            data = await page.evaluate("""
                (() => {
                    const p = document.querySelector('shreddit-post');
                    const post = p ? {
                        title: p.getAttribute('post-title') || document.title,
                        author: p.getAttribute('author') || '[deleted]',
                        score: p.getAttribute('score') || '?',
                        subreddit: p.getAttribute('subreddit-prefixed-name') || '',
                        comment_count: p.getAttribute('comment-count') || '?',
                        body: (p.querySelector('[slot="text-body"]')?.innerText || '').replace(/\\nRead more\\s*$/i, '').trim(),
                    } : {
                        title: document.title,
                        author: '?',
                        score: '?',
                        subreddit: '',
                        comment_count: '?',
                        body: '',
                    };
                    const comments = [...document.querySelectorAll('shreddit-comment')].map(c => ({
                        author: c.getAttribute('author') || '[deleted]',
                        score: c.getAttribute('score') || '?',
                        depth: parseInt(c.getAttribute('depth') || '0', 10),
                        text: (c.querySelector('[slot="comment"]')?.innerText || '').trim(),
                    })).filter(c => c.text.length > 0);
                    return JSON.stringify({post, comments});
                })()
            """)
            import json
            parsed = json.loads(data) if isinstance(data, str) else (data or {})
            post = parsed.get("post") or {}
            comments = parsed.get("comments") or []

            blocks = []
            header = f"{post.get('title', '').strip()}"
            meta_parts = [x for x in (post.get("subreddit"), f"by {post.get('author')}" if post.get("author") else "", f"score {post.get('score')}", f"{post.get('comment_count')} comments") if x]
            if meta_parts:
                header += " (" + " | ".join(meta_parts) + ")"
            if header:
                blocks.append(header)
            if post.get("body"):
                blocks.append(post["body"])
            blocks.append(f"--- COMMENTS ({len(comments)} loaded) ---")
            for c in comments:
                indent = "  " * min(max(int(c.get("depth", 0)), 0), 8)
                text = " ".join(c["text"].splitlines()).strip()
                blocks.append(f"{indent}[{c['author']} | {c['score']} pts]: {text}")
            return blocks
        finally:
            if browser:
                try:
                    await asyncio.wait_for(browser.connection.send(uc.cdp.browser.close()), timeout=2.0)
                except Exception:
                    pass
            if close_job:
                close_job()

    try:
        return asyncio.run(asyncio.wait_for(_run(), timeout=BROWSER_TIMEOUT))
    except Exception:
        return []


def scrape_blocks(url):
    if _is_reddit_thread(url):
        blocks = _scrape_reddit_thread(url)
        if blocks:
            return blocks
    blocks = fetch_blocks(url, timeout=HTTP_TIMEOUT, max_block_chars=None)
    if not blocks:
        browser_res = fetch_blocks_browser(
            [url],
            max_block_chars=None,
            max_polls=BROWSER_MAX_POLLS,
            overall_timeout=BROWSER_TIMEOUT,
        )
        blocks = browser_res.get(url, [])
    return blocks


def fetch_url(url):
    try:
        blocks = scrape_blocks(url)
        if blocks:
            print(blocks[0])
            if len(blocks) > 1:
                print("\n".join(blocks[1:]))
        else:
            print("No content found.")
    except Exception as e:
        print(f"Error: {e}")


if __name__ == "__main__":
    if len(sys.argv) != 2:
        print("Usage: python scrape_site.py <url>")
        sys.exit(1)
    fetch_url(sys.argv[1])
