"""Springer Nature Meta API v2 — search articles by date range and journal.

API docs: https://dev.springernature.com
Free tier: 500 requests/day
"""

import re
import time
from datetime import datetime, timezone

import requests

from config import SPRINGER_API_KEY, SPRINGER_API_URL, QUANTUM_KEYWORDS

# ISSN-based queries (publicationName: filter is premium-only, full-text search misses articles)
JOURNAL_FILTERS = {
    "Nature Photonics": "issn:1749-4885",
    "Nature Nanotechnology": "issn:1748-3387",
}

# Page size for API (p=records per page, s=start offset 1-indexed)
PAGE_SIZE = 25
MAX_RESULTS = 200  # per journal per query


def search_articles(journal, start_date, end_date, max_results=MAX_RESULTS):
    """Search Springer Nature API for articles in a journal within date range.

    API pagination: p = records per page, s = start offset (1-indexed).
    """
    if not SPRINGER_API_KEY or SPRINGER_API_KEY == "your_springer_api_key_here":
        print(f"[springer_api] API key not configured, skipping.")
        return []

    journal_filter = JOURNAL_FILTERS.get(journal)
    if not journal_filter:
        return []

    query = f"{journal_filter} onlinedatefrom:{start_date} onlinedateto:{end_date}"

    all_articles = []
    s_offset = 1

    while len(all_articles) < max_results:
        params = {
            "q": query,
            "api_key": SPRINGER_API_KEY,
            "p": PAGE_SIZE,
            "s": s_offset,
        }

        try:
            resp = requests.get(SPRINGER_API_URL, params=params, timeout=30)
            resp.raise_for_status()
            data = resp.json()
        except Exception as e:
            print(f"[springer_api] Error at offset {s_offset}: {e}")
            break

        records = data.get("records", [])
        if not records:
            break

        for rec in records:
            article = _parse_record(rec, journal)
            if article:
                all_articles.append(article)

        if len(records) < PAGE_SIZE:
            break  # last page
        s_offset += PAGE_SIZE
        time.sleep(0.3)

    print(f"[springer_api] {journal}: found {len(all_articles)} articles ({start_date} ~ {end_date})")
    return all_articles


def search_all_journals(start_date, end_date):
    """Search both journals via Springer API."""
    all_articles = []
    for journal in ["Nature Photonics", "Nature Nanotechnology"]:
        articles = search_articles(journal, start_date, end_date)
        all_articles.extend(articles)
        time.sleep(0.5)
    all_articles.sort(key=lambda a: a["published"], reverse=True)
    return all_articles


def _parse_record(rec, target_journal):
    """Parse a single API record into our standard article dict.

    Returns None if the record is not from the target journal.
    """
    try:
        actual_journal = rec.get("publicationName", "")
        if target_journal.lower() not in actual_journal.lower():
            return None  # not our target journal

        doi = rec.get("doi", "")
        if not doi:
            return None

        title = rec.get("title", "").strip()
        if not title:
            return None

        # Abstract
        abstract = rec.get("abstract", "")
        if not abstract:
            abstract = rec.get("description", "")

        # Authors
        creators = rec.get("creators", [])
        authors = [c.get("creator", "") for c in creators]

        # Group (last author)
        group = authors[-1].split()[-1] if authors else "unknown"

        # Date
        pub_date_str = rec.get("onlineDate", "") or rec.get("publicationDate", "")
        pub_date = ""
        if pub_date_str:
            try:
                pub_dt = datetime.fromisoformat(pub_date_str)
                pub_date = pub_dt.isoformat()
            except Exception:
                pub_date = pub_date_str

        # Link
        link = f"https://www.nature.com/articles/{doi.split('/')[-1]}" if doi.startswith("10.1038") else ""

        # Clean abstract
        abstract = re.sub(r"<[^>]+>", "", abstract)

        # Article type — skip if not one of the three main types
        genre = rec.get("genre", [])
        article_type = _classify_type(genre)
        if article_type is None:
            return None

        return {
            "doi": doi,
            "title": title,
            "summary": abstract,
            "link": link or f"https://doi.org/{doi}",
            "journal": target_journal,
            "published": pub_date,
            "authors": authors,
            "group": group,
            "source": "springer_api",
            "article_type": article_type,
        }
    except Exception as e:
        print(f"[springer_api] Parse error: {e}")
        return None


