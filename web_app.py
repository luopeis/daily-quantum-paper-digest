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
    LOOKBACK_DAYS, BASE_DIR, ENABLE_PDF_DOWNLOADS, ENABLE_BROWSER_LOGIN,
)
from fetcher import (
    _sanitize, _get_session, _match_quantum, CACHE_FILE, parse_rss_feed,
    download_fulltext, discover_pdf_urls,
)
from summarizer import summarize_article

app = Flask(__name__, static_folder=None)

# ---- API Routes ----


@app.route("/")
def index():
    return send_file(BASE_DIR / "templates" / "index.html")


@app.route("/api/journals")
def api_journals():
    from config import JOURNAL_URLS, JOURNAL_CLASSES
    journals = [
        {
            "name": name,
            "url": url,
            "css_class": JOURNAL_CLASSES.get(name, "nature"),
        }
        for name, url in JOURNAL_URLS.items()
    ]
    return jsonify({"journals": journals})


@app.route("/api/login-status")
def login_status():
    ok = False
    if ENABLE_PDF_DOWNLOADS and COOKIE_FILE.exists():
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
    return jsonify({
        "logged_in": ok,
        "pdf_downloads_enabled": ENABLE_PDF_DOWNLOADS,
        "browser_login_enabled": ENABLE_BROWSER_LOGIN,
    })


