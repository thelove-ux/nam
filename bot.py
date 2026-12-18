#!/usr/bin/env python3
# bot.py — GitHub Actions Edition
"""Namasha comment bot.
Reads config.json automatically.
Usage:
  python bot.py            # runs auto()
  python bot.py capture    # only capture
"""

import asyncio
import json
import random
import re
import sys
import time
import urllib.parse
from pathlib import Path

try:
    import httpx
except ImportError:
    print("Missing httpx")
    sys.exit(1)

BASE = Path(__file__).parent
CAPTURE_FILE = BASE / "capture.json"
CAPTURE_BACKUP = BASE / "capture_backup.json"
COMMENT_FILE = BASE / "comment.txt"
CONFIG_FILE = BASE / "config.json"

CHARS = "ԖӜӕӗӘәӚӛӜӝӞӟӠӡӢӣӤӥӦӦӻӼӽӾӿԀԁԂԃԄԅԆԇԈԉԊԞԝԜԛԚԙԘԘԖԖԕԨԩԪԫԬԭԮԯԱՄՄՃՂՁՂՂՂՃՄՅՆՇՈՊաա՟՞՝՜՛՚ՙՖՕՔՔՓՒՑըըէէէըթժիլլխծկհձղղֆօքփւցրվվսռ֔֓֒չո"
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36"

# ============== CONFIG ==============
def load_config():
    if not CONFIG_FILE.exists():
        print("config.json not found")
        sys.exit(1)
    cfg = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
    cfg.setdefault("mode", "channel")
    cfg.setdefault("channel_url", "")
    cfg.setdefault("video_urls", [])
    cfg.setdefault("max_videos", 100)
    cfg.setdefault("comment_text", "I am sorry")
    cfg.setdefault("max_retries", 3)
    cfg.setdefault("comments_per_cookie_per_video", {})
    cfg.setdefault("concurrency", 1)
    return cfg

# ============== HELPERS ==============
def make_random(n=2048):
    return "".join(random.choice(CHARS) for _ in range(n))

def get_comment_text(cfg):
    """Returns the comment text from config, falling back to comment.txt or random."""
    text = (cfg.get("comment_text") or "").strip()
    if text:
        if len(text) < 2048:
            return text + make_random(2048 - len(text))
        return text
    if COMMENT_FILE.exists():
        t = COMMENT_FILE.read_text(encoding="utf-8").strip()
        if t:
            if len(t) < 2048:
                return t + make_random(2048 - len(t))
            return t
    return make_random(2048)

def find_cookie_files(max_n=10):
    files = []
    if (BASE / "cookies.json").exists():
        files.append(BASE / "cookies.json")
    for i in range(1, max_n + 1):
        p = BASE / f"cookies{i}.json"
        if p.exists():
            files.append(p)
    return files

def load_cookies_from(path):
    if not Path(path).exists():
        return {}
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
    except Exception:
        return {}
    if isinstance(raw, dict) and "cookies" in raw:
        raw = raw["cookies"]
    return {c["name"]: str(c["value"]) for c in raw if c.get("name")}

def cookies_to_pw(raw):
    out = []
    for c in raw:
        item = {
            "name": c["name"],
            "value": str(c["value"]),
            "domain": c["domain"],
            "path": c.get("path", "/"),
        }
        exp = c.get("expires") or c.get("expirationDate")
        if exp:
            if exp > 1e12:
                exp /= 1000
            item["expires"] = exp
        if c.get("httpOnly"):
            item["httpOnly"] = True
        if c.get("secure"):
            item["secure"] = True
        ss = str(c.get("sameSite", "")).lower()
        if ss in ("lax", "strict", "none"):
            item["sameSite"] = ss.capitalize()
        out.append(item)
    return out

# ============== EXTRACT FROM HTML ==============
def extract_token(html):
    for pat in [
        r'name="__RequestVerificationToken"\s+type="hidden"\s+value="([^"]+)"',
        r'name="__RequestVerificationToken"[^>]*value="([^"]+)"',
        r"name='__RequestVerificationToken'[^>]*value='([^']+)'",
        r'__RequestVerificationToken["\']\s*[:=]\s*["\']([^"\']+)',
    ]:
        m = re.search(pat, html)
        if m:
            return m.group(1)
    return None

