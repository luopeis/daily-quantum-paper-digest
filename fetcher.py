import re
import json
import hashlib
import unicodedata
from datetime import datetime, timedelta, timezone
from pathlib import Path

import feedparser
import requests

from config import JOURNALS, QUANTUM_KEYWORDS, LOOKBACK_DAYS, ARTICLES_DIR


CACHE_FILE = ARTICLES_DIR / ".seen_dois.json"


def _sanitize(text):
    """Remove special unicode spaces and control chars that break Windows console."""
    text = unicodedata.normalize("NFKC", text)
    # replace thin space, narrow no-break space, etc. with regular space
    text = re.sub(r"[ -   　]", " ", text)
    # remove other invisible chars
    text = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]", "", text)
    return text.strip()


def _load_seen():
    if CACHE_FILE.exists():
        return set(json.loads(CACHE_FILE.read_text(encoding="utf-8")))
    return set()


def _save_seen(seen):
    CACHE_FILE.write_text(json.dumps(list(seen), ensure_ascii=False), encoding="utf-8")


def _match_quantum(text):
    text_lower = text.lower()
    return any(kw in text_lower for kw in QUANTUM_KEYWORDS)


def parse_rss_feed(journal_name, rss_url):
    """Parse a single RSS feed and return all entries as article dicts.

    Returns raw entries without any filtering — callers are responsible for
    date-range, keyword, and seen-DOI filtering.
    """
    feed = feedparser.parse(rss_url)
    articles = []
    for entry in feed.entries:
        doi = entry.get("prism_doi", entry.get("id", ""))
        title = _sanitize(entry.get("title", ""))
        summary_html = entry.get("summary", "")
        summary = _sanitize(re.sub(r"<[^>]+>", "", summary_html))
        # Remove journal prefix from summary (e.g. "Nature Photonics, Published online: 27 April 2026; doi:...")
        summary = re.sub(r"^[^.]+\.[^.]+\.[^;]+;\s*doi:[\d./-]+\s*", "", summary).strip()
        if not summary:
            summary = _sanitize(re.sub(r"<[^>]+>", "", summary_html))
        link = entry.get("link", "")

        try:
            pub_date = datetime(*entry.published_parsed[:6], tzinfo=timezone.utc)
        except Exception:
            try:
                pub_date = datetime(*entry.updated_parsed[:6], tzinfo=timezone.utc)
            except Exception:
                raw_date = entry.get("updated", "") or entry.get("dc_date", "") or entry.get("published", "")
                try:
                    pub_date = datetime.strptime(raw_date[:10], "%Y-%m-%d").replace(tzinfo=timezone.utc)
                except Exception:
                    pub_date = None

        authors = [a.get("name", "") for a in entry.get("authors", [])]
        group = authors[-1].split()[-1] if authors else "unknown"

        articles.append({
            "doi": doi,
            "title": title,
            "summary": summary,
            "link": link,
            "journal": journal_name,
            "published": pub_date.isoformat() if pub_date else "",
            "published_dt": pub_date,
            "authors": authors,
            "group": group,
        })
    return articles


def fetch_articles(days=None):
    seen = _load_seen()
    results = []
    d = days if days is not None else LOOKBACK_DAYS
    cutoff = datetime.now(timezone.utc) - timedelta(days=d)

    for journal_name, rss_url in JOURNALS.items():
        for article in parse_rss_feed(journal_name, rss_url):
            doi = article["doi"]
            if doi in seen:
                continue

            title_summary = f"{article['title']} {article['summary']}"
            if not _match_quantum(title_summary):
                continue

            pub_dt = article.pop("published_dt", None)
            if pub_dt and pub_dt < cutoff:
                continue

            article.pop("published_dt", None)
            # article.pop("group", None)
            results.append(article)
            seen.add(doi)

    results.sort(key=lambda a: a["published"], reverse=True)
    _save_seen(seen)
    return results


def _get_session():
    session = requests.Session()
    session.headers.update({
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
        "Accept-Language": "en-US,en;q=0.9,zh-CN;q=0.8,zh;q=0.7",
    })
    return session


def download_pdf(article, session=None):
    """Download the PDF version from Nature. Returns local path or None."""
    if session is None:
        session = _get_session()

    slug = hashlib.md5(article["doi"].encode()).hexdigest()[:10]
    pdf_path = ARTICLES_DIR / f"{slug}.pdf"

    pdf_url = article["link"].rstrip("/") + ".pdf"

    try:
        resp = session.get(pdf_url, timeout=60, stream=True)
        content_type = resp.headers.get("Content-Type", "")

        is_pdf = "application/pdf" in content_type
        if resp.status_code != 200:
            print(f"    PDF not available (HTTP {resp.status_code})")
            return None

        # Read first chunk to verify magic bytes
        first_chunk = resp.raw.read(1024, decode_content=True)
        peek = resp.raw.peek(1024) if hasattr(resp.raw, 'peek') else b''
        magic_check = first_chunk[:1024]
        if not is_pdf and not magic_check.startswith(b"%PDF"):
            print(f"    PDF not accessible (paywall) — content is {content_type[:40] or 'HTML/login page'}")
            return None

        # Write the PDF
        with open(pdf_path, "wb") as f:
            f.write(magic_check)
            for chunk in resp.iter_content(chunk_size=8192):
                f.write(chunk)

        # Final check: verify file starts with %PDF
        with open(pdf_path, "rb") as f:
            header = f.read(4)
        if header != b"%PDF":
            pdf_path.unlink()
            print(f"    PDF not accessible (invalid file)")
            return None

        article["pdf_path"] = str(pdf_path)
        size_kb = pdf_path.stat().st_size / 1024
        print(f"    PDF saved: {pdf_path.name} ({size_kb:.0f} KB)")
        return str(pdf_path)

    except Exception as e:
        article["pdf_path"] = ""
        print(f"    PDF download failed: {e}")
        return None


