"""
Swiper crawler (revised)

Setup:
    pip install requests beautifulsoup4 lxml phonenumbers playwright
    playwright install chromium

Environment variables:
    TARGET_URL       single site to crawl (otherwise targets.csv is used)
    CRAWLER_CONTACT  your email, shown in the User-Agent so site owners can reach you
    DEFAULT_REGION   fallback country code for local numbers, e.g. NG, US, GB, DE
"""
import csv
import heapq
import itertools
import json
import os
import random
import re
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import unquote, urldefrag, urljoin, urlparse
from urllib.robotparser import RobotFileParser

import phonenumbers
import requests
from bs4 import BeautifulSoup
from playwright.sync_api import sync_playwright, TimeoutError as PlaywrightTimeout

MAX_PAGES = 25
MAX_WORKERS = 3
REQUEST_TIMEOUT = 15
MAX_JS_PAGES = 5

CONTACT = os.getenv("CRAWLER_CONTACT", "you@example.com")
USER_AGENT = f"SwiperBot/1.0 (+contact: {CONTACT})"
DEFAULT_REGION = os.getenv("DEFAULT_REGION", "US").upper()

HEADERS = {
    "User-Agent": USER_AGENT,
    "Accept": "text/html,application/xhtml+xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en;q=0.9,de;q=0.7",
}

# Used to pick the right parsing region for local-format numbers (e.g. 0151 1234567)
TLD_REGIONS = {
    "de": "DE", "ng": "NG", "uk": "GB", "us": "US", "ca": "CA", "au": "AU",
    "fr": "FR", "nl": "NL", "es": "ES", "it": "IT", "ie": "IE", "za": "ZA",
    "in": "IN", "at": "AT", "ch": "CH",
}

EMAIL_REGEX = re.compile(r"[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}")
BAD_EMAIL_TLDS = {"png", "jpg", "jpeg", "gif", "svg", "webp", "css", "js", "woff", "woff2"}
BAD_EMAIL_DOMAINS = {"example.com", "domain.com", "sentry.io", "wixpress.com"}
ROLE_LOCALS = {
    "info", "contact", "hello", "hi", "office", "sales", "support", "admin", "team",
    "marketing", "press", "mail", "service", "kontakt", "enquiries", "hr", "jobs",
}

GENERIC_UI_LABELS = {
    "impressum", "datenschutz", "cookie", "cookies", "menü", "menu", "login",
    "privacy", "terms", "contact", "kontakt", "home", "startseite", "mehr", "more",
}

SKIP_EXTENSIONS = (
    ".pdf", ".jpg", ".jpeg", ".png", ".gif", ".svg", ".webp", ".ico",
    ".mp4", ".mp3", ".zip", ".tar", ".gz", ".css", ".js", ".xml", ".json",
    ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx",
)

# Pages that actually hold business contact details
PRIORITY_KEYWORDS = (
    "contact", "kontakt", "impressum", "imprint", "about", "ueber", "uber",
    "team", "staff", "people", "leadership", "company", "phone", "telefon",
)

BLOCKED_RESOURCE_TYPES = {"image", "media", "font", "stylesheet"}

OUTPUT_JSON = Path("data.json")
OUTPUT_CSV = Path("contacts_export.csv")
TARGETS_CSV = Path("targets.csv")


# --------------------------------------------------------------------------
# Input
# --------------------------------------------------------------------------
def get_seed_urls() -> list[str]:
    env_url = os.getenv("TARGET_URL", "").strip()
    if env_url:
        return [env_url]

    seeds, seen = [], set()
    if TARGETS_CSV.exists():
        print("[INFO] Reading bulk URLs from targets.csv...")
        with open(TARGETS_CSV, mode="r", encoding="utf-8", errors="ignore") as f:
            for row in csv.reader(f):
                for cell in row:
                    cell = cell.strip()
                    if cell.startswith(("http://", "https://")) and cell not in seen:
                        seen.add(cell)
                        seeds.append(cell)
    return seeds


def guess_region(domain: str) -> str:
    tld = domain.lower().rsplit(".", 1)[-1]
    return TLD_REGIONS.get(tld, DEFAULT_REGION)


# --------------------------------------------------------------------------
# robots.txt + fetching
# --------------------------------------------------------------------------
_robots_cache: dict[str, RobotFileParser] = {}


def allowed_by_robots(url: str) -> bool:
    p = urlparse(url)
    origin = f"{p.scheme}://{p.netloc}"
    rp = _robots_cache.get(origin)
    if rp is None:
        rp = RobotFileParser()
        try:
            r = requests.get(origin + "/robots.txt", headers=HEADERS, timeout=REQUEST_TIMEOUT)
            if r.status_code == 200:
                rp.parse(r.text.splitlines())
                rp.modified()
            elif r.status_code in (401, 403):
                rp.disallow_all = True
            else:
                rp.allow_all = True
        except requests.RequestException:
            rp.allow_all = True
        _robots_cache[origin] = rp
    return rp.can_fetch(USER_AGENT, url)