def extract_video_id(html):
    for pat in [
        r'submitComment\?id=(\d+)',
        r'stats\.namasha\.com/visit\?id=(\d+)',
        r'"videoId"\s*:\s*"?(\d+)"?',
        r'"VideoId"\s*:\s*"?(\d+)"?',
        r'data-video-id="(\d+)"',
        r'data-videoid="(\d+)"',
    ]:
        m = re.search(pat, html)
        if m:
            return m.group(1)
    return None

# ============== BODY BUILDER ==============
def build_body(template, new_text):
    if not template:
        return json.dumps({"Text": new_text}, ensure_ascii=False), "application/json"
    try:
        data = json.loads(template)
        if isinstance(data, dict):
            for k, v in list(data.items()):
                if isinstance(v, str) and "test_capture" in v.lower():
                    data[k] = new_text
                    return json.dumps(data, ensure_ascii=False), "application/json"
            for k in ("Text", "text", "comment", "message"):
                if k in data:
                    data[k] = new_text
                    return json.dumps(data, ensure_ascii=False), "application/json"
    except json.JSONDecodeError:
        pass
    try:
        params = urllib.parse.parse_qs(template, keep_blank_values=True)
        for k in list(params.keys()):
            if params[k] and "test_capture" in params[k][0].lower():
                params[k] = [new_text]
                return urllib.parse.urlencode(params, doseq=True), "application/x-www-form-urlencoded"
        for k in ("Text", "text", "comment", "message"):
            if k in params:
                params[k] = [new_text]
                return urllib.parse.urlencode(params, doseq=True), "application/x-www-form-urlencoded"
    except Exception:
        pass
    return json.dumps({"Text": new_text}, ensure_ascii=False), "application/json"

# ============== CAPTURE DATA ==============
def build_capture_data(video_url, token, video_id):
    return {
        "url": f"https://www.namasha.com/submitComment?id={video_id}",
        "method": "POST",
        "headers": {
            "referer": video_url,
            "content-type": "application/x-www-form-urlencoded; charset=UTF-8",
            "x-requested-with": "XMLHttpRequest",
            "user-agent": UA,
            "accept": "*/*",
            "origin": "https://www.namasha.com",
        },
        "body": f"__RequestVerificationToken={token}&Text=test_capture_please_ignore&ParentId=",
    }

def save_capture(data):
    url = (data.get("url") or "").strip()
    body = (data.get("body") or "").strip()
    if "namasha.com/submitComment" not in url:
        print(f"❌ Refusing to save capture: not submitComment URL")
        print(f"   Got: {url[:120]}")
        return False
    if "__RequestVerificationToken=" not in body:
        print(f"❌ Refusing to save capture: no token in body")
        return False
    if not re.search(r"__RequestVerificationToken=[^&]{10,}", body):
        print(f"❌ Refusing to save capture: token too short")
        return False
    text = json.dumps(data, indent=2, ensure_ascii=False)
    CAPTURE_FILE.write_text(text, encoding="utf-8")
    CAPTURE_BACKUP.write_text(text, encoding="utf-8")
    print(f"✅ capture.json saved")
    print(f"   endpoint : {url}")
    print(f"   token    : {body[:60]}...")
    return True

async def test_endpoint(cap, cookies):
    body, ctype = build_body(cap.get("body"), "auto_test_ignore")
    ref = (cap.get("headers") or {}).get("referer") or "https://www.namasha.com/"
    headers = {
        "User-Agent": UA,
        "Referer": ref,
        "Origin": "https://www.namasha.com",
        "X-Requested-With": "XMLHttpRequest",
        "Content-Type": ctype,
    }
    if cookies.get(".csrf"):
        headers["X-CSRF-Token"] = cookies[".csrf"]
    try:
        async with httpx.AsyncClient(cookies=cookies, timeout=30.0) as client:
            r = await client.post(cap["url"], content=body, headers=headers)
            print(f"   Test: {r.status_code} | {r.text[:150]}")
            return r.status_code in (200, 201, 202, 204)
    except Exception as e:
        print(f"   Test failed: {e}")
        return False

