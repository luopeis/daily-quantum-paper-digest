"""Flask web app for Quantum Paper Daily Digest."""

import hashlib
import json
import re
import threading
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import quote

import requests
from flask import Flask, jsonify, request, send_file, send_from_directory

from auth import authenticate, _load_cookies, COOKIE_FILE
from config import (
    ARTICLES_DIR, REPORTS_DIR, JOURNALS, QUANTUM_KEYWORDS,
    LOOKBACK_DAYS, BASE_DIR,
)
from fetcher import _sanitize, _get_session, _match_quantum, CACHE_FILE
from summarizer import summarize_article

import feedparser

app = Flask(__name__, static_folder=None)

# ---- API Routes ----


@app.route("/")
def index():
    return send_file(BASE_DIR / "templates" / "index.html")


@app.route("/api/login-status")
def login_status():
    ok = False
    if COOKIE_FILE.exists():
        s = requests.Session()
        _load_cookies(s)
        try:
            r = s.head(
                "https://www.nature.com/articles/s41566-026-01864-9.pdf",
                timeout=10, allow_redirects=True,
            )
            ok = "application/pdf" in r.headers.get("Content-Type", "")
        except Exception:
            pass
    return jsonify({"logged_in": ok})


@app.route("/api/login")
def api_login():
    """Trigger browser login in background thread."""
    result = {"success": False, "message": ""}

    def do_login():
        sess = authenticate(headless=False)
        if sess:
            result["success"] = True
            result["message"] = "Login completed."
        else:
            result["success"] = False
            result["message"] = "Login failed or cancelled."

    thread = threading.Thread(target=do_login)
    thread.start()

    # Give the browser time to open
    time.sleep(2)
    return jsonify({
        "success": True,
        "message": "Browser opened. Complete login and the status will update.",
    })