def normalize_link(base_url: str, href: str, allowed_domain: str) -> str | None:
    if not href or href.startswith(("mailto:", "tel:", "javascript:", "#")):
        return None
    clean, _ = urldefrag(urljoin(base_url, href.strip()))
    parsed = urlparse(clean)
    if parsed.scheme not in ("http", "https"):
        return None
    # removeprefix (not lstrip): lstrip("www.") strips characters, not the prefix
    if parsed.netloc.lower().removeprefix("www.") != allowed_domain.lower().removeprefix("www."):
        return None
    if parsed.path.lower().endswith(SKIP_EXTENSIONS):
        return None
    return clean.rstrip("/")


def is_challenge_page(html: str) -> bool:
    head = html[:3000].lower()
    return any(w in head for w in ("just a moment", "attention required", "access denied"))


def looks_like_js_shell(html: str) -> bool:
    soup = BeautifulSoup(html, "lxml")
    for tag in soup(["script", "style", "noscript"]):
        tag.decompose()
    return len(soup.get_text(" ", strip=True)) < 250


def _retry_wait(resp: requests.Response) -> float:
    try:
        return min(float(resp.headers.get("Retry-After", "5")), 30.0)
    except ValueError:
        return 5.0


def fetch_page(url: str) -> tuple[str, str | None, str]:
    """Returns (url, html, status). status: ok | js | blocked | robots | skip | error"""
    if not allowed_by_robots(url):
        return (url, None, "robots")

    time.sleep(random.uniform(1.0, 2.0))  # polite delay per request
    resp = None
    for attempt in range(2):
        try:
            resp = requests.get(url, headers=HEADERS, timeout=REQUEST_TIMEOUT)
        except requests.RequestException:
            return (url, None, "error")
        if resp.status_code in (429, 503) and attempt == 0:
            time.sleep(_retry_wait(resp))  # back off and retry once
            continue
        break

    if resp.status_code in (401, 403, 429, 503):
        return (url, None, "blocked")  # the site said no: skip it, don't work around it
    if resp.status_code != 200 or "text/html" not in resp.headers.get("Content-Type", "").lower():
        return (url, None, "skip")

    html = resp.text
    if is_challenge_page(html):
        return (url, None, "blocked")
    if looks_like_js_shell(html):
        return (url, html, "js")
    return (url, html, "ok")


# --------------------------------------------------------------------------
# Extraction
# --------------------------------------------------------------------------
def parse_single_phone(raw: str, region: str) -> tuple[str, str] | None:
    """Validate one number. Returns (E.164, international display) or None."""
    try:
        num = phonenumbers.parse(raw.strip(), region)
    except phonenumbers.NumberParseException:
        return None
    if not phonenumbers.is_valid_number(num):
        return None
    fmt = phonenumbers.PhoneNumberFormat
    return phonenumbers.format_number(num, fmt.E164), phonenumbers.format_number(num, fmt.INTERNATIONAL)


def extract_phones_from_text(text: str, region: str) -> list[tuple[str, str]]:
    """Find real, valid phone numbers in free text (no more dates/IDs/prices)."""
    out, seen = [], set()
    for m in phonenumbers.PhoneNumberMatcher(text, region, leniency=phonenumbers.Leniency.VALID):
        fmt = phonenumbers.PhoneNumberFormat
        e164 = phonenumbers.format_number(m.number, fmt.E164)
        if e164 not in seen:
            seen.add(e164)
            out.append((e164, phonenumbers.format_number(m.number, fmt.INTERNATIONAL)))
    return out


def clean_email(raw: str) -> str | None:
    e = raw.strip().strip(".,;:").lower()
    if not EMAIL_REGEX.fullmatch(e):
        return None
    domain = e.partition("@")[2]
    if domain.rsplit(".", 1)[-1] in BAD_EMAIL_TLDS or domain in BAD_EMAIL_DOMAINS:
        return None  # e.g. logo@2x.png
    return e


def is_usable_name(candidate: str) -> bool:
    txt = re.sub(r"\s+", " ", candidate or "").strip()
    if not (2 <= len(txt) <= 80):
        return False
    low = txt.lower()
    if low in GENERIC_UI_LABELS or low.startswith(("tel:", "mailto:", "http", "www.")):
        return False
    return len(re.sub(r"\D", "", txt)) <= len(txt) * 0.5


