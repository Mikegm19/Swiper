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
from urllib.parse import urldefrag, urljoin, urlparse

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
PHONE_REGEX = re.compile(r"\+?\d(?:[ \t().-]*\d){6,14}")

REVEAL_KEYWORDS = (
    "nummer", "telefon", "anzeigen", "show", "reveal", "phone", "number", "sichtbar", "freischalten"
)

GENERIC_UI_LABELS = {
    "impressum", "datenschutz", "cookie", "cookies", "menü", "menu", "login",
    "privacy", "terms", "contact", "kontakt", "home", "startseite", "mehr", "more"
}

COMPANY_MARKERS = {
    "gmbh", "ug", "ag", "kg", "ohg", "kgaa", "e.k.", "ek", "mbh",
    "ltd", "llc", "inc", "corp", "co.", "company", "group", "studio",
    "tischlerei", "service", "services", "zentrum", "center", "centre",
    "shop", "store", "markt", "hotel", "restaurant", "klinik", "praxis"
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
    cleaned = re.sub(r"[ \t]+", " ", raw).strip()
    digits = re.sub(r"\D", "", cleaned)
    if not (7 <= len(digits) <= 15):
        return None
    if re.fullmatch(r"\d{1,4}[-/]\d{1,2}[-/]\d{1,4}", cleaned):
        return None
    if len(set(digits)) <= 1:
        return None
    return cleaned, digits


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


def normalize_email_text(text: str) -> str:
    # Unwrap common text-obfuscated emails like "info [at] example [dot] com"
    out = re.sub(r"\s*[\[(]?\s*(?:at|@)\s*[\])]?\s*", "@", text, flags=re.IGNORECASE)
    out = re.sub(r"\s*[\[(]?\s*(?:dot|\.)\s*[\])]?\s*", ".", out, flags=re.IGNORECASE)
    return out


def extract_emails_from_text(text: str) -> list[str]:
    cleaned_text = normalize_email_text(text)
    found = []
    seen = set()
    for match in EMAIL_REGEX.findall(cleaned_text):
        addr = match.strip().lower().rstrip(".")
        if addr.endswith((".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg")):
            continue
        if addr not in seen:
            seen.add(addr)
            found.append(addr)
    return found


def is_usable_name(candidate: str) -> bool:
    txt = re.sub(r"\s+", " ", candidate or "").strip()
    if not (2 <= len(txt) <= 80):
        return False
    low = txt.lower()
    if low in GENERIC_UI_LABELS or low.startswith(("tel:", "mailto:", "http", "www.")):
        return False
    digits = len(re.sub(r"\D", "", txt))
    if digits > len(txt) * 0.4:
        return False
    return True


def split_person_name(raw_name: str) -> tuple[str, str]:
    """
    Returns (first_name, last_name) only when the string plausibly represents
    a person's name rather than a company, category, or multi-word phrase.
    """
    cleaned = re.sub(r"\s+", " ", raw_name or "").strip(" -–—|,;:/")
    if not cleaned or "@" in cleaned or any(ch.isdigit() for ch in cleaned):
        return "", ""
    if any(ch in cleaned for ch in ("&", "/", "+", "(", ")", "[", "]")):
        return "", ""

    parts = cleaned.split(" ")
    if not (2 <= len(parts) <= 3):
        return "", ""

    lowered_parts = {p.lower().strip(".,") for p in parts}
    if lowered_parts & COMPANY_MARKERS:
        return "", ""

    word_re = re.compile(r"^[A-Za-zÀ-ÖØ-öø-ÿ][A-Za-zÀ-ÖØ-öø-ÿ.'-]*$")
    if not all(word_re.match(p) for p in parts):
        return "", ""

    first_name = parts[0]
    last_name = " ".join(parts[1:])
    return first_name, last_name


def find_local_name(el, fallback_title: str) -> str:
    candidates = [el]
    curr = el
    for _ in range(3):
        if curr and getattr(curr, "parent", None):
            curr = curr.parent
            if getattr(curr, "name", None) in ("body", "html", "main"):
                break
            # Stop if this container holds multiple distinct phone numbers
            container_text = re.sub(r"\s+", " ", curr.get_text(" ", strip=True))
            if len(extract_phones_from_text(container_text)) > 1:
                break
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

    def build_record(name: str, email: str, phone: str) -> dict:
        clean_name = (name.strip() or title)[:100]
        first_name, last_name = split_person_name(clean_name)
        return {
            "name": clean_name,
            "first_name": first_name,
            "last_name": last_name,
            "email": email.strip(),
            "phone": phone.strip(),
            "source": source_url,
        }

    def add_phone(name: str, phone: str, digits: str):
        if digits in seen_phones_on_page:
            return
        seen_phones_on_page.add(digits)
        contacts.append(build_record(name, "", phone))

    def add_email(name: str, email: str):
        norm_mail = email.strip().lower()
        if not norm_mail or norm_mail in seen_emails_on_page:
            return
        seen_emails_on_page.add(norm_mail)
        contacts.append(build_record(name, norm_mail, ""))

    # 1. Direct tel: and mailto: links
    for a in soup.find_all("a", href=True):
        href = a["href"].strip()
        label = find_local_name(a, a.get_text(" ", strip=True))
        if href.lower().startswith("tel:"):
            parsed_tel = clean_phone_match(href[4:])
            if parsed_tel:
                add_phone(label, parsed_tel[0], parsed_tel[1])
        elif href.lower().startswith("mailto:"):
            mail_candidates = extract_emails_from_text(href[7:].split("?")[0])
            for mail in mail_candidates:
                add_email(label, mail)

    # 2. Compact listing blocks for both phones and emails
    for node in soup.find_all(["div", "li", "tr", "article", "p", "span"]):
        raw_txt = re.sub(r"\s+", " ", node.get_text(" ", strip=True)).strip()
        if not raw_txt or len(raw_txt) > 320:
            continue

        phones = extract_phones_from_text(raw_txt)
        emails = extract_emails_from_text(raw_txt)
        if phones or emails:
            local_name = find_local_name(node, title)
            for phone, digits in phones:
                add_phone(local_name, phone, digits)
            for mail in emails:
                add_email(local_name, mail)

    # 3. Page-wide fallback for any remaining visible phones or emails
    visible_text = re.sub(r"\s+", " ", soup.get_text(" ", strip=True)).strip()
    for phone, digits in extract_phones_from_text(visible_text):
        add_phone(title, phone, digits)

    for mail in extract_emails_from_text(visible_text):
        add_email(title, mail)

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
        writer.writerow(["Name", "First Name", "Last Name", "Email", "Phone", "Source"])
        for c in combined_contacts:
            writer.writerow([
                c["name"],
                c.get("first_name", ""),
                c.get("last_name", ""),
                c["email"],
                c["phone"],
                c["source"],
            ])

    print(f"\n[SUCCESS] Crawled {total_pages_crawled} pages across {len(seeds)} site(s).")
    print(f"[SUCCESS] Saved {len(combined_contacts)} unique contacts to data.json and contacts_export.csv.")


if __name__ == "__main__":
    main()