@app.route("/api/fetch")
def api_fetch():
    """Fetch quantum-related articles from RSS feeds.

    Query params:
      journal  - configured journal name or "both" for all journals (legacy)
      journals - comma-separated configured journal names; overrides journal
      filter  - "all" to return all articles, "quantum" for filtered (default)
      types   - comma-separated article types requested by the UI
      mode    - "keyword" (default) or "llm" (only used when filter=quantum)
      days    - 3, 7, 30 (shortcut, default 3)
      start   - YYYY-MM-DD (custom range, overrides days)
      end     - YYYY-MM-DD (custom range, overrides days)
    """
    from datetime import timezone as tz, timedelta as td

    journal_values = request.args.getlist("journals") or request.args.getlist("journal") or ["both"]
    article_filter = request.args.get("filter", "all")  # "all" or "quantum"
    article_type = request.args.get("article_type", "all")
    types_param = request.args.get("types", "")
    mode = request.args.get("mode", "keyword")
    days = request.args.get("days", type=int)
    start_str = request.args.get("start", "")
    end_str = request.args.get("end", "")

    # Determine date range
    if start_str and end_str:
        try:
            cutoff_start = datetime.strptime(start_str, "%Y-%m-%d").replace(tzinfo=tz.utc)
            cutoff_end = datetime.strptime(end_str, "%Y-%m-%d").replace(tzinfo=tz.utc) + td(days=1)
        except ValueError:
            return jsonify({"error": "Invalid date format. Use YYYY-MM-DD."}), 400
    else:
        d = days if days else 3
        cutoff_end = datetime.now(tz.utc) + td(days=1)
        cutoff_start = cutoff_end - td(days=d + 1)  # +1 to include today

    active_journals = _parse_requested_journals(journal_values)
    if not active_journals:
        return jsonify({
            "error": "No valid journals selected.",
            "valid_journals": list(JOURNALS.keys()),
        }), 400

    requested_types = _parse_requested_types(article_type, types_param)

    # Fast path: when the user only wants confirmed Article/Review records, use
    # Nature's official type-filtered listing pages and avoid scanning all Other
    # content. This preserves type accuracy and skips abstract extraction for
    # irrelevant article types.
    if requested_types and requested_types <= {"Research Article", "Review Article"}:
        raw_articles = []
        try:
            from springer_api import (
                search_nature_listing_articles,
                supplement_with_crossref_candidates,
                fill_missing_summaries,
            )
            type_session = requests.Session()
            type_session.headers.update({
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
            })
            _load_cookies(type_session)

            for jn in active_journals:
                journal_articles = search_nature_listing_articles(
                    jn, cutoff_start, cutoff_end, requested_types
                )
                journal_articles = supplement_with_crossref_candidates(
                    jn, cutoff_start, cutoff_end, journal_articles, requested_types,
                    auth_session=type_session,
                )
                raw_articles.extend(journal_articles)

            raw_articles = fill_missing_summaries(raw_articles, auth_session=type_session)
        except Exception as e:
            import traceback
            traceback.print_exc()
            print(f"[api/fetch] Nature listing fast path unavailable: {e}")

        return _build_fetch_response(
            raw_articles, article_filter, mode, article_type, requested_types,
            selected_journals=list(active_journals.keys()),
        )

    # Source 1: RSS feeds (fast, covers last ~2 weeks)
    raw_articles = []
    for journal_name, rss_url in active_journals.items():
        feed = feedparser.parse(rss_url)
        for entry in feed.entries:
            doi = entry.get("prism_doi", entry.get("id", ""))

            title = _sanitize(entry.get("title", ""))
            summary_html = entry.get("summary", "")
            summary = _sanitize(re.sub(r"<[^>]+>", "", summary_html))
            summary = re.sub(r"^[^.]+\.[^.]+\.[^;]+;\s*doi:[\d./-]+\s*", "", summary).strip()
            if not summary:
                summary = _sanitize(re.sub(r"<[^>]+>", "", summary_html))
            link = entry.get("link", "")

            try:
                pub_date = datetime(*entry.published_parsed[:6], tzinfo=tz.utc)
            except Exception:
                try:
                    pub_date = datetime(*entry.updated_parsed[:6], tzinfo=tz.utc)
                except Exception:
                    raw = entry.get("updated", "") or entry.get("dc_date", "") or entry.get("published", "")
                    try:
                        pub_date = datetime.strptime(raw[:10], "%Y-%m-%d").replace(tzinfo=tz.utc)
                    except Exception:
                        pub_date = None

            # Date filter: skip articles without parsed date OR outside range
            if pub_date is None or not (cutoff_start <= pub_date < cutoff_end):
                continue

            authors = [a.get("name", "") for a in entry.get("authors", [])]
            group = authors[-1].split()[-1] if authors else "unknown"

            # Detect article type for RSS entries (API type will override on merge)
            # RSS type detection is heuristic — correct_article_types() is the final authority
            title_lower = title.lower()
            summary_lower = summary.lower()
            if "review" in title_lower or "review" in summary_lower:
                rss_type = "Review Article"
            else:
                rss_type = "Other"

            raw_articles.append({
                "doi": doi,
                "title": title,
                "summary": summary,
                "link": link,
                "journal": journal_name,
                "published": pub_date.isoformat() if pub_date else "",
                "authors": authors,
                "group": group,
                "explanation": None,
                "source": "rss",
                "article_type": rss_type,
            })

    # Source 2: CrossRef API (backs up RSS, always used)
    api_articles = []
    try:
        from springer_api import search_articles as api_search, filter_quantum_keyword
        start_str = cutoff_start.strftime("%Y-%m-%d")
        # Extend end date by 1 day for CrossRef until-pub-date boundary safety
        end_str = cutoff_end.strftime("%Y-%m-%d")
        api_raw = []
        for jn in active_journals:
            api_raw.extend(api_search(jn, start_str, end_str))
        # Filter CrossRef results to user's date range (CrossRef filter is day-granular)
        for a in api_raw:
            a.setdefault("explanation", None)
            a.setdefault("source", "crossref")
        api_articles = [
            a for a in api_raw
            if a.get("published") and cutoff_start <= datetime.fromisoformat(a["published"]) < cutoff_end
        ]
    except Exception as e:
        import traceback
        traceback.print_exc()
        print(f"[api/fetch] CrossRef unavailable: {e}")

    # Merge, dedup by DOI — RSS wins (has abstracts), CrossRef fills gaps
    seen_dois = set()
    merged = []
    for a in raw_articles + api_articles:
        doi = a.get("doi", "")
        if not doi or doi in seen_dois:
            continue
        seen_dois.add(doi)
        merged.append(a)

    # Correct article types via Nature page metadata (most accurate: citation_article_type)
    try:
        from springer_api import correct_article_types
        type_session = requests.Session()
        type_session.headers.update({
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
        })
        _load_cookies(type_session)
        merged = correct_article_types(merged, auth_session=type_session)
    except Exception as e:
        print(f"[api/fetch] Type correction skipped: {e}")

    # Keep confirmed Article/Review plus everything else as Other for auditing.
    ALLOWED_TYPES = {"Research Article", "Review Article", "Other"}
    merged = [a for a in merged if a.get("article_type") in ALLOWED_TYPES]

    raw_articles = merged

    # Filter by quantum relevance
    if article_filter == "all":
        results = raw_articles
    elif mode == "llm" and raw_articles:
        results = _llm_filter(raw_articles)
    else:
        results = [a for a in raw_articles if _match_quantum(f"{a['title']} {a['summary']}")]

    # Dedup by DOI
    seen_dois = set()
    deduped = []
    for a in results:
        if a["doi"] not in seen_dois:
            seen_dois.add(a["doi"])
            deduped.append(a)

    # Mark quantum relevance for each article (client-side toggle)
    for a in deduped:
        a["is_quantum"] = _match_quantum(f"{a['title']} {a['summary']}")

    # Filter by article type if specified
    if article_type != "all":
        deduped = [a for a in deduped if a.get("article_type") == article_type]

    deduped.sort(key=lambda a: a["published"], reverse=True)
    # Statistics
    source_counts = {"rss": 0, "crossref": 0}
    type_counts = {}
    for a in deduped:
        src = a.get("source", "rss")
        source_counts[src] = source_counts.get(src, 0) + 1
        t = a.get("article_type", "Article")
        type_counts[t] = type_counts.get(t, 0) + 1

    return jsonify({
        "articles": deduped,
        "count": len(deduped),
        "filter": article_filter,
        "mode": mode,
        "article_type": article_type,
        "selected_journals": list(active_journals.keys()),
        "total_parsed": len(raw_articles),
        "sources": source_counts,
        "types": type_counts,
    })


