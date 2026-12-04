import csv
import json
import os
import random
import re
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import unquote, urldefrag, urljoin, urlparse

import requests
from bs4 import BeautifulSoup
from playwright.sync_api import sync_playwright, TimeoutError as PlaywrightTimeout

MAX_PAGES = 20
MAX_WORKERS = 5
REQUEST_TIMEOUT = 15

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/128.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "de-DE,de;q=0.9,en-US;q=0.8,en;q=0.7",
}

EMAIL_REGEX = re.compile(r"[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}")
# 7-15 digits total. Optional leading "(" and "+", then digits separated by spaces (incl. non-breaking),
# dashes (incl. unicode dashes), dots, slashes or parens. Must not sit inside a longer word/number.
PHONE_REGEX = re.compile(
    r"(?<![\w+])\(?\+?\d(?:[ \t\u00a0().\u2010-\u2015/-]*\d){6,14}(?!\d)"
)

REVEAL_KEYWORDS = (
    "nummer", "telefon", "anzeigen", "show", "reveal", "phone", "number", "sichtbar", "freischalten"
)

GENERIC_UI_LABELS = {
    "impressum", "datenschutz", "cookie", "cookies", "menü", "menu", "login",
    "privacy", "terms", "contact", "kontakt", "home", "startseite", "mehr", "more"
}

SKIP_EXTENSIONS = (
    ".pdf", ".jpg", ".jpeg", ".png", ".gif", ".svg", ".webp", ".ico",
    ".mp4", ".mp3", ".zip", ".tar", ".gz", ".css", ".js", ".xml", ".json",
    ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx",
)

PRIORITY_KEYWORDS = (
    "contact", "team", "about", "staff", "people", "directory", "branche",
    "number", "numbers", "phone", "telefon", "sms", "receive", "country", "free"
)

BLOCKED_DOMAINS = (
    "google-analytics.com", "googletagmanager.com", "doubleclick.net",
    "facebook.net", "connect.facebook.net", "hotjar.com", "segment.io",
    "mixpanel.com", "clarity.ms", "ads-twitter.com", "tiktok.com",
)
BLOCKED_RESOURCE_TYPES = {"image", "media", "font", "stylesheet"}

OUTPUT_JSON = Path("data.json")
OUTPUT_CSV = Path("contacts_export.csv")
TARGETS_CSV = Path("targets.csv")


def get_seed_urls() -> list[str]:
    env_url = os.getenv("TARGET_URL", "").strip()
    if env_url:
        return [env_url]

    seeds = []
    seen = set()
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


def get_random_proxy() -> dict | None:
    raw_list = os.getenv("PROXY_LIST", "").strip()
    if not raw_list:
        return None
    proxies = [p.strip() for p in raw_list.split(",") if p.strip()]
    if not proxies:
        return None
    parsed = urlparse(random.choice(proxies))
    cfg = {"server": f"{parsed.scheme}://{parsed.hostname}:{parsed.port}"}
    if parsed.username:
        cfg["username"] = parsed.username
    if parsed.password:
        cfg["password"] = parsed.password
    return cfg


def normalize_link(base_url: str, href: str, allowed_domain: str) -> str | None:
    if not href or href.startswith(("mailto:", "tel:", "javascript:", "#")):
        return None
    joined = urljoin(base_url, href.strip())
    clean, _ = urldefrag(joined)
    parsed = urlparse(clean)
    if parsed.scheme not in ("http", "https"):
        return None
    if parsed.netloc.lower().lstrip("www.") != allowed_domain.lower().lstrip("www."):
        return None
    if parsed.path.lower().endswith(SKIP_EXTENSIONS):
        return None
    return clean.rstrip("/")


def looks_like_js_or_blocked(html: str) -> bool:
    soup = BeautifulSoup(html, "lxml")
    title = (soup.title.string or "").lower() if soup.title else ""
    if any(w in title for w in ("just a moment", "attention required", "access denied", "cloudflare")):
        return True
    for tag in soup(["script", "style", "noscript"]):
        tag.decompose()
    return len(soup.get_text(" ", strip=True)) < 250


def fetch_fast(url: str) -> tuple[str, str | None, bool]:
    time.sleep(random.uniform(0.2, 0.6))
    try:
        resp = requests.get(url, headers=HEADERS, timeout=REQUEST_TIMEOUT)
        content_type = resp.headers.get("Content-Type", "").lower()
        if resp.status_code in (403, 429, 503):
            return (url, None, True)
        if resp.status_code != 200 or "text/html" not in content_type:
            return (url, None, False)
        html = resp.text
        if looks_like_js_or_blocked(html):
            return (url, html, True)
        return (url, html, False)
    except requests.RequestException:
        return (url, None, True)