def find_local_name(el, fallback_title: str) -> str:
    """Looks at the element and up to 2 parents for a clean heading."""
    scopes, curr = [el], el
    for _ in range(2):
        if curr is not None and getattr(curr, "parent", None) is not None:
            curr = curr.parent
            scopes.append(curr)
    for scope in scopes:
        if scope is None or getattr(scope, "name", None) in ("body", "html", "main"):
            continue
        heading = scope.find(["h1", "h2", "h3", "h4", "strong"])
        if heading:
            txt = re.sub(r"\s+", " ", heading.get_text(" ", strip=True)).strip()
            if is_usable_name(txt):
                return txt
    return fallback_title if is_usable_name(fallback_title) else "Listing"


def extract_jsonld(soup: BeautifulSoup) -> list[tuple[str, str, str]]:
    """Structured data many sites publish: (name, telephone, email)."""
    found = []
    for s in soup.find_all("script", type="application/ld+json"):
        try:
            data = json.loads(s.string or "")
        except (json.JSONDecodeError, TypeError):
            continue
        stack = [data]
        while stack:
            item = stack.pop()
            if isinstance(item, list):
                stack.extend(item)
            elif isinstance(item, dict):
                tel, mail = item.get("telephone"), item.get("email")
                if tel or mail:
                    found.append((str(item.get("name", "")), str(tel or ""), str(mail or "")))
                stack.extend(v for v in item.values() if isinstance(v, (dict, list)))
    return found


def score_link(link: str) -> int:
    path = urlparse(link).path.lower()
    return sum(k in path for k in PRIORITY_KEYWORDS)


def parse_page(html: str, source_url: str, allowed_domain: str, region: str) -> tuple[list[dict], list[str]]:
    soup = BeautifulSoup(html, "lxml")
    title = (soup.title.string or "").strip() if soup.title else ""
    title = title if is_usable_name(title) else "Listing"

    # 1. Collect links FIRST, from the whole page (nav/footer hold the Contact/Impressum links)
    links, seen_links = [], set()
    for a in soup.find_all("a", href=True):
        link = normalize_link(source_url, a["href"], allowed_domain)
        if link and link not in seen_links:
            seen_links.add(link)
            links.append(link)

    contacts: list[dict] = []
    seen_phones: set[str] = set()
    seen_emails: set[str] = set()

    def add_phone(name: str, e164: str, display: str):
        if e164 in seen_phones:
            return
        seen_phones.add(e164)
        contacts.append({"name": (name.strip() or title)[:100], "email": "", "email_type": "",
                         "phone": display, "phone_e164": e164, "source": source_url})

    def add_email(name: str, raw: str):
        email = clean_email(raw)
        if not email or email in seen_emails:
            return
        seen_emails.add(email)
        local = email.partition("@")[0]
        contacts.append({"name": (name.strip() or title)[:100], "email": email,
                         "email_type": "role" if local in ROLE_LOCALS else "named",
                         "phone": "", "phone_e164": "", "source": source_url})

    # 2. Structured data (before scripts are removed)
    for name, tel, mail in extract_jsonld(soup):
        parsed = parse_single_phone(tel, region) if tel else None
        if parsed:
            add_phone(name, *parsed)
        if mail:
            add_email(name, mail)

    # 3. Remove only non-visible junk. header/footer/nav are KEPT: that is where
    #    most sites put their phone number and email.
    for tag in soup(["script", "style", "noscript", "svg", "template"]):
        tag.decompose()

    # 4. Direct tel: and mailto: links
    for a in soup.find_all("a", href=True):
        href = a["href"].strip()
        low = href.lower()
        if low.startswith("tel:"):
            parsed = parse_single_phone(unquote(href[4:]), region)
            if parsed:
                add_phone(find_local_name(a, a.get_text(" ", strip=True)), *parsed)
        elif low.startswith("mailto:"):
            add_email(find_local_name(a, a.get_text(" ", strip=True)),
                      unquote(href[7:].split("?")[0]))

    # 5. Compact blocks, so each number stays tied to its own heading
    for node in soup.find_all(["li", "tr", "article", "p", "address", "div", "span"]):
        txt = re.sub(r"\s+", " ", node.get_text(" ", strip=True)).strip()
        if not txt or len(txt) > 260:
            continue
        for e164, display in extract_phones_from_text(txt, region):
            if e164 not in seen_phones:
                add_phone(find_local_name(node, title), e164, display)

    # 6. Anything left in the visible page text
    page_text = re.sub(r"\s+", " ", soup.get_text(" ", strip=True)).strip()
    for e164, display in extract_phones_from_text(page_text, region):
        add_phone(title, e164, display)
    for raw in EMAIL_REGEX.findall(page_text):
        add_email(title, raw)

    return contacts, links