# ============== SCRAPE / RESOLVE ==============
async def scrape_channel(channel_url, cookie_file):
    if "/v/" in channel_url:
        print(f"⚠️ WARNING: channel_url contains '/v/' — this is a VIDEO, not a channel!")
        print(f"   Scraping will only find related videos, not channel videos.")
    cookies = load_cookies_from(cookie_file)
    try:
        async with httpx.AsyncClient(
            cookies=cookies, timeout=30.0, follow_redirects=True, headers={"User-Agent": UA}
        ) as client:
            found = set()
            for page in range(1, 60):
                params = {} if page == 1 else {"page": page}
                r = await client.get(channel_url, params=params)
                if r.status_code != 200:
                    print(f"   page {page}: HTTP {r.status_code}")
                    break
                before = len(found)
                for m in re.finditer(r'/v/([A-Za-z0-9_-]{6,})', r.text):
                    found.add(m.group(1))
                new = len(found) - before
                print(f"   page {page}: +{new} (total {len(found)})")
                if new == 0:
                    break
                await asyncio.sleep(0.4)
            return list(found)
    except Exception as e:
        print(f"❌ channel scrape: {e}")
        return []

async def resolve_video_id(video_url, cookie_file):
    cookies = load_cookies_from(cookie_file)
    try:
        async with httpx.AsyncClient(
            cookies=cookies, timeout=30.0, follow_redirects=True, headers={"User-Agent": UA}
        ) as client:
            r = await client.get(video_url)
            if r.status_code == 200:
                return extract_video_id(r.text)
    except Exception:
        pass
    return None

# ============== CAPTURE ==============
async def capture_via_httpx(video_url, cookie_file):
    """Fast path: token + video_id from raw HTML"""
    cookies = load_cookies_from(cookie_file)
    try:
        async with httpx.AsyncClient(
            cookies=cookies, timeout=30.0, follow_redirects=True, headers={"User-Agent": UA}
        ) as client:
            r = await client.get(video_url)
            if r.status_code != 200:
                print(f"   HTTP {r.status_code}")
                return None, None
            html = r.text
            token = extract_token(html)
            video_id = extract_video_id(html)
            if token:
                print(f"   token: {token[:40]}... (len={len(token)})")
            if video_id:
                print(f"   video_id: {video_id}")
            return token, video_id
    except Exception as e:
        print(f"   httpx error: {e}")
        return None, None

async def capture_via_browser(video_url, cookie_file):
    """Fallback: use Playwright (bundled chromium works on GitHub)"""
    try:
        from playwright.async_api import async_playwright
    except ImportError:
        print("   playwright not installed")
        return None, None
    raw = json.loads(Path(cookie_file).read_text(encoding="utf-8"))
    if isinstance(raw, dict) and "cookies" in raw:
        raw = raw["cookies"]
    async with async_playwright() as p:
        browser = None
        try:
            browser = await p.chromium.launch(
                headless=True,
                args=["--no-sandbox", "--disable-dev-shm-usage", "--disable-gpu"],
            )
            print("   using bundled chromium")
        except Exception as e:
            for channel in ("msedge", "chrome"):
                try:
                    browser = await p.chromium.launch(headless=True, channel=channel)
                    print(f"   using {channel}")
                    break
                except Exception:
                    continue
        if not browser:
            print(f"   no browser available: {e}")
            return None, None
        try:
            ctx = await browser.new_context(user_agent=UA)
            await ctx.add_cookies(cookies_to_pw(raw))
            page = await ctx.new_page()
            await page.goto(video_url, wait_until="domcontentloaded", timeout=60000)
            await page.wait_for_timeout(4000)
            html = await page.content()
            token = extract_token(html)
            video_id = extract_video_id(html)
            if token:
                print(f"   token: {token[:40]}...")
            if video_id:
                print(f"   video_id: {video_id}")
            await browser.close()
            return token, video_id
        except Exception as e:
            print(f"   browser error: {e}")
            try:
                await browser.close()
            except Exception:
                pass
            return None, None