def clean_phone_match(raw: str) -> tuple[str, str] | None:
    """Returns (formatted_phone, digits_only) if valid, else None.

    formatted_phone is normalised to an optional leading "+" followed by digit
    groups separated by single spaces, e.g. "+49 171 1234567" or "030 123456".
    digits_only is always exactly the digits of formatted_phone, so de-duplication
    on digits works the same whether it is computed here or from the stored string.
    """
    # tel: links are often URL-encoded ("%20", "%2B") and may start with "tel:" or "//"
    cleaned = re.sub(r"\s+", " ", unquote(raw or "")).strip()
    cleaned = re.sub(r"^(?:tel:)?/*", "", cleaned, flags=re.IGNORECASE)

    # Drop extensions / pauses ("+49 30 123456;ext=12", "030 123456 x45") so they don't become digits
    cleaned = re.split(r"[;,]", cleaned, maxsplit=1)[0]
    cleaned = re.sub(r"(?i)\s*(?:ext\.?|x)\s*\d+\s*$", "", cleaned).strip()

    # Unify unicode dashes, then reject anything that still has letters or odd symbols
    cleaned = re.sub(r"[\u2010-\u2015]", "-", cleaned)
    if re.search(r"[^\d\s+().\-/]", cleaned):
        return None

    # Dates (15.01.2024, 15/01/2024, 01-15-2024, 2024-01-15) are not phone numbers
    if re.match(
        r"(?:(?:0?[1-9]|[12]\d|3[01])[./-](?:0?[1-9]|[12]\d|3[01])[./-](?:\d{4}|\d{2})"
        r"|\d{4}[./-](?:0?[1-9]|1[0-2])[./-](?:0?[1-9]|[12]\d|3[01]))(?![\d./-])",
        cleaned,
    ):
        return None

    # Leading "(" / spaces (e.g. "(+49) 171 ..." or "(030) 123456") are formatting only
    cleaned = cleaned.lstrip("( ")

    # International access prefix "00" is the same as "+"
    if cleaned.startswith("00"):
        cleaned = "+" + cleaned[2:]
    international = cleaned.startswith("+")

    # "+49 (0) 171 ..." -> the (0) is a national trunk digit and must not count as a digit
    if international:
        cleaned = re.sub(r"\(\s*0\s*\)", " ", cleaned)

    # Every run of separators (space, dash, dot, slash, parens, stray plus) becomes one space
    cleaned = re.sub(r"\D+", " ", cleaned).strip()
    formatted = ("+" if international else "") + cleaned

    digits = re.sub(r"\D", "", formatted)
    if not (7 <= len(digits) <= 15):
        return None
    if len(set(digits)) <= 1:
        return None
    return formatted, digits


def extract_phones_from_text(text: str) -> list[tuple[str, str]]:
    results = []
    seen_digits = set()
    for match in PHONE_REGEX.findall(text):
        parsed = clean_phone_match(match)
        if not parsed:
            continue
        cleaned, digits = parsed
        if digits not in seen_digits:
            seen_digits.add(digits)
            results.append((cleaned, digits))
    return results


def is_usable_name(candidate: str) -> bool:
    txt = re.sub(r"\s+", " ", candidate or "").strip()
    if not (2 <= len(txt) <= 80):
        return False
    low = txt.lower()
    if low in GENERIC_UI_LABELS or low.startswith(("tel:", "mailto:", "http", "www.")):
        return False
    # Reject strings that are mostly digits/punctuation
    digits = len(re.sub(r"\D", "", txt))
    if digits > len(txt) * 0.5:
        return False
    return True


def find_local_name(el, fallback_title: str) -> str:
    """Checks the element and up to 2 parent levels for a clean listing heading/name."""
    candidates = [el]
    curr = el
    for _ in range(2):
        if curr and getattr(curr, "parent", None):
            curr = curr.parent
            candidates.append(curr)

    for scope in candidates:
        if not scope or getattr(scope, "name", None) in ("body", "html", "main"):
            continue
        heading = scope.find(["h1", "h2", "h3", "h4", "strong"])
        if heading:
            txt = re.sub(r"\s+", " ", heading.get_text(" ", strip=True)).strip()
            if is_usable_name(txt):
                return txt
    return fallback_title if is_usable_name(fallback_title) else "Listing"


