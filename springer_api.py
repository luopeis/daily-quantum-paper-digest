"""CrossRef API — search articles by date range and journal.

CrossRef is free, no API key required, no rate limits.
Replaces Springer Nature Meta API.
"""

import json
import re
import time
from html import unescape
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from urllib.parse import urljoin

import requests

from config import ARTICLES_DIR, QUANTUM_KEYWORDS

CROSSREF_URL = "https://api.crossref.org/works"
META_CACHE_FILE = ARTICLES_DIR / ".article_meta_cache.json"

# ISSN-based journal filter
JOURNAL_FILTERS = {
    "Nature": "issn:1476-4687",
    "Nature Photonics": "issn:1749-4885",
    "Nature Nanotechnology": "issn:1748-3387",
    "Nature Physics": "issn:1745-2481",
    "Nature Electronics": "issn:2520-1131",
    "Nature Sensors": "issn:3059-4499",
    "Nature Communications": "issn:2041-1723",
    "npj Quantum Information": "issn:2056-6387",
}

JOURNAL_SLUGS = {
    "Nature": "nature",
    "Nature Photonics": "nphoton",
    "Nature Nanotechnology": "nnano",
    "Nature Physics": "nphys",
    "Nature Electronics": "natelectron",
    "Nature Sensors": "natsensors",
    "Nature Communications": "ncomms",
    "npj Quantum Information": "npjqi",
}

NATURE_LISTING_TYPES = {
    "Research Article": ("articles", "article", "Article"),
    "Review Article": ("articles", "review-article", "Review Article"),
}

PAGE_SIZE = 1000
MAX_RESULTS = None  # None means read all CrossRef pages for the date range


def _nature_session():
    session = requests.Session()
    session.headers.update({
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
        "Accept-Language": "en-US,en;q=0.9,zh-CN;q=0.8,zh;q=0.7",
    })
    return session