async def do_capture(cfg, cookie_files):
    """Try httpx first, browser fallback. Save valid capture.json."""
    video_url = None
    if cfg["mode"] == "channel" and cfg["channel_url"]:
        print(f"Fetching channel to find first video...")
        hashes = await scrape_channel(cfg["channel_url"], cookie_files[0])
        if not hashes:
            print("❌ No videos from channel")
            return False
        video_url = f"https://www.namasha.com/v/{hashes[0]}"
    elif cfg["mode"] in ("video", "videos") and cfg["video_urls"]:
        video_url = cfg["video_urls"][0]
    if not video_url:
        print("❌ No video URL to capture")
        return False
    print(f"\n   Capturing from: {video_url}")
    cf = cookie_files[0]
    cookies = load_cookies_from(cf)
    # Try 1: httpx
    print("   [1/2] httpx...")
    token, video_id = await capture_via_httpx(video_url, cf)
    if token and video_id:
        data = build_capture_data(video_url, token, video_id)
        if save_capture(data):
            if await test_endpoint(data, cookies):
                return True
    print("   ⚠️ Test failed, trying browser...")
    # Try 2: browser
    print("   [2/2] browser...")
    token, video_id = await capture_via_browser(video_url, cf)
    if token and video_id:
        data = build_capture_data(video_url, token, video_id)
        if save_capture(data):
            if await test_endpoint(data, cookies):
                return True
    # Last resort: partial
    if video_id and not token:
        token, _ = await capture_via_httpx(video_url, cf)
    if token and not video_id:
        video_id = await resolve_video_id(video_url, cf)
    if token and video_id:
        data = build_capture_data(video_url, token, video_id)
        if save_capture(data):
            return True
    print("❌ Capture failed")
    return False

# ============== FETCH TOKEN PER COOKIE ==============
async def fetch_token(cookie_file, video_url):
    cookies = load_cookies_from(cookie_file)
    if not cookies:
        return None
    try:
        async with httpx.AsyncClient(
            cookies=cookies, timeout=30.0, follow_redirects=True, headers={"User-Agent": UA}
        ) as client:
            r = await client.get(video_url)
            if r.status_code != 200:
                return None
            return extract_token(r.text)
    except Exception:
        return None