def parse_page(html: str, source_url: str, allowed_domain: str) -> tuple[list[dict], list[str]]:
    soup = BeautifulSoup(html, "lxml")
    title = (soup.title.string or "").strip() if soup.title else "Listing"

    if any(w in title.lower() for w in ("just a moment", "attention required", "cloudflare")):
        print(f"[BLOCKED] Cloudflare/WAF challenge on {source_url}")
        return [], []

    for tag in soup(["script", "style", "noscript", "svg", "template", "header", "footer", "nav"]):
        tag.decompose()

    links = []
    seen_links = set()
    for a in soup.find_all("a", href=True):
        link = normalize_link(source_url, a["href"], allowed_domain)
        if link and link not in seen_links:
            seen_links.add(link)
            if any(k in link.lower() for k in PRIORITY_KEYWORDS):
                links.insert(0, link)
            else:
                links.append(link)

    contacts = []
    seen_phones_on_page = set()
    seen_emails_on_page = set()

    def add_phone(name: str, phone: str, digits: str):
        if digits in seen_phones_on_page:
            return
        seen_phones_on_page.add(digits)
        contacts.append({
            "name": (name.strip() or title)[:100],
            "email": "",
            "phone": phone.strip(),
            "source": source_url,
        })

    def add_email(name: str, email: str):
        norm_mail = email.strip().lower()
        if not norm_mail or norm_mail in seen_emails_on_page:
            return
        seen_emails_on_page.add(norm_mail)
        contacts.append({
            "name": (name.strip() or title)[:100],
            "email": email.strip(),
            "phone": "",
            "source": source_url,
        })

    # 1. Direct tel: and mailto: links
    for a in soup.find_all("a", href=True):
        href = a["href"].strip()
        label = find_local_name(a, a.get_text(" ", strip=True))
        if href.lower().startswith("tel:"):
            parsed_tel = clean_phone_match(href[4:])
            if parsed_tel:
                add_phone(label, parsed_tel[0], parsed_tel[1])
        elif href.lower().startswith("mailto:"):
            mail = href[7:].split("?")[0].strip()
            add_email(label, mail)

    # 2. Compact listing blocks so each phone stays tied to its local heading
    for node in soup.find_all(["div", "li", "tr", "article", "p", "span"]):
        raw_txt = re.sub(r"\s+", " ", node.get_text(" ", strip=True)).strip()
        if not raw_txt or len(raw_txt) > 260:
            continue
        for phone, digits in extract_phones_from_text(raw_txt):
            if digits not in seen_phones_on_page:
                add_phone(find_local_name(node, title), phone, digits)

    # 3. Remaining visible phones/emails on page
    visible_text = re.sub(r"\s+", " ", soup.get_text(" ", strip=True)).strip()
    for phone, digits in extract_phones_from_text(visible_text):
        add_phone(title, phone, digits)

    for email in EMAIL_REGEX.findall(visible_text):
        add_email(title, email)

    return contacts, links


def spider_with_playwright(seed_urls: list[str], allowed_domain: str, already_visited: set, max_pw_pages: int = 10) -> tuple[list[dict], int]:
    contacts = []
    crawled = 0
    queue = deque(seed_urls)
    pw_visited = set()
    proxy_config = get_random_proxy()

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True, proxy=proxy_config)
        context = browser.new_context(
            user_agent=HEADERS["User-Agent"],
            viewport={"width": 1280, "height": 720},
            locale="de-DE",
        )
        context.add_init_script(
            "Object.defineProperty(navigator, 'webdriver', {get: () => undefined})"
        )
        page = context.new_page()

        def block_heavy_assets(route):
            req = route.request
            if req.resource_type in BLOCKED_RESOURCE_TYPES or any(d in req.url for d in BLOCKED_DOMAINS):
                return route.abort()
            return route.continue_()

        page.route("**/*", block_heavy_assets)

        while queue and crawled < max_pw_pages:
            url = queue.popleft()
            if url in pw_visited:
                continue
            pw_visited.add(url)
            crawled += 1

            try:
                time.sleep(random.uniform(0.8, 1.8))
                page.goto(url, wait_until="domcontentloaded", timeout=25000)
                try:
                    page.wait_for_load_state("networkidle", timeout=6000)
                except PlaywrightTimeout:
                    pass
                page.mouse.wheel(0, random.randint(400, 900))
                time.sleep(random.uniform(0.5, 1.0))

                # Safely click up to 8 visible phone/number reveal controls per page
                clickables = page.locator("button, a, [role='button']")
                clicked_count = 0
                for i in range(min(clickables.count(), 40)):
                    if clicked_count >= 8:
                        break
                    item = clickables.nth(i)
                    try:
                        if not item.is_visible():
                            continue
                        label = (
                            (item.inner_text(timeout=500) or "") + " " +
                            (item.get_attribute("aria-label") or "") + " " +
                            (item.get_attribute("title") or "")
                        ).lower()
                        if any(k in label for k in REVEAL_KEYWORDS):
                            item.click(timeout=1500)
                            clicked_count += 1
                            time.sleep(0.4)
                    except Exception:
                        continue
                if clicked_count:
                    time.sleep(0.8)

                html = page.content()
                found_contacts, links = parse_page(html, url, allowed_domain)
                contacts.extend(found_contacts)
                print(f"[PW] {url} -> {len(found_contacts)} items, {len(links)} links (clicked {clicked_count})")

                for link in links:
                    if link not in pw_visited and link not in already_visited and link not in queue:
                        queue.append(link)
            except Exception as err:
                print(f"[PW WARN] Failed on {url}: {err}")

        browser.close()

    return contacts, crawled