@app.route("/api/login")
def api_login():
    """Trigger browser login in background thread."""
    if not ENABLE_BROWSER_LOGIN:
        return jsonify({
            "success": False,
            "message": "Browser login is disabled in this deployment.",
        }), 403

    result = {"success": False, "message": ""}

    def do_login():
        sess = authenticate(headless=False)
        result["success"] = True
        result["message"] = "Login completed."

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
            from crossref import (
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
        for article in parse_rss_feed(journal_name, rss_url):
            pub_dt = article.pop("published_dt", None)
            # Date filter: skip articles without parsed date OR outside range
            if pub_dt is None or not (cutoff_start <= pub_dt < cutoff_end):
                continue

            # Detect article type for RSS entries (heuristic — correct_article_types() is final authority)
            title_lower = article["title"].lower()
            summary_lower = article["summary"].lower()
            rss_type = "Review Article" if ("review" in title_lower or "review" in summary_lower) else "Other"

            article["source"] = "rss"
            article["article_type"] = rss_type
            article["explanation"] = None
            raw_articles.append(article)

    # Source 2: CrossRef API (backs up RSS, always used)
    api_articles = []
    try:
        from crossref import search_articles as api_search, filter_quantum_keyword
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
        from crossref import correct_article_types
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


@app.route("/api/translate", methods=["POST"])
def api_translate():
    """Translate one article title and abstract to Simplified Chinese."""
    data = request.get_json(silent=True) or {}
    title = str(data.get("title") or "").strip()
    summary = str(data.get("summary") or "").strip()

    if not title and not summary:
        return jsonify({"error": "No title or summary provided"}), 400

    try:
        translation = _translate_article_text(title, summary)
        return jsonify({"translation": translation})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


def _translate_article_text(title, summary):
    """Use the configured LLM to translate article title and abstract."""
    from openai import OpenAI
    from config import (
        DEEPSEEK_API_KEY, DEEPSEEK_BASE_URL, DEEPSEEK_TRANSLATE_MODEL,
        TRANSLATE_SYSTEM_PROMPT, TRANSLATE_USER_PROMPT_TEMPLATE,
        TRANSLATE_MAX_TOKENS, render_prompt,
    )

    if not DEEPSEEK_API_KEY:
        raise RuntimeError("DEEPSEEK_API_KEY is not configured")

    client = OpenAI(api_key=DEEPSEEK_API_KEY, base_url=DEEPSEEK_BASE_URL)
    user_msg = render_prompt(
        TRANSLATE_USER_PROMPT_TEMPLATE,
        title=title,
        summary=summary,
    )

    resp = client.chat.completions.create(
        model=DEEPSEEK_TRANSLATE_MODEL,
        messages=[
            {"role": "system", "content": TRANSLATE_SYSTEM_PROMPT},
            {"role": "user", "content": user_msg},
        ],
        temperature=0.1,
        max_tokens=TRANSLATE_MAX_TOKENS,
    )
    content = resp.choices[0].message.content or ""
    parsed = _parse_llm_json(content)

    translated_title = str(
        parsed.get("title") or parsed.get("translated_title") or ""
    ).strip()
    translated_summary = str(
        parsed.get("summary") or parsed.get("translated_summary") or ""
    ).strip()

    if title and not translated_title:
        raise ValueError("LLM response did not include a translated title")
    if summary and not translated_summary:
        raise ValueError("LLM response did not include a translated summary")

    return {
        "title": translated_title or title,
        "summary": translated_summary or summary,
    }


def _parse_llm_json(content):
    """Parse strict JSON, with a small fallback for fenced/model-prefixed JSON."""
    try:
        return json.loads(content)
    except json.JSONDecodeError:
        start = content.find("{")
        end = content.rfind("}")
        if start == -1 or end == -1 or end <= start:
            raise ValueError("LLM response was not valid JSON")
        return json.loads(content[start:end + 1])


@app.route("/api/deep-analysis", methods=["POST"])
def api_deep_analysis():
    """Download full text, generate a Markdown report, and cache it by DOI."""
    data = request.get_json(silent=True) or {}
    article = _article_from_payload(data)
    doi = article.get("doi", "")
    if not doi:
        return jsonify({"error": "No DOI provided"}), 400

    refresh = bool(data.get("refresh"))
    cache = _load_deep_cache(doi)
    if cache and cache.get("report") and not refresh:
        return jsonify({
            "report": cache.get("report", ""),
            "history": cache.get("history", []),
            "cached": True,
            "fulltext_status": cache.get("fulltext_status", ""),
        })

    try:
        session = _get_session()
        _load_cookies(session)
        article = download_fulltext(article, session=session)
        fulltext = article.get("fulltext", "") or article.get("summary", "")
        report = _generate_deep_report(article, fulltext)

        cache = {
            "doi": doi,
            "article": _cacheable_article(article),
            "fulltext": fulltext,
            "fulltext_path": article.get("fulltext_path", ""),
            "pdf_path": article.get("pdf_path", ""),
            "fulltext_status": _fulltext_status(fulltext),
            "report": report,
            "history": [],
            "updated_at": datetime.now().isoformat(timespec="seconds"),
        }
        _save_deep_cache(doi, cache)

        return jsonify({
            "report": report,
            "history": [],
            "cached": False,
            "fulltext_status": cache["fulltext_status"],
        })
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/deep-chat", methods=["POST"])
def api_deep_chat():
    """Answer a follow-up question using cached report and full text."""
    data = request.get_json(silent=True) or {}
    doi = str(data.get("doi") or "").strip()
    question = str(data.get("question") or "").strip()
    if not doi:
        return jsonify({"error": "No DOI provided"}), 400
    if not question:
        return jsonify({"error": "No question provided"}), 400

    cache = _load_deep_cache(doi)
    if not cache or not cache.get("report"):
        return jsonify({"error": "Run deep analysis before asking follow-up questions"}), 400

    try:
        article = cache.get("article") or _article_from_payload(data)
        history = cache.get("history", [])
        answer = _answer_deep_question(
            article=article,
            report=cache.get("report", ""),
            fulltext=cache.get("fulltext", ""),
            history=history,
            question=question,
        )
        history = history + [
            {
                "role": "user",
                "content": question,
                "created_at": datetime.now().isoformat(timespec="seconds"),
            },
            {
                "role": "assistant",
                "content": answer,
                "created_at": datetime.now().isoformat(timespec="seconds"),
            },
        ]
        cache["history"] = history
        cache["updated_at"] = datetime.now().isoformat(timespec="seconds")
        _save_deep_cache(doi, cache)

        return jsonify({"answer": answer, "history": history})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/deep-download/<path:doi>")
def api_deep_download(doi):
    """Download cached deep report and chat history as Markdown."""
    cache = _load_deep_cache(doi)
    if not cache or not cache.get("report"):
        return jsonify({"error": "No deep analysis found"}), 404

    md = _build_deep_markdown(cache)
    article = cache.get("article", {})
    filename = _build_pdf_filename({
        "title": article.get("title", "deep-analysis"),
        "journal": article.get("journal", ""),
        "group": article.get("group", "analysis"),
    }).replace(".pdf", "_deep_analysis.md")

    from flask import Response
    return Response(
        md,
        mimetype="text/markdown; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="{quote(filename)}"'
        },
    )