def _load_meta_cache():
    if not META_CACHE_FILE.exists():
        return {}
    try:
        return json.loads(META_CACHE_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _save_meta_cache(cache):
    META_CACHE_FILE.write_text(
        json.dumps(cache, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def search_nature_listing_articles(journal, start_dt, end_dt, article_types):
    """Search Nature's official type-filtered listing pages.

    This is the fast path for confirmed Research Article / Review Article only.
    It avoids fetching every CrossRef record and avoids touching Other article
    types entirely.
    """
    slug = JOURNAL_SLUGS.get(journal)
    if not slug:
        return []

    wanted = [t for t in article_types if t in NATURE_LISTING_TYPES]
    if not wanted:
        return []

    session = _nature_session()
    results = []
    seen = set()
    years = range(start_dt.year, end_dt.year + 1)

    for year in years:
        for article_type in wanted:
            path, type_slug, raw_type = NATURE_LISTING_TYPES[article_type]
            page = 1
            while True:
                params = f"type={type_slug}&year={year}&page={page}"
                url = f"https://www.nature.com/{slug}/{path}?{params}"
                try:
                    resp = session.get(url, timeout=30)
                    if resp.status_code == 404:
                        break
                    resp.raise_for_status()
                except Exception as e:
                    print(f"[nature-list] {journal} {article_type} {year} page {page}: {e}")
                    break

                page_articles = _parse_nature_listing_page(
                    resp.text, journal, article_type, raw_type, start_dt, end_dt
                )
                new_count = 0
                for article in page_articles:
                    doi = article.get("doi", "")
                    if doi and doi not in seen:
                        seen.add(doi)
                        results.append(article)
                        new_count += 1

                if not _has_next_page(resp.text, page):
                    break
                page += 1
                time.sleep(0.1)

    results.sort(key=lambda a: a["published"], reverse=True)
    print(f"[nature-list] {journal}: found {len(results)} selected articles ({start_dt.date()} ~ {end_dt.date()})")
    return results


def supplement_with_crossref_candidates(journal, start_dt, end_dt, existing_articles, article_types, auth_session=None):
    """Use CrossRef as a completeness guard without processing obvious Other items.

    Nature news/commentary DOI suffixes usually start with "d". Research/review
    records use scientific article suffixes such as "s41586..." or older
    non-d prefixes. We only inspect those non-d candidates and then confirm the
    Nature citation type from the article page.
    """
    existing_dois = {a.get("doi") for a in existing_articles if a.get("doi")}
    start = start_dt.strftime("%Y-%m-%d")
    end = end_dt.strftime("%Y-%m-%d")
    all_crossref = search_articles(journal, start, end, log_label="[crossref-guard]")

    candidates = []
    for article in all_crossref:
        doi = article.get("doi", "")
        suffix = doi.split("/")[-1]
        if not doi or doi in existing_dois:
            continue
        if suffix.startswith("d"):
            continue
        try:
            pub_dt = datetime.fromisoformat(article["published"])
        except Exception:
            continue
        if start_dt <= pub_dt < end_dt:
            candidates.append(article)

    if not candidates:
        return existing_articles

    candidates = correct_article_types(candidates, auth_session=auth_session, fill_abstracts=False)
    selected = [
        a for a in candidates
        if a.get("article_type") in article_types and a.get("doi") not in existing_dois
    ]
    if selected:
        print(f"[crossref-guard] {journal}: added {len(selected)} selected articles missed by listing pages")
    return existing_articles + selected


def _parse_nature_listing_page(html, journal, article_type, raw_type, start_dt, end_dt):
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(html, "html.parser")
    articles = []
    for card in soup.find_all("article"):
        link = card.find("a", href=lambda h: h and h.startswith("/articles/"))
        if not link:
            continue

        type_el = card.find(attrs={"data-test": "article.type"})
        card_type = type_el.get_text(" ", strip=True) if type_el else raw_type
        if card_type != raw_type:
            continue

        time_el = card.find("time")
        date_raw = time_el.get("datetime", "") if time_el else ""
        try:
            pub_dt = datetime.strptime(date_raw[:10], "%Y-%m-%d").replace(tzinfo=timezone.utc)
        except Exception:
            continue
        if not (start_dt <= pub_dt < end_dt):
            continue

        href = link["href"]
        nature_id = href.rstrip("/").split("/")[-1]
        doi = f"10.1038/{nature_id}"
        summary_el = card.find(attrs={"data-test": "article-description"})
        listing_summary = summary_el.get_text(" ", strip=True) if summary_el else ""
        authors = [
            a.get_text(" ", strip=True)
            for a in card.select('[data-test="author-list"] [itemprop="name"]')
            if a.get_text(" ", strip=True)
        ]

        articles.append({
            "doi": doi,
            "title": link.get_text(" ", strip=True),
            "summary": "",
            "listing_summary": listing_summary,
            "link": urljoin("https://www.nature.com", href),
            "journal": journal,
            "published": pub_dt.isoformat(),
            "authors": authors,
            "group": authors[-1].split()[-1] if authors else "unknown",
            "source": "nature-list",
            "article_type": article_type,
            "raw_citation_type": raw_type,
            "explanation": None,
        })
    return articles


def _has_next_page(html, current_page):
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(html, "html.parser")
    for link in soup.find_all("a", href=True):
        label = link.get_text(" ", strip=True).lower()
        if label == "next page":
            return True
        if label == f"page {current_page + 1}":
            return True
    return False


def fill_missing_summaries(articles, auth_session=None, max_workers=10):
    """Fill official detail-page abstracts for selected Article/Review records.

    Listing pages expose short teaser text, which is often not the paper's
    abstract. This function always prefers the article detail page abstract and
    caches confirmed detail-page abstracts by DOI.
    """
    from bs4 import BeautifulSoup

    cache = _load_meta_cache()
    targets = [
        (i, a) for i, a in enumerate(articles)
        if a.get("article_type") in {"Research Article", "Review Article"}
        and a.get("link")
    ]

    uncached = []
    cache_hits = 0
    cache_dirty = False
    for i, article in targets:
        doi = article.get("doi", "")
        cached = cache.get(doi, {})
        abstract = _clean_abstract_text(cached.get("abstract", ""))
        if abstract:
            article["summary"] = abstract
            article["abstract_source"] = "detail-cache"
            if abstract != cached.get("abstract", ""):
                cache.setdefault(doi, {})
                cache[doi]["abstract"] = abstract
                cache_dirty = True
            cache_hits += 1
        else:
            uncached.append((i, article))

    if not uncached:
        if cache_dirty:
            _save_meta_cache(cache)
        if cache_hits:
            print(f"[nature-detail] reused {cache_hits} cached official abstracts")
        return articles

    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
    }
    cookies = auth_session.cookies if auth_session is not None else None

    def _fetch_summary(idx, article):
        try:
            sess = requests.Session()
            sess.headers.update(headers)
            if cookies:
                for cookie in cookies:
                    sess.cookies.set(cookie.name, cookie.value, domain=cookie.domain)

            resp = sess.get(article["link"], timeout=20)
            if resp.status_code != 200:
                return idx, ""

            soup = BeautifulSoup(resp.text[:200000], "html.parser")
            abstract = _extract_official_abstract(soup)
            if abstract:
                return idx, abstract
        except Exception:
            pass
        return idx, ""

    filled = 0
    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        futures = [executor.submit(_fetch_summary, i, a) for i, a in uncached]
        for future in as_completed(futures):
            idx, summary = future.result()
            if summary:
                articles[idx]["summary"] = summary
                articles[idx]["abstract_source"] = "detail-page"
                doi = articles[idx].get("doi", "")
                if doi:
                    cache.setdefault(doi, {})
                    cache[doi]["abstract"] = summary
                    cache[doi]["checked_at"] = datetime.now(timezone.utc).isoformat()
                    cache_dirty = True
                filled += 1

    if cache_dirty:
        _save_meta_cache(cache)
    if filled or cache_hits:
        print(f"[nature-detail] filled {filled} official abstracts, reused {cache_hits} cached")
    return articles


def _extract_official_abstract(soup):
    """Extract the article-page abstract, falling back to official meta text."""
    selectors = [
        "#Abs1-content",
        '[data-title="Abstract"] .c-article-section__content',
        'section[aria-labelledby="Abs1"] .c-article-section__content',
    ]
    for selector in selectors:
        el = soup.select_one(selector)
        text = _clean_abstract_text(el.get_text(" ", strip=True) if el else "")
        if text:
            return text

    for heading in soup.find_all(["h2", "h3"]):
        if heading.get_text(" ", strip=True).lower() == "abstract":
            section = heading.find_parent("section") or heading.find_parent()
            if section:
                content = section.select_one(".c-article-section__content") or section
                text = _clean_abstract_text(content.get_text(" ", strip=True))
                if text:
                    return text

    for attrs in [
        {"name": "citation_abstract"},
        {"name": "DC.Description"},
        {"name": "description"},
        {"property": "og:description"},
    ]:
        meta = soup.find("meta", attrs=attrs)
        text = _clean_abstract_text(meta.get("content", "") if meta else "")
        if text:
            return text
    return ""


def _clean_abstract_text(text):
    text = unescape(text or "").replace("\xa0", " ")
    text = re.sub(r"\s+", " ", text).strip()
    if text.lower().startswith("abstract "):
        text = text[9:].strip()
    return text


def search_articles(journal, start_date, end_date, max_results=MAX_RESULTS, log_label="[crossref]"):
    """Search CrossRef API for articles in a journal within date range."""

    journal_filter = JOURNAL_FILTERS.get(journal)
    if not journal_filter:
        return []

    query_filter = f"{journal_filter},from-pub-date:{start_date},until-pub-date:{end_date}"

    all_articles = []
    offset = 0
    total = 0

    while max_results is None or len(all_articles) < max_results:
        rows = PAGE_SIZE
        if max_results is not None:
            rows = min(rows, max_results - len(all_articles))
            if rows <= 0:
                break

        params = {
            "filter": query_filter,
            "rows": rows,
            "offset": offset,
            "sort": "published",
            "order": "desc",
        }

        try:
            resp = requests.get(CROSSREF_URL, params=params, timeout=30)
            resp.raise_for_status()
            data = resp.json()
        except Exception as e:
            print(f"[crossref] Error at offset {offset}: {e}")
            break

        items = data.get("message", {}).get("items", [])
        if not items:
            break

        for item in items:
            if max_results is not None and len(all_articles) >= max_results:
                break
            article = _parse_crossref_record(item, journal)
            if article:
                all_articles.append(article)

        total = data.get("message", {}).get("total-results", 0)
        if offset + len(items) >= total:
            break
        offset += len(items)
        time.sleep(0.2)  # Be polite to CrossRef

    print(f"{log_label} {journal}: scanned {len(all_articles)} / {total} metadata records ({start_date} ~ {end_date})")
    return all_articles


def search_all_journals(start_date, end_date):
    """Search all configured journals via CrossRef."""
    all_articles = []
    for journal in JOURNAL_FILTERS:
        articles = search_articles(journal, start_date, end_date)
        all_articles.extend(articles)
        time.sleep(0.5)
    all_articles.sort(key=lambda a: a["published"], reverse=True)
    return all_articles


def _parse_crossref_record(item, target_journal):
    """Parse a CrossRef API record into our standard article dict.

    CrossRef has no reliable Nature article type, so article_type defaults to
    "Other". correct_article_types() promotes it only when Nature page metadata
    confirms Article or Review Article.
    """
    try:
        doi = item.get("DOI", "")
        if not doi:
            return None

        # Title — CrossRef returns list
        title_list = item.get("title", [])
        title = title_list[0] if title_list else ""
        if not title:
            return None

        # Abstract
        abstract = item.get("abstract", "")

        # Authors
        authors_list = item.get("author", [])
        authors = []
        for a in authors_list:
            given = a.get("given", "")
            family = a.get("family", "")
            name = f"{given} {family}".strip()
            if name:
                authors.append(name)

        # Group (last author)
        group = authors[-1].split()[-1] if authors else "unknown"

        # Date — prefer published-online, fall back to published-print, then created
        date_parts = None
        for date_field in ["published-online", "published-print", "created"]:
            date_info = item.get(date_field, {})
            dp = date_info.get("date-parts", [[None]])[0]
            if dp and dp[0]:
                date_parts = dp
                break

        pub_date = ""
        if date_parts:
            try:
                year = date_parts[0]
                month = date_parts[1] if len(date_parts) > 1 else 1
                day = date_parts[2] if len(date_parts) > 2 else 1
                pub_dt = datetime(year, month, day, tzinfo=timezone.utc)
                pub_date = pub_dt.isoformat()
            except Exception:
                pass

        # Link — CrossRef gives DOI URL, build Nature link for Nature DOIs
        link = f"https://www.nature.com/articles/{doi.split('/')[-1]}" if doi.startswith("10.1038") else ""
        link = link or item.get("URL", f"https://doi.org/{doi}")

        # Clean abstract (may contain HTML from CrossRef)
        abstract = re.sub(r"<[^>]+>", "", abstract)

        # CrossRef does not reliably expose Nature's article type.
        article_type = "Other"

        return {
            "doi": doi,
            "title": title,
            "summary": abstract,
            "link": link,
            "journal": target_journal,
            "published": pub_date,
            "authors": authors,
            "group": group,
            "source": "crossref",
            "article_type": article_type,
        }
    except Exception as e:
        print(f"[crossref] Parse error: {e}")
        return None


def correct_article_types(articles, auth_session=None, max_workers=6, fill_abstracts=True):
    """Scrape Nature article pages for accurate citation_article_type.

    Only promotes 2 article types:
      - 'Article' → Research Article (display: Research)
      - 'Review Article' → Review Article (display: Review)
    Everything else remains Other.

    Uses parallel requests (ThreadPoolExecutor) for speed.
    """
    from bs4 import BeautifulSoup

    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
    }
    if auth_session is not None:
        # Copy cookies from auth session for paywall access
        cookies = auth_session.cookies
    else:
        cookies = None

    article_type_from_meta = {
        "Article": "Research Article",
        "Review Article": "Review Article",
    }
    # Filter to articles that need scraping
    to_scrape = [(i, a) for i, a in enumerate(articles) if a.get("doi")]

    corrected = 0
    other = 0
    abstract_filled = 0

    def _scrape_one(idx, a):
        """Scrape a single Nature page — runs in worker thread."""
        doi = a.get("doi", "")
        nature_id = doi.split("/")[-1]
        nature_url = f"https://www.nature.com/articles/{nature_id}"
        need_abstract = fill_abstracts and not a.get("summary", "").strip()

        try:
            sess = requests.Session()
            sess.headers.update(headers)
            if cookies:
                for cookie in cookies:
                    sess.cookies.set(cookie.name, cookie.value, domain=cookie.domain)

            resp = None
            for attempt in range(3):
                resp = sess.get(nature_url, timeout=20)
                if resp.status_code not in {429, 500, 502, 503, 504}:
                    break
                time.sleep(2 * (attempt + 1))
            if resp.status_code != 200:
                return idx, a, None, None, None

            text = resp.text[:200000]
            soup = BeautifulSoup(text, "html.parser")

            # 1) citation_article_type
            raw_type = None
            new_type = None
            type_meta = soup.find("meta", attrs={"name": "citation_article_type"})
            if type_meta:
                raw_type = type_meta.get("content", "").strip()

            # 2) Abstract
            abstract = None
            if need_abstract:
                for meta_name in ["DC.Description", "description"]:
                    desc_meta = soup.find("meta", attrs={"name": meta_name})
                    if desc_meta and desc_meta.get("content", "").strip():
                        abstract = desc_meta["content"].strip()
                        break

            if type_meta:
                new_type = article_type_from_meta.get(raw_type, "Other")
                if new_type and new_type == a.get("article_type"):
                    new_type = None  # no change needed

            return idx, a, new_type, raw_type, abstract
        except Exception:
            return idx, a, None, None, None

    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        futures = {executor.submit(_scrape_one, i, a): (i, a) for i, a in to_scrape}
        for f in as_completed(futures):
            try:
                idx, a, new_type, raw_type, abstract = f.result()
            except Exception:
                continue

            if new_type:
                a["article_type"] = new_type
                a["raw_citation_type"] = raw_type
                corrected += 1
            elif raw_type:
                a["raw_citation_type"] = raw_type
                if a.get("article_type") == "Other":
                    other += 1

            if abstract:
                a["summary"] = abstract
                abstract_filled += 1

    if corrected or other or abstract_filled:
        print(f"[crossref] Corrected {corrected} types, kept {other} as Other, filled {abstract_filled} abstracts via Nature page metadata")
    return articles


def filter_quantum_keyword(articles):
    """Filter articles by quantum keywords (case-insensitive match on title+abstract)."""
    results = []
    for a in articles:
        text = f"{a['title']} {a['summary']}".lower()
        if any(kw in text for kw in QUANTUM_KEYWORDS):
            results.append(a)
    return results


if __name__ == "__main__":
    # Quick test
    articles = search_all_journals("2026-04-01", "2026-04-28")
    quantum = filter_quantum_keyword(articles)
    print(f"\nTotal: {len(articles)}, Quantum: {len(quantum)}")
    for a in quantum[:5]:
        print(f"  [{a['journal'][:10]}] {a['title'][:80]}")
        print(f"    {a['published'][:10]} | {a.get('source','')}")