def spider_site(seed_url: str) -> tuple[list[dict], int]:
    print(f"\n[INFO] Crawling: {seed_url}")
    allowed_domain = urlparse(seed_url).netloc
    queue = deque([seed_url.rstrip("/")])
    visited = set()
    js_fallback_urls = []
    all_contacts = []
    global_seen_phones = set()
    global_seen_emails = set()

    def add_contacts(records: list[dict]):
        for rec in records:
            phone_digits = re.sub(r"\D", "", rec.get("phone", ""))
            email_norm = (rec.get("email") or "").strip().lower()
            if phone_digits:
                if phone_digits in global_seen_phones:
                    continue
                global_seen_phones.add(phone_digits)
                all_contacts.append(rec)
            elif email_norm:
                if email_norm in global_seen_emails:
                    continue
                global_seen_emails.add(email_norm)
                all_contacts.append(rec)

    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as executor:
        while queue and len(visited) < MAX_PAGES:
            batch = []
            while queue and len(batch) < MAX_WORKERS and (len(visited) + len(batch)) < MAX_PAGES:
                nxt = queue.popleft()
                if nxt not in visited:
                    visited.add(nxt)
                    batch.append(nxt)

            if not batch:
                break

            futures = [executor.submit(fetch_fast, u) for u in batch]
            for fut in as_completed(futures):
                url, html, needs_js = fut.result()
                if html:
                    contacts, links = parse_page(html, url, allowed_domain)
                    add_contacts(contacts)
                    print(f"[HTTP] {url} -> {len(contacts)} items, {len(links)} links")
                    for link in links:
                        if link not in visited and link not in queue:
                            queue.append(link)
                if needs_js and url not in js_fallback_urls:
                    js_fallback_urls.append(url)

    total_crawled = len(visited)

    if js_fallback_urls:
        print(f"[INFO] Running Playwright fallback on {len(js_fallback_urls)} URL(s)...")
        pw_contacts, pw_crawled = spider_with_playwright(
            js_fallback_urls[:5], allowed_domain, visited, max_pw_pages=10
        )
        add_contacts(pw_contacts)
        total_crawled = max(total_crawled, pw_crawled)

    return all_contacts, total_crawled


def main() -> None:
    seeds = get_seed_urls()
    if not seeds:
        print("[INFO] No target URLs found via Vercel or targets.csv.")
        return

    combined_contacts = []
    global_seen_phones = set()
    global_seen_emails = set()
    total_pages_crawled = 0

    for seed in seeds:
        contacts, crawled = spider_site(seed)
        total_pages_crawled += crawled
        for rec in contacts:
            phone_digits = re.sub(r"\D", "", rec.get("phone", ""))
            email_norm = (rec.get("email") or "").strip().lower()
            if phone_digits:
                if phone_digits not in global_seen_phones:
                    global_seen_phones.add(phone_digits)
                    combined_contacts.append(rec)
            elif email_norm:
                if email_norm not in global_seen_emails:
                    global_seen_emails.add(email_norm)
                    combined_contacts.append(rec)

    payload = {
        "last_updated": datetime.now(timezone.utc).isoformat(),
        "scraped_urls": seeds,
        "pages_crawled": total_pages_crawled,
        "total_records": len(combined_contacts),
        "contacts": combined_contacts,
    }
    OUTPUT_JSON.write_text(json.dumps(payload, indent=2), encoding="utf-8")

    with open(OUTPUT_CSV, mode="w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(["Name", "Email", "Phone", "Source"])
        for c in combined_contacts:
            writer.writerow([c["name"], c["email"], c["phone"], c["source"]])

    print(f"\n[SUCCESS] Crawled {total_pages_crawled} pages across {len(seeds)} site(s).")
    print(f"[SUCCESS] Saved {len(combined_contacts)} unique contacts to data.json and contacts_export.csv.")


if __name__ == "__main__":
    main()