# ============== SEND ==============
async def run_send(cookie_file, total, cap, concurrency, cfg):
    cookies = load_cookies_from(cookie_file)
    if not cookies:
        print(f"⚠️ No cookies in {cookie_file.name}")
        return 0, 0
    video_url = (cap.get("headers") or {}).get("referer") or "https://www.namasha.com/"
    # Fresh token
    fresh = await fetch_token(cookie_file, video_url)
    body_tmpl = cap.get("body") or ""
    if fresh:
        body_tmpl = re.sub(
            r"__RequestVerificationToken=[^&]*",
            f"__RequestVerificationToken={fresh}",
            body_tmpl,
        )
    endpoint = cap["url"]
    parsed = urllib.parse.urlparse(endpoint)
    headers = {
        "User-Agent": UA,
        "Accept": "application/json, */*",
        "Origin": f"{parsed.scheme}://{parsed.netloc}",
        "Referer": video_url,
        "X-Requested-With": "XMLHttpRequest",
    }
    csrf = cookies.get(".csrf")
    if csrf:
        headers["X-CSRF-Token"] = csrf
        headers["X-CSRFToken"] = csrf
    comment = get_comment_text(cfg)
    body_str, ctype = build_body(body_tmpl, comment)
    body_bytes = body_str.encode("utf-8") if isinstance(body_str, str) else body_str
    post_headers = {"Content-Type": ctype}
    print(f"   [{cookie_file.name}] {total} @ conc={concurrency}")
    success = fail = done = 0
    lock = asyncio.Lock()
    sem = asyncio.Semaphore(concurrency)
    start = time.monotonic()
    first_err = {"logged": False}
    timeout = httpx.Timeout(20.0, connect=5.0)
    limits = httpx.Limits(
        max_connections=min(concurrency + 100, 3000),
        max_keepalive_connections=min(concurrency, 2000),
    )
    async with httpx.AsyncClient(
        cookies=cookies, headers=headers, timeout=timeout, limits=limits, follow_redirects=False
    ) as client:
        async def do_one(_):
            nonlocal success, fail, done
            async with sem:
                try:
                    r = await client.post(endpoint, content=body_bytes, headers=post_headers)
                    ok = r.status_code in (200, 201, 202, 204)
                    if not ok:
                        async with lock:
                            if not first_err["logged"]:
                                first_err["logged"] = True
                                print(f"      ⚠️ First error: {r.status_code} | {r.text[:150]}")
                except Exception as e:
                    ok = False
                    async with lock:
                        if not first_err["logged"]:
                            first_err["logged"] = True
                            print(f"      ⚠️ First exception: {str(e)[:100]}")
                async with lock:
                    if ok:
                        success += 1
                    else:
                        fail += 1
                    done += 1
                    if done % 100 == 0 or done == total:
                        el = time.monotonic() - start
                        rate = done / el if el > 0 else 0
                        print(
                            f"   [{cookie_file.name}] {done}/{total} | ✅{success} ❌{fail} | {rate:.0f}/s"
                        )
        await asyncio.gather(*(do_one(i) for i in range(total)))
    el = time.monotonic() - start
    rate = total / el if el > 0 else 0
    print(f"   {cookie_file.name}: ✅{success} ❌{fail} in {el:.1f}s ({rate:.0f}/s)")
    return success, fail