def _parse_requested_types(article_type, types_param):
    valid = {"Research Article", "Review Article", "Other"}
    if article_type != "all":
        return {article_type} if article_type in valid else set()
    if not types_param:
        return set()
    return {t.strip() for t in types_param.split(",") if t.strip() in valid}


def _parse_requested_journals(journal_values):
    tokens = []
    for raw in journal_values:
        for part in str(raw).split(","):
            value = part.strip()
            if value:
                tokens.append(value)

    if not tokens or any(t.lower() in {"both", "all"} for t in tokens):
        return dict(JOURNALS)

    selected = set(tokens)
    return {name: url for name, url in JOURNALS.items() if name in selected}


def _build_fetch_response(raw_articles, article_filter, mode, article_type, requested_types=None, selected_journals=None):
    if article_filter == "all":
        results = raw_articles
    elif mode == "llm" and raw_articles:
        results = _llm_filter(raw_articles)
    else:
        results = [a for a in raw_articles if _match_quantum(f"{a['title']} {a['summary']}")]

    seen_dois = set()
    deduped = []
    for a in results:
        doi = a.get("doi", "")
        if doi and doi not in seen_dois:
            seen_dois.add(doi)
            deduped.append(a)

    for a in deduped:
        a["is_quantum"] = _match_quantum(f"{a['title']} {a['summary']}")

    if article_type != "all":
        deduped = [a for a in deduped if a.get("article_type") == article_type]
    elif requested_types:
        deduped = [a for a in deduped if a.get("article_type") in requested_types]

    deduped.sort(key=lambda a: a.get("published", ""), reverse=True)

    source_counts = {}
    type_counts = {}
    for a in deduped:
        src = a.get("source", "unknown")
        source_counts[src] = source_counts.get(src, 0) + 1
        t = a.get("article_type", "Other")
        type_counts[t] = type_counts.get(t, 0) + 1

    return jsonify({
        "articles": deduped,
        "count": len(deduped),
        "filter": article_filter,
        "mode": mode,
        "article_type": article_type,
        "selected_types": sorted(requested_types or []),
        "selected_journals": selected_journals or [],
        "total_parsed": len(raw_articles),
        "sources": source_counts,
        "types": type_counts,
    })