# --------------------------------------------------------------------------
# JS rendering (only for pages that are genuinely empty without JavaScript)
# --------------------------------------------------------------------------
def render_js_pages(urls: list[str], allowed_domain: str, region: str) -> list[dict]:
    contacts = []
    urls = [u for u in urls if allowed_by_robots(u)][:MAX_JS_PAGES]
    if not urls:
        return contacts

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(user_agent=USER_AGENT, viewport={"width": 1280, "height": 720})
        page = context.new_page()
        page.route("**/*", lambda route: route.abort()
                   if route.request.resource_type in BLOCKED_RESOURCE_TYPES else route.continue_())

        for url in urls:
            try:
                time.sleep(random.uniform(1.0, 2.0))
                page.goto(url, wait_until="domcontentloaded", timeout=25000)
                try:
                    page.wait_for_load_state("networkidle", timeout=6000)
                except PlaywrightTimeout:
                    pass
                html = page.content()
                if is_challenge_page(html):
                    print(f"[PW] {url} is behind a challenge page, skipping")
                    continue
                found, _ = parse_page(html, url, allowed_domain, region)
                contacts.extend(found)
                print(f"[PW] {url} -> {len(found)} items")
            except Exception as err:
                print(f"[PW WARN] {url}: {err}")
        browser.close()
    return contacts


# --------------------------------------------------------------------------
# Crawl
# --------------------------------------------------------------------------
def spider_site(seed_url: str) -> tuple[list[dict], int]:
    print(f"\n[INFO] Crawling: {seed_url}")
    seed = seed_url.rstrip("/")
    domain = urlparse(seed).netloc
    region = guess_region(domain)

    counter = itertools.count()
    heap = [(0, next(counter), seed)]  # best pages (contact/impressum/team...) get crawled first
    queued = {seed}
    visited: set[str] = set()
    js_urls: list[str] = []
    all_contacts: list[dict] = []
    seen_keys: set[str] = set()

    def add_contacts(records: list[dict]):
        for rec in records:
            key = rec["phone_e164"] or rec["email"]
            if key and key not in seen_keys:
                seen_keys.add(key)
                all_contacts.append(rec)

    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as executor:
        while heap and len(visited) < MAX_PAGES:
            batch = []
            while heap and len(batch) < MAX_WORKERS and len(visited) + len(batch) < MAX_PAGES:
                _, _, url = heapq.heappop(heap)
                batch.append(url)
                visited.add(url)

            futures = [executor.submit(fetch_page, u) for u in batch]
            for fut in as_completed(futures):
                url, html, status = fut.result()
                if status in ("blocked", "robots"):
                    print(f"[SKIP] {url} ({status})")
                if not html:
                    continue
                contacts, links = parse_page(html, url, domain, region)
                add_contacts(contacts)
                print(f"[HTTP] {url} -> {len(contacts)} items, {len(links)} links")
                for link in links:
                    if link not in queued:
                        queued.add(link)
                        heapq.heappush(heap, (-score_link(link), next(counter), link))
                if status == "js":
                    js_urls.append(url)

    if js_urls:
        print(f"[INFO] Rendering {min(len(js_urls), MAX_JS_PAGES)} JS-only page(s)...")
        add_contacts(render_js_pages(js_urls, domain, region))

    return all_contacts, len(visited)


def main() -> None:
    seeds = get_seed_urls()
    if not seeds:
        print("[INFO] No target URLs found via TARGET_URL or targets.csv.")
        return

    combined, seen_keys, total_pages = [], set(), 0
    for seed in seeds:
        contacts, crawled = spider_site(seed)
        total_pages += crawled
        for rec in contacts:
            key = rec["phone_e164"] or rec["email"]
            if key and key not in seen_keys:
                seen_keys.add(key)
                combined.append(rec)

    payload = {
        "last_updated": datetime.now(timezone.utc).isoformat(),
        "scraped_urls": seeds,
        "pages_crawled": total_pages,
        "total_records": len(combined),
        "contacts": combined,
    }
    OUTPUT_JSON.write_text(json.dumps(payload, indent=2), encoding="utf-8")

    with open(OUTPUT_CSV, mode="w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(["Name", "Email", "Email Type", "Phone", "Phone E164", "Source"])
        for c in combined:
            writer.writerow([c["name"], c["email"], c["email_type"], c["phone"], c["phone_e164"], c["source"]])

    print(f"\n[SUCCESS] Crawled {total_pages} pages across {len(seeds)} site(s).")
    print(f"[SUCCESS] Saved {len(combined)} unique contacts to data.json and contacts_export.csv.")


if __name__ == "__main__":
    main()