def _classify_type(genre_list):
    """Map API genre to one of two types, or None to exclude.

    Nature journals classify articles as:
      - Research Article (OriginalPaper)
      - Review Article (ReviewPaper, Perspective)
    (News & Comment — disabled)
    Excludes: Editorials, Obituaries, Errata, etc.
    """
    if not genre_list:
        return "Research Article"
    joined = " ".join(genre_list).lower()

    # Review Article
    if "reviewpaper" in joined or "review article" in joined:
        return "Review Article"
    if "perspective" in joined:
        return "Review Article"

    # News & Comment — disabled
    # if "matters arising" in joined:
    #     return None
    # if "comment" in joined and "news" not in joined:
    #     return None  # standalone Comment, not News & Views
    # if "briefcommunication" in joined or "news" in joined:
    #     return "News & Comment"
    if "briefcommunication" in joined or "news" in joined or "comment" in joined:
        return None  # News-type articles excluded entirely

    # Research Article
    if "originalpaper" in joined or "article" in joined:
        return "Research Article"

    # Exclude: editorials, obituaries, errata, corrections, reports
    return None


def correct_article_types(articles, auth_session=None):
    """Scrape Nature article pages for accurate citation_article_type.

    Only keeps 2 article types (others marked _excluded):
      - 'Article' → Research Article (display: Research)
      - 'Review Article' → Review Article (display: Review)
    (News & Views / News & Comment — disabled)
    """
    from bs4 import BeautifulSoup

    if auth_session is None:
        auth_session = requests.Session()
        auth_session.headers.update({
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
        })

    article_type_from_meta = {
        "Article": "Research Article",
        "Review Article": "Review Article",
        # "News & Views": "News & Comment",  # News disabled
    }
    exclude_types = {
        "News & Views", "Perspective", "News", "Comment", "Brief Communication",
        "Editorial", "Obituary", "Erratum", "Correction",
        "Book Review", "Correspondence", "Letters to the Editor",
        "Matters Arising", "Author Correction", "Publisher Correction",
        "Research Briefing", "Feature", "Outlook", "Q&A",
        "Technology Feature", "Career Feature",
    }

    corrected = 0
    excluded = 0
    for i, a in enumerate(articles):
        doi = a.get("doi", "")
        if not doi:
            continue
        nature_id = doi.split("/")[-1]
        nature_url = f"https://www.nature.com/articles/{nature_id}"

        try:
            resp = auth_session.get(nature_url, timeout=15)
            if resp.status_code != 200:
                continue

            # Quick regex to find the meta tag (avoids full HTML parse)
            import re
            match = re.search(
                r'<meta\s+name="citation_article_type"\s+content="([^"]+)"',
                resp.text[:50000],
            )
            if match:
                raw_type = match.group(1)
                if raw_type in exclude_types:
                    a["_excluded"] = True
                    a["raw_citation_type"] = raw_type
                    excluded += 1
                    continue
                new_type = article_type_from_meta.get(raw_type)
                if new_type and new_type != a.get("article_type"):
                    a["article_type"] = new_type
                    a["raw_citation_type"] = raw_type
                    corrected += 1
        except Exception:
            continue

        # Rate limit: 2 requests/second
        if i % 5 == 4:
            time.sleep(1)
        else:
            time.sleep(0.3)

    if corrected or excluded:
        print(f"[springer_api] Corrected {corrected} types, excluded {excluded} non-matching articles via Nature page metadata")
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