@app.route("/api/summarize/<path:doi>")
def api_summarize(doi):
    """Generate LLM explanation for one article.

    Accepts optional query params: title, summary (from frontend).
    If provided, skips RSS lookup and uses them directly.
    """
    title = request.args.get("title", "")
    summary = request.args.get("summary", "")

    article = _find_article_by_doi(doi, title=title, summary=summary)
    if not article:
        return jsonify({"error": "Article not found"}), 404

    explanation = summarize_article({
        "title": article["title"],
        "summary": article["summary"],
        "fulltext": article["summary"],
    })
    return jsonify({"doi": doi, "explanation": explanation})


@app.route("/api/download-pdf/<path:doi>")
def api_download_pdf(doi):
    """Download PDF with naming: JournalAbbv_Title_Group.pdf"""
    # Find article metadata
    article = _find_article_by_doi(doi)
    if not article:
        return jsonify({"error": "Article not found"}), 404

    # Auth session
    session = requests.Session()
    session.headers.update({
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
    })
    _load_cookies(session)

    from urllib.parse import urljoin
    pdf_url = article["link"].rstrip("/") + ".pdf"

    try:
        resp = session.get(pdf_url, timeout=60)
        ct = resp.headers.get("Content-Type", "")
        if "application/pdf" not in ct or not resp.content.startswith(b"%PDF"):
            return jsonify({"error": "PDF not accessible. Login may have expired."}), 403

        # Build clean filename
        filename = _build_pdf_filename(article)

        from flask import Response
        return Response(
            resp.content,
            mimetype="application/pdf",
            headers={
                "Content-Disposition": f'attachment; filename="{quote(filename)}"'
            },
        )
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/download-all-pdfs")
def api_download_all_pdfs():
    """Download all current articles as PDFs (ZIP)."""
    import io
    import zipfile

    session = requests.Session()
    session.headers.update({
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
    })
    _load_cookies(session)

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        # Re-fetch articles
        from datetime import timezone as tz, timedelta as td
        seen = set()
        cutoff = datetime.now(tz.utc) - td(days=LOOKBACK_DAYS)

        for journal_name, rss_url in JOURNALS.items():
            feed = feedparser.parse(rss_url)
            for entry in feed.entries:
                doi = entry.get("prism_doi", entry.get("id", ""))
                if doi in seen:
                    continue
                title = _sanitize(entry.get("title", ""))
                summary_html = entry.get("summary", "")
                summary = _sanitize(re.sub(r"<[^>]+>", "", summary_html))
                if not _match_quantum(f"{title} {summary}"):
                    continue

                try:
                    pub = datetime(*entry.published_parsed[:6], tzinfo=tz.utc)
                except Exception:
                    try:
                        pub = datetime(*entry.updated_parsed[:6], tzinfo=tz.utc)
                    except Exception:
                        continue
                if pub < cutoff:
                    continue

                authors = [a.get("name", "") for a in entry.get("authors", [])]
                group = authors[-1].split()[-1] if authors else "unknown"
                link = entry.get("link", "")

                pdf_url = link.rstrip("/") + ".pdf"
                try:
                    r = session.get(pdf_url, timeout=30)
                    if "application/pdf" in r.headers.get("Content-Type", "") and r.content.startswith(b"%PDF"):
                        art = {"title": title, "journal": journal_name, "group": group}
                        fn = _build_pdf_filename(art)
                        zf.writestr(fn, r.content)
                        seen.add(doi)
                except Exception:
                    continue

    buf.seek(0)
    today = datetime.now().strftime("%Y-%m-%d")
    from flask import Response
    return Response(
        buf.getvalue(),
        mimetype="application/zip",
        headers={
            "Content-Disposition": f'attachment; filename="quantum_papers_{today}.zip"'
        },
    )