# ============== AUTO ==============
async def auto():
    cfg = load_config()
    print("=" * 60)
    print("Namasha Bot — Auto")
    print("=" * 60)
    print(json.dumps(cfg, indent=2, ensure_ascii=False))
    print("=" * 60)
    cookie_files = find_cookie_files()
    if not cookie_files:
        print("❌ No cookie files")
        sys.exit(1)
    print(f"   Cookies: {[f.name for f in cookie_files]}")

    # --- Capture ---
    cap = None
    if CAPTURE_FILE.exists():
        try:
            cap = json.loads(CAPTURE_FILE.read_text(encoding="utf-8"))
            if "namasha.com/submitComment" not in (cap.get("url") or ""):
                print(f"\n⚠️ Existing capture invalid, re-capturing...")
                cap = None
            else:
                print(f"\n✅ Using existing capture: {cap['url']}")
        except Exception:
            cap = None
    if not cap:
        print(f"\n{'═' * 60}")
        print("   CAPTURE")
        print(f"{'═' * 60}")
        ok = await do_capture(cfg, cookie_files)
        if not ok:
            print("❌ Capture failed, aborting")
            sys.exit(1)
        cap = json.loads(CAPTURE_FILE.read_text(encoding="utf-8"))

    # --- Videos ---
    video_urls = []
    if cfg["mode"] == "channel":
        if not cfg["channel_url"]:
            print("❌ channel_url missing")
            sys.exit(1)
        print(f"\n{'═' * 60}")
        print(f"   FETCHING CHANNEL: {cfg['channel_url']}")
        print(f"{'═' * 60}")
        hashes = await scrape_channel(cfg["channel_url"], cookie_files[0])
        if not hashes:
            print("❌ No videos found")
            sys.exit(1)
        n = min(cfg["max_videos"], len(hashes))
        video_urls = [f"https://www.namasha.com/v/{h}" for h in hashes[:n]]
        print(f"\n✅ Selected {len(video_urls)} of {len(hashes)} videos")
    elif cfg["mode"] == "video":
        video_urls = cfg["video_urls"][:1]
    elif cfg["mode"] == "videos":
        video_urls = cfg["video_urls"][: cfg["max_videos"]]

    if not video_urls:
        print("❌ No video URLs")
        sys.exit(1)

    # --- Randomize order (so failures pick a random next video) ---
    random.shuffle(video_urls)

    # --- Jobs ---
    jobs = []
    for cf in cookie_files:
        n = cfg["comments_per_cookie_per_video"].get(cf.name, 0)
        if n > 0:
            jobs.append((cf, n))
    if not jobs:
        print("❌ No jobs — check comments_per_cookie_per_video")
        sys.exit(1)

    # --- Plan ---
    total_per_video = sum(n for _, n in jobs)
    grand_total = len(video_urls) * total_per_video
    print(f"\n{'═' * 60}")
    print(f"   PLAN")
    print(f"{'═' * 60}")
    print(f"   Videos        : {len(video_urls)}")
    print(f"   Cookies       : {len(jobs)}")
    print(f"   Per video     : {total_per_video} comments")
    print(f"   Grand total   : {grand_total} comments")
    print(f"   Concurrency   : {cfg['concurrency']} per cookie")
    print(f"   Max retries   : {cfg['max_retries']} consecutive failures")
    print(f"{'═' * 60}")

    # --- Run with retry logic ---
    total_s = 0
    total_f = 0
    consecutive_failures = 0
    overall_start = time.monotonic()

    for idx, video_url in enumerate(video_urls, 1):
        print(f"\n{'═' * 60}")
        print(f"   VIDEO {idx}/{len(video_urls)}: {video_url}")
        print(f"{'═' * 60}")

        video_id = await resolve_video_id(video_url, cookie_files[0])
        if not video_id:
            print(f"   ❌ Could not resolve video ID, skipping (counts as failure)")
            consecutive_failures += 1
            if consecutive_failures >= cfg["max_retries"]:
                print(f"\n❌ {consecutive_failures} consecutive failures. Stopping until next 8h run.")
                sys.exit(1)
            continue

        print(f"   video_id: {video_id}")
        cap_v = dict(cap)
        cap_v["url"] = f"https://www.namasha.com/submitComment?id={video_id}"
        cap_v["headers"] = dict(cap.get("headers") or {})
        cap_v["headers"]["referer"] = video_url

        tasks = [run_send(cf, n, cap_v, cfg["concurrency"], cfg) for cf, n in jobs]
        results = await asyncio.gather(*tasks)
        s = sum(r[0] for r in results)
        f = sum(r[1] for r in results)
        total_s += s
        total_f += f

        print(f"\n   Video {idx} done: ✅{s} ❌{f}")

        if s > 0:
            # At least one comment succeeded for this video → reset failure counter
            consecutive_failures = 0
        else:
            # No comment succeeded for this video
            consecutive_failures += 1
            print(f"   ⚠️ Consecutive failures: {consecutive_failures}/{cfg['max_retries']}")
            if consecutive_failures >= cfg["max_retries"]:
                print(f"\n❌ {consecutive_failures} consecutive failures. Stopping until next 8h run.")
                sys.exit(1)

        if idx < len(video_urls):
            print(f"   ⏭️ Next video in 2s...")
            await asyncio.sleep(2)

    overall_el = time.monotonic() - overall_start
    print(f"\n{'═' * 60}")
    print(f"   ALL DONE")
    print(f"   ✅ Success : {total_s}")
    print(f"   ❌ Failed  : {total_f}")
    print(f"   ⏱️ Duration: {overall_el:.0f}s ({overall_el / 60:.1f}min)")
    if overall_el > 0:
        print(f"   Rate      : {total_s / overall_el:.1f} success/s")
    print(f"{'═' * 60}")

if __name__ == "__main__":
    args = sys.argv[1:] if len(sys.argv) > 1 else ["auto"]
    cmd = args[0]
    if cmd in ("auto", "run", ""):
        asyncio.run(auto())
    elif cmd == "capture":
        cfg = load_config()
        asyncio.run(do_capture(cfg, find_cookie_files()))
    else:
        print(f"Unknown command: {cmd}")
        print("Usage: python bot.py [auto|capture]")
        sys.exit(1)
        