def _article_from_payload(data):
    doi = str(data.get("doi") or "").strip()
    title = str(data.get("title") or doi or "Article").strip()
    summary = str(data.get("summary") or "").strip()
    link = str(data.get("link") or "").strip()
    if not link and doi:
        nature_id = doi.split("/")[-1] if "/" in doi else doi
        link = f"https://www.nature.com/articles/{nature_id}"

    authors = data.get("authors") or []
    if not isinstance(authors, list):
        authors = [str(authors)]

    return {
        "doi": doi,
        "title": title,
        "summary": summary,
        "link": link,
        "journal": str(data.get("journal") or ""),
        "published": str(data.get("published") or ""),
        "authors": authors,
        "group": str(data.get("group") or "unknown"),
    }


def _cacheable_article(article):
    keys = [
        "doi", "title", "summary", "link", "journal", "published", "authors",
        "group", "pdf_path", "fulltext_path",
    ]
    return {k: article.get(k, [] if k == "authors" else "") for k in keys}


def _deep_cache_path(doi):
    slug = hashlib.md5(doi.encode("utf-8")).hexdigest()[:12]
    return ARTICLES_DIR / f"{slug}_deep.json"


def _load_deep_cache(doi):
    path = _deep_cache_path(doi)
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None


def _save_deep_cache(doi, cache):
    ARTICLES_DIR.mkdir(exist_ok=True)
    _deep_cache_path(doi).write_text(
        json.dumps(cache, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def _fulltext_status(fulltext):
    if not fulltext:
        return "empty"
    if fulltext.startswith("[Download failed"):
        return "download_failed"
    if fulltext.startswith("[Full text not accessible"):
        return "abstract_fallback"
    return "fulltext"


def _llm_client():
    from openai import OpenAI
    from config import DEEPSEEK_API_KEY, DEEPSEEK_BASE_URL

    if not DEEPSEEK_API_KEY:
        raise RuntimeError("DEEPSEEK_API_KEY is not configured")
    return OpenAI(api_key=DEEPSEEK_API_KEY, base_url=DEEPSEEK_BASE_URL)


def _generate_deep_report(article, fulltext):
    from config import (
        DEEPSEEK_DEEP_ANALYSIS_MODEL,
        DEEP_ANALYSIS_SYSTEM_PROMPT,
        DEEP_ANALYSIS_USER_PROMPT_TEMPLATE,
        DEEP_ANALYSIS_MAX_CHARS, DEEP_ANALYSIS_MAX_TOKENS,
        get_reasoning_effort, render_prompt,
    )

    client = _llm_client()
    text_for_model = _fit_text(fulltext, max_chars=DEEP_ANALYSIS_MAX_CHARS)
    user_msg = render_prompt(
        DEEP_ANALYSIS_USER_PROMPT_TEMPLATE,
        title=article.get("title", ""),
        journal=article.get("journal", ""),
        doi=article.get("doi", ""),
        link=article.get("link", ""),
        summary=article.get("summary", ""),
        fulltext=text_for_model,
    )

    resp = client.chat.completions.create(
        model=DEEPSEEK_DEEP_ANALYSIS_MODEL,
        messages=[
            {"role": "system", "content": DEEP_ANALYSIS_SYSTEM_PROMPT},
            {"role": "user", "content": user_msg},
        ],
        temperature=0.2,
        max_tokens=DEEP_ANALYSIS_MAX_TOKENS,
        reasoning_effort=get_reasoning_effort(),
    )
    return (resp.choices[0].message.content or "").strip()


def _answer_deep_question(article, report, fulltext, history, question):
    from config import (
        DEEPSEEK_DEEP_ANALYSIS_MODEL,
        DEEP_CHAT_SYSTEM_PROMPT,
        DEEP_CHAT_USER_PROMPT_TEMPLATE,
        DEEP_CHAT_MAX_REPORT_CHARS, DEEP_CHAT_MAX_EXCERPTS_CHARS,
        DEEP_CHAT_MAX_HISTORY_ROUNDS, DEEP_CHAT_MAX_TOKENS,
        get_reasoning_effort, render_prompt,
    )

    client = _llm_client()
    excerpts = _relevant_excerpts(fulltext, question, max_chars=DEEP_CHAT_MAX_EXCERPTS_CHARS)

    system_msg = render_prompt(
        DEEP_CHAT_SYSTEM_PROMPT,
        title=article.get("title", ""),
        doi=article.get("doi", ""),
        report=_fit_text(report, max_chars=DEEP_CHAT_MAX_REPORT_CHARS),
        excerpts=excerpts,
    )

    messages = [{"role": "system", "content": system_msg}]
    for h in history[-DEEP_CHAT_MAX_HISTORY_ROUNDS:]:
        role = h.get("role")
        if role in ("user", "assistant"):
            messages.append({"role": role, "content": h.get("content", "")})

    user_msg = render_prompt(DEEP_CHAT_USER_PROMPT_TEMPLATE, question=question)
    messages.append({"role": "user", "content": user_msg})

    resp = client.chat.completions.create(
        model=DEEPSEEK_DEEP_ANALYSIS_MODEL,
        messages=messages,
        temperature=0.2,
        max_tokens=DEEP_CHAT_MAX_TOKENS,
        reasoning_effort=get_reasoning_effort(),
    )
    return (resp.choices[0].message.content or "").strip()


def _fit_text(text, max_chars):
    from config import TRUNCATED_TEXT_NOTICE_TEMPLATE

    text = str(text or "").strip()
    if len(text) <= max_chars:
        return text
    head = text[: int(max_chars * 0.7)]
    tail = text[-int(max_chars * 0.25):]
    return f"{head}{TRUNCATED_TEXT_NOTICE_TEMPLATE}{tail}"


def _extract_search_terms(question):
    """Extract English scientific keywords from a Chinese question for fulltext search."""
    from config import FILTER_MAX_TOKENS

    if not re.search(r"[\u4e00-\u9fff]", question):
        return set()

    client = _llm_client()
    prompt = (
        "Extract 5-10 key English scientific terms from this question "
        "for searching an English academic paper. "
        "Return ONLY the terms separated by commas, no explanation.\n\n"
        f"Question: {question}"
    )
    try:
        resp = client.chat.completions.create(
            model="deepseek-v4-flash",
            messages=[{"role": "user", "content": prompt}],
            temperature=0.1,
            max_tokens=FILTER_MAX_TOKENS,
        )
        terms_text = resp.choices[0].message.content.strip()
        return {t.strip().lower() for t in terms_text.split(",") if t.strip()}
    except Exception as e:
        print(f"    Search term extraction failed: {e}")
        return set()


def _relevant_excerpts(fulltext, question, max_chars=18000):
    text = str(fulltext or "").strip()
    if not text:
        return ""
    if len(text) <= max_chars:
        return text

    # Extract terms from question: English words + Chinese phrases
    terms = {
        t.lower()
        for t in re.findall(r"[A-Za-z][A-Za-z0-9_-]{3,}|[\u4e00-\u9fff]{2,}", question)
    }
    # Add English keywords extracted via LLM when question is in Chinese
    terms |= _extract_search_terms(question)

    paragraphs = [p.strip() for p in re.split(r"\n{2,}", text) if p.strip()]
    if not terms:
        return _fit_text(text, max_chars)

    scored = []
    for idx, para in enumerate(paragraphs):
        low = para.lower()
        score = sum(1 for term in terms if term in low)
        if score:
            scored.append((score, idx, para))

    if not scored:
        return _fit_text(text, max_chars)

    selected = []
    used = 0
    for _score, _idx, para in sorted(scored, key=lambda x: (-x[0], x[1])):
        if used + len(para) > max_chars:
            continue
        selected.append(para)
        used += len(para)
        if used >= max_chars:
            break

    return "\n\n---\n\n".join(selected) or _fit_text(text, max_chars)



def _build_deep_markdown(cache):
    article = cache.get("article", {})
    lines = [
        f"# {article.get('title', 'Deep Analysis')}",
        "",
        f"- 期刊：{article.get('journal', '')}",
        f"- DOI：{article.get('doi', '')}",
        f"- 链接：{article.get('link', '')}",
        f"- 生成时间：{cache.get('updated_at', '')}",
        "",
        "---",
        "",
        cache.get("report", ""),
    ]

    history = cache.get("history", [])
    if history:
        lines.extend(["", "---", "", "# 后续对话", ""])
        for item in history:
            heading = "用户" if item.get("role") == "user" else "AI"
            lines.extend([
                f"## {heading}（{item.get('created_at', '')}）",
                "",
                item.get("content", ""),
                "",
            ])

    return "\n".join(lines).strip() + "\n"


@app.route("/api/download-pdf/<path:doi>")
def api_download_pdf(doi):
    """Download PDF with naming: JournalAbbv_Title_Group.pdf"""
    if not ENABLE_PDF_DOWNLOADS:
        return jsonify({
            "error": "PDF downloads are disabled on the hosted site. Run the app locally to download PDFs.",
        }), 403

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

    # Clean session for OA fallback
    clean = requests.Session()
    clean.headers.update({
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
    })

    # Discover real PDF URLs from the article page (citation_pdf_url meta etc.)
    pdf_urls, _soup, session = discover_pdf_urls(article["link"], session)

    def _try_download_pdf(sess, urls):
        """Try each URL in order, return PDF content or None."""
        for url in urls:
            try:
                resp = sess.get(url, timeout=60)
                ct = resp.headers.get("Content-Type", "")
                if "application/pdf" in ct and resp.content.startswith(b"%PDF"):
                    return resp.content
            except Exception:
                continue
        return None

    try:
        content = _try_download_pdf(session, pdf_urls)
        if content is None:
            content = _try_download_pdf(clean, pdf_urls)

        if content is None:
            return jsonify({"error": "PDF not accessible. Login may have expired."}), 403

        filename = _build_pdf_filename(article)

        from flask import Response
        return Response(
            content,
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
    if not ENABLE_PDF_DOWNLOADS:
        return jsonify({
            "error": "PDF downloads are disabled on the hosted site. Run the app locally to download PDFs.",
        }), 403

    import io
    import zipfile

    session = requests.Session()
    session.headers.update({
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
    })
    _load_cookies(session)
    clean_session = requests.Session()
    clean_session.headers.update({
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
    })

    def _try_download_pdf(sess, urls):
        """Try each URL in order, return PDF content or None."""
        for url in urls:
            try:
                r = sess.get(url, timeout=30)
                if "application/pdf" in r.headers.get("Content-Type", "") and r.content.startswith(b"%PDF"):
                    return r.content
            except Exception:
                continue
        return None

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        from datetime import timezone as tz, timedelta as td
        seen = set()
        cutoff = datetime.now(tz.utc) - td(days=LOOKBACK_DAYS)

        for journal_name, rss_url in JOURNALS.items():
            for article in parse_rss_feed(journal_name, rss_url):
                doi = article["doi"]
                if doi in seen:
                    continue
                if not _match_quantum(f"{article['title']} {article['summary']}"):
                    continue

                pub_dt = article.get("published_dt")
                if pub_dt is None or pub_dt < cutoff:
                    continue

                link = article["link"]
                pdf_urls = [link.rstrip("/") + ".pdf"]
                content = _try_download_pdf(session, pdf_urls)
                if content is None:
                    # Discover real PDF URL from article page (e.g. citation_pdf_url for OA)
                    pdf_urls2, _soup, _s = discover_pdf_urls(link, session)
                    content = _try_download_pdf(session, pdf_urls2)
                if content is None:
                    content = _try_download_pdf(clean_session, pdf_urls)
                if content is not None:
                    art = {"title": article["title"], "journal": journal_name, "group": article["group"]}
                    fn = _build_pdf_filename(art)
                    zf.writestr(fn, content)
                    seen.add(doi)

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
    if not ENABLE_PDF_DOWNLOADS:
        return jsonify({
            "error": "PDF downloads are disabled on the hosted site. Run the app locally to download PDFs.",
        }), 403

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
    clean_session = requests.Session()
    clean_session.headers.update({
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
    })

    def _try_download_pdf(sess, urls):
        """Try each URL in order, return PDF content or None."""
        for url in urls:
            try:
                r = sess.get(url, timeout=30)
                ct = r.headers.get("Content-Type", "")
                if "application/pdf" in ct and r.content.startswith(b"%PDF"):
                    return r.content
            except Exception:
                continue
        return None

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

            pdf_urls = [link.rstrip("/") + ".pdf"]

            try:
                content = _try_download_pdf(session, pdf_urls)
                if content is None:
                    # Discover real PDF URL from article page (e.g. citation_pdf_url for OA)
                    pdf_urls2, _soup, _s = discover_pdf_urls(link, session)
                    content = _try_download_pdf(session, pdf_urls2)
                if content is None:
                    content = _try_download_pdf(clean_session, pdf_urls)
                if content is not None:
                    filename = _build_pdf_filename(art)
                    # Avoid duplicate filenames in ZIP
                    if filename in zf.namelist():
                        base = filename.rsplit(".", 1)[0]
                        filename = f"{base}_{doi.split('/')[-1][:8]}.pdf"
                    zf.writestr(filename, content)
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
    from config import (
        DEEPSEEK_API_KEY, DEEPSEEK_BASE_URL, DEEPSEEK_FILTER_MODEL,
        LLM_FILTER_PROMPT_TEMPLATE, FILTER_MAX_TOKENS, render_prompt,
    )

    client = OpenAI(api_key=DEEPSEEK_API_KEY, base_url=DEEPSEEK_BASE_URL)
    results = []

    for i, art in enumerate(articles):
        print(f"  LLM filter [{i+1}/{len(articles)}]: {art['title'][:70]}...")
        prompt = render_prompt(
            LLM_FILTER_PROMPT_TEMPLATE,
            title=art.get("title", ""),
            summary=art.get("summary", ""),
        )
        try:
            resp = client.chat.completions.create(
                model=DEEPSEEK_FILTER_MODEL,
                messages=[{"role": "user", "content": prompt}],
                temperature=0.1,
                max_tokens=FILTER_MAX_TOKENS,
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
    from config import (
        DEEPSEEK_API_KEY, DEEPSEEK_BASE_URL, DEEPSEEK_FILTER_MODEL,
        LLM_FILTER_PROMPT_TEMPLATE, FILTER_MAX_TOKENS, render_prompt,
    )

    client = OpenAI(api_key=DEEPSEEK_API_KEY, base_url=DEEPSEEK_BASE_URL)

    for i, art in enumerate(articles):
        print(f"  LLM judge [{i+1}/{len(articles)}]: {art['title'][:70]}...")
        prompt = render_prompt(
            LLM_FILTER_PROMPT_TEMPLATE,
            title=art.get("title", ""),
            summary=art.get("summary", ""),
        )
        try:
            resp = client.chat.completions.create(
                model=DEEPSEEK_FILTER_MODEL,
                messages=[{"role": "user", "content": prompt}],
                temperature=0.1,
                max_tokens=FILTER_MAX_TOKENS,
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
    # If frontend provided article data, use it directly
    if title and summary:
        nature_id = doi.split("/")[-1] if "/" in doi else doi
        link = f"https://www.nature.com/articles/{nature_id}"
        return {
            "doi": doi, "title": title, "summary": summary,
            "link": link, "journal": journal or "",
            "published": "", "authors": [], "group": "unknown",
        }

    # Search RSS feeds via shared parser
    for journal_name, rss_url in JOURNALS.items():
        for article in parse_rss_feed(journal_name, rss_url):
            if article.get("doi") == doi:
                article.pop("published_dt", None)
                return article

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


@app.route("/debug/fulltext")
def debug_fulltext():
    """Debug: view cached fulltext for the most recent DOI, or by ?doi= parameter."""
    doi = request.args.get("doi", "")
    if doi:
        cache = _load_deep_cache(doi)
        if not cache:
            return f"<h3>No cache for DOI: {doi}</h3>", 404
        fulltext = cache.get("fulltext", "")
        status = cache.get("fulltext_status", "unknown")
        source = "PDF" if fulltext and not fulltext.startswith("[") else "HTML/fallback"
        return f"""<h3>DOI: {doi}</h3>
<p>Status: {status} | Source: {source} | Length: {len(fulltext):,} chars</p>
<pre style="white-space:pre-wrap;font-size:0.85rem;background:#1a1a1a;color:#eee;padding:1rem;max-height:80vh;overflow-y:auto">{fulltext}</pre>"""
    # No DOI — list all cached DOIs
    import json
    entries = []
    for f in sorted(Path(ARTICLES_DIR).glob("*_deep.json"), reverse=True):
        c = json.loads(f.read_text(encoding="utf-8"))
        doi = c.get("doi", "?")
        status = c.get("fulltext_status", "?")
        length = len(c.get("fulltext", ""))
        title = (c.get("article") or {}).get("title", "?")[:80]
        entries.append(f'<li><a href="?doi={doi}">{doi}</a> ({length:,} chars, {status})<br>{title}</li>')
    return f"<h3>Cached fulltext</h3><ul>{''.join(entries)}</ul>"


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