@app.route("/api/download-selected-pdfs", methods=["POST"])
def api_download_selected_pdfs():
    """Download selected articles as PDFs in a ZIP.

    POST body: { "articles": [{ "doi":..., "link":..., "title":..., "journal":..., "group":... }, ...] }
    Returns ZIP of all accessible PDFs.
    """
    import io
    import zipfile

    data = request.get_json()
    if not data or not data.get("articles"):
        return jsonify({"error": "No articles provided"}), 400

    articles = data["articles"]

    session = requests.Session()
    session.headers.update({
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
    })
    _load_cookies(session)

    buf = io.BytesIO()
    downloaded = 0
    failed = 0

    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for art in articles:
            doi = art.get("doi", "")
            link = art.get("link", "")
            if not link and doi:
                nature_id = doi.split("/")[-1] if "/" in doi else doi
                link = f"https://www.nature.com/articles/{nature_id}"

            pdf_url = link.rstrip("/") + ".pdf"

            try:
                resp = session.get(pdf_url, timeout=30)
                ct = resp.headers.get("Content-Type", "")
                if "application/pdf" in ct and resp.content.startswith(b"%PDF"):
                    filename = _build_pdf_filename(art)
                    # Avoid duplicate filenames in ZIP
                    if filename in zf.namelist():
                        base = filename.rsplit(".", 1)[0]
                        filename = f"{base}_{doi.split('/')[-1][:8]}.pdf"
                    zf.writestr(filename, resp.content)
                    downloaded += 1
                else:
                    failed += 1
            except Exception:
                failed += 1

    buf.seek(0)
    today = datetime.now().strftime("%Y-%m-%d")
    from flask import Response
    return Response(
        buf.getvalue(),
        mimetype="application/zip",
        headers={
            "Content-Disposition": f'attachment; filename="selected_papers_{today}.zip"'
        },
    )


@app.route("/api/download-md/<path:doi>")
def api_download_md(doi):
    """Download article explanation as Markdown."""
    article = _find_article_by_doi(doi)
    if not article:
        return jsonify({"error": "Article not found"}), 404

    explanation = request.args.get("explanation", "")
    if not explanation:
        return jsonify({"error": "No explanation provided"}), 400

    md = f"""# {article['title']}

**期刊**: {article['journal']}
**作者**: {', '.join(article.get('authors', []))}
**DOI**: [{article['doi']}](https://doi.org/{article['doi']})
**发表日期**: {article.get('published', '')[:10]}

---

## 原文摘要

{article['summary']}

---

## 本文讲解

{explanation}

---

*Generated by Quantum Paper Daily Digest*
"""

    from flask import Response
    fn = _build_pdf_filename(article).replace('.pdf', '.md')
    return Response(
        md,
        mimetype="text/markdown",
        headers={
            "Content-Disposition": f'attachment; filename="{quote(fn)}"'
        },
    )


# ---- LLM Relevance Filter ----


