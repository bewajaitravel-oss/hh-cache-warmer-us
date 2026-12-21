#!/usr/bin/env python3
"""HorizonHugo cache warmer for the QUIC.cloud PoPs in America (run from GitHub Actions).

Same logic as the n8n "Cache Warmer v2" workflow (w2UsxQutHOaUkUu8), which warms the Europe PoP:
- desktop  : every sitemap URL with a desktop User-Agent, one page every 5 s
- mobile   : every sitemap URL with a mobile User-Agent, one page every 5 s
- pictures : reads the desktop HTML of every page (1 s apart), then requests every image found,
             3 in parallel with an 800 ms pause, stopping at the deadline.

Only public URLs are requested. No secret or token is needed.
Usage: python warm.py desktop|mobile|pictures   (env MAX_PAGES / MAX_IMAGES = 0 for all, a small number to test)
"""
import gzip
import json
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.request
from collections import Counter
from datetime import datetime, timezone

SITE = "https://horizonhugo.com"
SITEMAP_INDEX = SITE + "/sitemap_index.xml"
UA_DESKTOP = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
              "Chrome/131.0.0.0 Safari/537.36 HorizonCacheWarmer")
UA_MOBILE = ("Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 (KHTML, like Gecko) "
             "Chrome/131.0.0.0 Mobile Safari/537.36 HorizonCacheWarmer")
ACCEPT_HTML = "text/html,application/xhtml+xml"
ACCEPT_IMG = "image/avif,image/webp,image/apng,image/svg+xml,image/*,*/*;q=0.8"
PAGE_PAUSE = 5.0          # seconds between two page visits (spares the origin server)
HTML_PAUSE = 1.0          # seconds between two HTML reads in the pictures job
IMG_WORKERS = 3
IMG_PAUSE = 0.8
DEADLINE_MIN = 53         # the GitHub job is killed at 58 min
MAX_PAGES = int(os.environ.get("MAX_PAGES", "0"))
REGION = os.environ.get("REGION", "US")  # Notion "Région" value; another runner (e.g. Brazil) sets its own
MAX_IMAGES = int(os.environ.get("MAX_IMAGES", "0"))
IMG_RE = re.compile(r"https?://horizonhugo\.com/wp-content/uploads/[^\x00-\x20\"'<>(),\\]+"
                    r"\.(?:avif|webp|jpe?g|png|gif)(?![A-Za-z0-9])", re.I)
START = time.time()


def get(url, ua, accept):
    """GET and read the full response (a HEAD gives false cache hits). Returns (status, headers, body)."""
    # Accept-Encoding: gzip like a browser. Without it the CDN sends the full page (~630 KB instead of ~85 KB)
    # and every byte counts against the QUIC.cloud bandwidth quota.
    req = urllib.request.Request(url, headers={"User-Agent": ua, "Accept": accept, "Accept-Encoding": "gzip"})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            h = {k.lower(): v for k, v in r.headers.items()}
            body = r.read()
            if h.get("content-encoding", "").lower() == "gzip":
                body = gzip.decompress(body)
            return r.status, h, body
    except urllib.error.HTTPError as e:
        return e.code, {k.lower(): v for k, v in e.headers.items()}, b""
    except Exception as e:  # network error / timeout
        return 0, {"error": str(e)[:120]}, b""


def sitemap_urls():
    _, _, idx = get(SITEMAP_INDEX, UA_DESKTOP, "application/xml")
    maps = re.findall(r"<sitemap>\s*<loc>([^<]+)</loc>", idx.decode("utf-8", "ignore")) or [SITEMAP_INDEX]
    seen, urls = set(), []
    for sm in maps:
        _, _, xml = get(sm.replace("&amp;", "&").strip(), UA_DESKTOP, "application/xml")
        for u in re.findall(r"<url>\s*<loc>([^<]+)</loc>", xml.decode("utf-8", "ignore")):
            u = u.strip().replace("&amp;", "&")
            if u.startswith(SITE) and u not in seen:
                seen.add(u)
                urls.append(u)
        time.sleep(0.5)
    return urls[:MAX_PAGES] if MAX_PAGES > 0 else urls


def is_hit(h):
    return "hit" in h.get("x-qc-cache", "").lower() or "hit" in h.get("x-litespeed-cache", "").lower()


