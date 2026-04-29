"""CrossRef API — search articles by date range and journal.

CrossRef is free, no API key required, no rate limits.
Replaces Springer Nature Meta API.
"""

import re
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone

import requests

from config import QUANTUM_KEYWORDS

CROSSREF_URL = "https://api.crossref.org/works"

# ISSN-based journal filter
JOURNAL_FILTERS = {
    "Nature Photonics": "issn:1749-4885",
    "Nature Nanotechnology": "issn:1748-3387",
}

PAGE_SIZE = 100
MAX_RESULTS = None  # None means read all CrossRef pages for the date range


def search_articles(journal, start_date, end_date, max_results=MAX_RESULTS):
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

    print(f"[crossref] {journal}: found {len(all_articles)} / {total} articles ({start_date} ~ {end_date})")
    return all_articles


def search_all_journals(start_date, end_date):
    """Search both journals via CrossRef."""
    all_articles = []
    for journal in ["Nature Photonics", "Nature Nanotechnology"]:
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


def correct_article_types(articles, auth_session=None, max_workers=6):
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
        need_abstract = not a.get("summary", "").strip()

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