def _llm_filter(articles):
    """Filter articles by asking DeepSeek if each is quantum-related.

    Returns list of articles that the LLM judges as quantum-relevant.
    Each article gets a 'relevance' field with LLM judgment and reason.
    """
    from openai import OpenAI
    from config import DEEPSEEK_API_KEY, DEEPSEEK_BASE_URL

    client = OpenAI(api_key=DEEPSEEK_API_KEY, base_url=DEEPSEEK_BASE_URL)
    results = []

    for i, art in enumerate(articles):
        print(f"  LLM filter [{i+1}/{len(articles)}]: {art['title'][:70]}...")
        prompt = (
            f"Determine if the following academic paper is related to QUANTUM SCIENCE.\n\n"
            f"Title: {art['title']}\n"
            f"Abstract: {art['summary']}\n\n"
            f"Quantum science includes: quantum computing, quantum communication, "
            f"quantum sensing, quantum optics, quantum materials, quantum information, "
            f"quantum cryptography, quantum simulation, quantum measurement, "
            f"quantum dots, quantum wells, quantum photonics, quantum entanglement, "
            f"superconducting qubits, trapped ions, topological quantum, etc.\n\n"
            f"Answer ONLY with: YES or NO, followed by a brief one-sentence reason."
        )
        try:
            resp = client.chat.completions.create(
                model="deepseek-chat",
                messages=[{"role": "user", "content": prompt}],
                temperature=0.1,
                max_tokens=100,
            )
            answer = resp.choices[0].message.content.strip()
            is_quantum = answer.upper().startswith("YES")
            art["relevance"] = answer
            art["is_quantum_llm"] = is_quantum
            if is_quantum:
                results.append(art)
                print(f"    -> YES: {answer[4:] if answer.startswith('YES') else answer}")
            else:
                print(f"    -> NO: {answer[3:] if answer.startswith('NO') else answer}")
        except Exception as e:
            print(f"    -> LLM error: {e}, falling back to keyword match")
            # Fallback to keyword match on LLM failure
            from fetcher import _match_quantum
            if _match_quantum(f"{art['title']} {art['summary']}"):
                art["relevance"] = "YES (keyword fallback)"
                art["is_quantum_llm"] = True
                results.append(art)

    return results


def _llm_judge_all(articles):
    """Judge ALL articles with DeepSeek — keep every article, add is_quantum_llm field.

    Unlike _llm_filter, this returns ALL articles (not just quantum ones).
    The frontend uses is_quantum_llm for its quantum/all toggle.
    """
    from openai import OpenAI
    from config import DEEPSEEK_API_KEY, DEEPSEEK_BASE_URL

    client = OpenAI(api_key=DEEPSEEK_API_KEY, base_url=DEEPSEEK_BASE_URL)

    for i, art in enumerate(articles):
        print(f"  LLM judge [{i+1}/{len(articles)}]: {art['title'][:70]}...")
        prompt = (
            f"Determine if the following academic paper is related to QUANTUM SCIENCE.\n\n"
            f"Title: {art['title']}\n"
            f"Abstract: {art['summary']}\n\n"
            f"Quantum science includes: quantum computing, quantum communication, "
            f"quantum sensing, quantum optics, quantum materials, quantum information, "
            f"quantum cryptography, quantum simulation, quantum measurement, "
            f"quantum dots, quantum wells, quantum photonics, quantum entanglement, "
            f"superconducting qubits, trapped ions, topological quantum, etc.\n\n"
            f"Answer ONLY with: YES or NO, followed by a brief one-sentence reason."
        )
        try:
            resp = client.chat.completions.create(
                model="deepseek-chat",
                messages=[{"role": "user", "content": prompt}],
                temperature=0.1,
                max_tokens=100,
            )
            answer = resp.choices[0].message.content.strip()
            is_quantum = answer.upper().startswith("YES")
            art["is_quantum_llm"] = is_quantum
            art["relevance"] = answer
            label = "YES" if is_quantum else "NO"
            print(f"    -> {label}: {answer[4:] if answer.startswith('YES') else answer[3:] if answer.startswith('NO') else answer}")
        except Exception as e:
            print(f"    -> LLM error: {e}, falling back to keyword match")
            from fetcher import _match_quantum
            kw_match = _match_quantum(f"{art['title']} {art['summary']}")
            art["is_quantum_llm"] = kw_match
            art["relevance"] = "YES (keyword fallback)" if kw_match else "NO (keyword fallback)"

    return articles