def report(job, total, hit, miss, errors, pops, extra=None):
    """Print the summary, add it to the GitHub run page, and save it as JSON
    in results/YYYY-MM/ (read each week by the n8n workflow "Cache Warmer USA - Import Notion")."""
    minutes = round((time.time() - START) / 60, 1)
    pop_text = ", ".join(f"{k} ({v})" for k, v in pops.most_common()) or "inconnu"
    warnings = [i for items in (extra or {}).values() for i in items]
    lines = [
        f"**{total} {'images' if job == 'pictures' else 'adresses du sitemap'}** ({job}, GitHub Actions).",
        "",
        f"- Déjà en cache CDN : {hit}",
        f"- Remises en cache : {miss}",
        f"- Erreurs : {len(errors)}",
        f"- Durée : {minutes} min",
        f"- Point de présence (PoP) réchauffé : {pop_text}",
    ]
    for title, items in (extra or {}).items():
        if items:
            lines += ["", f"## {title}"] + [f"- {i}" for i in items[:50]]
            if len(items) > 50:
                lines.append(f"- … et {len(items) - 50} autres")
    if errors:
        lines += ["", "## Erreurs"] + [f"- {e}" for e in errors[:50]]
        if len(errors) > 50:
            lines.append(f"- … et {len(errors) - 50} autres")
    text = "\n".join(lines)
    print(text)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as f:
            f.write(text + "\n")

    now = datetime.now(timezone.utc)
    cache = {"desktop": "Desktop", "mobile": "Mobile", "pictures": "Pictures"}[job]
    if errors:
        status = "Attention" if job == "pictures" else "Erreurs"
    else:
        status = "Attention" if warnings else "OK"
    result = {
        "region": REGION,
        "cache": cache,
        "date": now.isoformat(timespec="seconds"),
        "title": f"{REGION} — {cache} — passage du {now.strftime('%Y-%m-%d %H:%M')} UTC",
        "status": status,
        "pages": total,
        "hit": hit,
        "miss": miss,
        "errors": len(errors),
        "durationMin": minutes,
        "pop": pop_text,
        "markdown": text,
    }
    # One folder per month: the GitHub API lists at most 1,000 files per folder.
    folder = os.path.join("results", now.strftime("%Y-%m"))
    os.makedirs(folder, exist_ok=True)
    path = os.path.join(folder, f"{now.strftime('%Y-%m-%d-%H%M')}-{REGION}-{job}.json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, indent=1)
    print(f"Saved {path}")


def warm_pages(job):
    ua = UA_MOBILE if job == "mobile" else UA_DESKTOP
    urls = sitemap_urls()
    hit = miss = 0
    errors, nocache, pops = [], [], Counter()
    deadline = START + DEADLINE_MIN * 60
    skipped = []
    for i, u in enumerate(urls):
        if time.time() > deadline:
            skipped = urls[i:]
            break
        code, h, _ = get(u, ua, ACCEPT_HTML)
        if not code or code >= 400:
            errors.append(f"{code or h.get('error', 'no response')} - {u}")
        else:
            hit, miss = (hit + 1, miss) if is_hit(h) else (hit, miss + 1)
            pops[h.get("x-qc-pop", "unknown")] += 1
            if "no-cache" in h.get("x-litespeed-cache-control", "").lower():
                nocache.append(u)
        time.sleep(PAGE_PAUSE)
    report(job, len(urls), hit, miss, errors, pops,
           {"Pages que LiteSpeed refuse de mettre en cache": nocache, "Non visitées (limite de temps atteinte)": skipped})


def warm_pictures():
    pages = sitemap_urls()
    found = set()
    for u in pages:
        code, _, body = get(u, UA_DESKTOP, ACCEPT_HTML)
        if code == 200:
            html = body.decode("utf-8", "ignore").replace("\\/", "/").replace("&amp;", "&")
            found.update(IMG_RE.findall(html))
        time.sleep(HTML_PAUSE)
    images = sorted(found)
    if MAX_IMAGES > 0:
        images = images[:MAX_IMAGES]
    deadline = START + DEADLINE_MIN * 60
    lock = threading.Lock()
    state = {"next": 0, "hit": 0, "miss": 0, "skipped": 0}
    errors, pops = [], Counter()

    def worker():
        while True:
            with lock:
                if state["next"] >= len(images):
                    return
                url = images[state["next"]]
                state["next"] += 1
            if time.time() > deadline:
                with lock:
                    state["skipped"] += 1
                continue
            code, h, _ = get(url, UA_DESKTOP, ACCEPT_IMG)
            with lock:
                if not code or code >= 400:
                    errors.append(f"{code or h.get('error', 'no response')} - {url}")
                else:
                    state["hit" if is_hit(h) else "miss"] += 1
                    pops[h.get("x-qc-pop", "unknown")] += 1
            time.sleep(IMG_PAUSE)

    threads = [threading.Thread(target=worker) for _ in range(IMG_WORKERS)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    report("pictures", len(images), state["hit"], state["miss"], errors, pops,
           {"Non traitées (limite de temps atteinte)": [f"{state['skipped']} images"] if state["skipped"] else []})
    print(f"(images found in the HTML of {len(pages)} pages)")


if __name__ == "__main__":
    job = (sys.argv[1] if len(sys.argv) > 1 else "").lower()
    if job in ("desktop", "mobile"):
        warm_pages(job)
    elif job == "pictures":
        warm_pictures()
    else:
        sys.exit("usage: python warm.py desktop|mobile|pictures")