def extract_pdf_text(pdf_path):
    """Extract text from a Nature PDF, removing headers/footers and chart noise."""
    try:
        import pdfplumber
        pdf = pdfplumber.open(pdf_path)
        all_pages = []
        for page in pdf.pages:
            # Crop header (~100pt) and footer (~90pt) to exclude journal name + DOI bar
            cropped = page.within_bbox((
                0,
                100,
                page.width,
                page.height - 90,
            ))
            text = cropped.extract_text()
            if text:
                # Filter remaining noise lines
                cleaned = _clean_pdf_lines(text)
                if cleaned.strip():
                    all_pages.append(cleaned.strip())
        pdf.close()
        return "\n\n".join(all_pages)
    except Exception as e:
        print(f"    PDF text extraction failed: {e}")
        return ""


def _clean_pdf_lines(text):
    """Remove residual header/footer lines and chart/axis label fragments."""
    import re
    lines = text.split("\n")
    out = []
    for line in lines:
        stripped = line.strip()
        if not stripped:
            continue
        # Skip standalone journal names (footer remnants)
        if stripped.lower() in {
            "nature photonics", "nature electronics", "nature physics",
            "nature nanotechnology", "nature materials", "nature communications",
            "nature", "nature energy",
        }:
            continue
        # Skip DOI/URL lines
        if re.match(r"^https?://doi\.org/", stripped):
            continue
        # Skip "Check for updates" and similar UI text
        if stripped.lower() in {"check for updates", "nature portfolio"}:
            continue
        if re.match(r"^(Check for updates|Nature Portfolio)", stripped, re.IGNORECASE):
            continue
        # Skip lines that are just DOI URLs + journal header remnants
        if re.match(r"^(Article\s+)?https?://doi\.org/", stripped):
            continue
        # Skip chart axis fragments: high ratio of numbers/symbols to letters
        alpha_count = sum(1 for c in stripped if c.isalpha())
        digit_count = sum(1 for c in stripped if c.isdigit())
        total = len(stripped)
        if total > 0 and digit_count > alpha_count and digit_count > total * 0.25:
            continue
        out.append(stripped)
    return "\n".join(out)


def download_fulltext(article, session=None):
    if session is None:
        session = _get_session()

    # Download PDF for user access (not used for text extraction)
    download_pdf(article, session)

    try:
        resp = session.get(article["link"], timeout=30)
        resp.raise_for_status()

        from bs4 import BeautifulSoup
        soup = BeautifulSoup(resp.text, "html.parser")

        # Locate the main article body
        article_body = soup.find("div", id="article-body")
        if not article_body:
            article_body = soup.find("div", class_="c-article-body")
        if not article_body:
            article_body = soup.find("article")

        if article_body:
            # Remove noise elements before extraction
            for noise in article_body.find_all(
                ["div", "ol", "ul"],
                class_=[
                    "c-reading-companion__panel", "c-reading-companion__references",
                    "c-article-supplementary", "c-bibliographic-information",
                ],
            ):
                noise.decompose()

            # Truncate at "References" heading — remove it and everything after
            ref_heading = article_body.find(
                lambda tag: tag.name in ("h2", "h3")
                and re.match(r"^References$", tag.get_text(strip=True), re.IGNORECASE)
            )
            if ref_heading:
                # Find the top-level section containing references
                container = ref_heading
                while container.parent and container.parent != article_body:
                    container = container.parent
                # Remove this container and all subsequent top-level siblings
                for sibling in list(container.find_next_siblings()):
                    sibling.decompose()
                container.decompose()

            # Preserve LaTeX math source before text extraction
            for math_span in article_body.find_all("span", class_="mathjax-tex"):
                math_span.replace_with(math_span.get_text())

            # Convert cleaned HTML to Markdown
            import html2text
            h = html2text.HTML2Text()
            h.body_width = 0          # no line wrapping
            h.ignore_links = True     # strip URLs, keep link text
            h.ignore_images = True    # strip <img>
            h.ignore_emphasis = False # keep **bold** and *italic*
            h.ignore_tables = False   # keep tables
            text = h.handle(str(article_body)).strip()
            text = _clean_md_text(text)
        else:
            summary = article.get("summary", "")
            if soup.find("meta", attrs={"name": "description"}):
                summary = soup.find("meta", attrs={"name": "description"}).get("content", summary)
            text = f"[Full text not accessible — using abstract]\n{summary}"

        slug = hashlib.md5(article["doi"].encode()).hexdigest()[:10]
        md_path = ARTICLES_DIR / f"{slug}.md"
        md_path.write_text(text, encoding="utf-8")
        article["fulltext_path"] = str(md_path)
        article["fulltext"] = text

    except Exception as e:
        article["fulltext"] = f"[Download failed: {e}]\n{article.get('summary', '')}"
        article["fulltext_path"] = ""

    return article


def _clean_md_text(text):
    """Remove residual UI noise from Markdown-converted Nature article body."""
    import re
    lines = text.split("\n")
    out = []
    for line in lines:
        stripped = line.strip()
        if not stripped:
            continue
        # Skip UI/navigation fragments
        if stripped in {"Download PDF", "Full size image", "Nature Portfolio", "[]"}:
            continue
        if re.match(r"^(You have full access|Check for updates|Anyone you share"
                    r"|Similar content being|The alternative text for this image"
                    r"|Copy shareable link|Provided by the Springer Nature"
                    r"|Get shareable link|Sorry, a shareable link)",
                    stripped, re.IGNORECASE):
            continue
        out.append(stripped)
    return "\n".join(out)