@app.route("/api/llm-filter", methods=["POST"])
def api_llm_filter():
    """Judge all articles with LLM for quantum relevance.

    POST body: JSON array of articles (each with title, summary).
    Returns all articles with is_quantum_llm and relevance fields added.
    """
    articles = request.get_json()
    if not articles:
        return jsonify({"articles": [], "quantum_count": 0, "total": 0})

    judged = _llm_judge_all(articles)
    quantum_count = sum(1 for a in judged if a.get("is_quantum_llm"))

    return jsonify({
        "articles": judged,
        "quantum_count": quantum_count,
        "total": len(judged),
    })


# ---- Helpers ----


def _find_article_by_doi(doi, title=None, summary=None, journal=None):
    """Find article metadata by DOI.

    Searches RSS feeds first. Falls back to constructing a Nature URL from the DOI.
    Optional title/summary/journal override (from frontend) skip the RSS lookup entirely.
    """
    import feedparser

    # If frontend provided article data, use it directly
    if title and summary:
        nature_id = doi.split("/")[-1] if "/" in doi else doi
        link = f"https://www.nature.com/articles/{nature_id}"
        return {
            "doi": doi, "title": title, "summary": summary,
            "link": link, "journal": journal or "",
            "published": "", "authors": [], "group": "unknown",
        }

    # Search RSS feeds
    for journal_name, rss_url in JOURNALS.items():
        feed = feedparser.parse(rss_url)
        for entry in feed.entries:
            if entry.get("prism_doi", entry.get("id", "")) == doi:
                t = _sanitize(entry.get("title", ""))
                summary_html = entry.get("summary", "")
                s = _sanitize(re.sub(r"<[^>]+>", "", summary_html))
                s = re.sub(r"^[^.]+\.[^.]+\.[^;]+;\s*doi:[\d./-]+\s*", "", s).strip()
                authors = [a.get("name", "") for a in entry.get("authors", [])]
                group = authors[-1].split()[-1] if authors else "unknown"
                return {
                    "doi": doi, "title": t, "summary": s,
                    "link": entry.get("link", ""),
                    "journal": journal_name,
                    "published": entry.get("published", ""),
                    "authors": authors, "group": group,
                }

    # Fallback: construct Nature URL from DOI
    nature_id = doi.split("/")[-1] if "/" in doi else doi
    link = f"https://www.nature.com/articles/{nature_id}"
    return {
        "doi": doi, "title": title or doi, "summary": summary or "",
        "link": link, "journal": journal or "",
        "published": "", "authors": [], "group": "unknown",
    }


def _build_pdf_filename(article):
    """Build filename: JournalAbbv_TitleFirstWords_Group.pdf"""
    # Journal abbreviation
    journal_abbr = {
        "Nature": "Nature",
        "Nature Photonics": "NatPhoton",
        "Nature Nanotechnology": "NatNano",
        "Nature Physics": "NatPhys",
        "Nature Electronics": "NatElectron",
        "Nature Sensors": "NatSensors",
        "Nature Communications": "NatComms",
        "npj Quantum Information": "npjQI",
    }.get(article.get("journal", ""), "Nature")

    # Title: take first 5-8 words, remove special chars
    title = article.get("title", "Article")
    title = re.sub(r"[^\w\s-]", "", title)
    words = title.split()
    short_title = "_".join(words[:7]) if len(words) > 7 else "_".join(words)
    short_title = short_title[:80]  # limit length

    # Group
    group = article.get("group", "unknown")

    fn = f"{journal_abbr}_{short_title}_{group}.pdf"
    # Remove consecutive underscores and other issues
    fn = re.sub(r"_+", "_", fn)
    return fn


# ---- Startup ----

if __name__ == "__main__":
    import webbrowser
    import os

    port = 5050
    templates_dir = BASE_DIR / "templates"
    templates_dir.mkdir(exist_ok=True)

    print(f"""
╔══════════════════════════════════════════════╗
║   Quantum Paper Daily Digest - Web App      ║
║   http://localhost:{port}                      ║
╚══════════════════════════════════════════════╝
""")
    webbrowser.open(f"http://localhost:{port}")
    app.run(host="0.0.0.0", port=port, debug=False)
