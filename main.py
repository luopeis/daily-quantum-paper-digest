import sys
import time
from collections import defaultdict

from config import LOOKBACK_DAYS
from auth import authenticate
from fetcher import fetch_articles, download_fulltext
from summarizer import summarize_articles
from report import generate_report


def main():
    print("=" * 60)
    print("  Quantum Paper Daily Digest")
    print(f"  Journals: Nature Photonics, Nature Nanotechnology")
    print(f"  Lookback: {LOOKBACK_DAYS} days")
    print("=" * 60)

    # Step 0: Authenticate (does browser login if needed)
    print("\n[0/3] Authenticating with CSTCloud...")
    auth_session = authenticate(headless=False)
    if auth_session is None:
        print("  Authentication skipped (no credentials or failed).")
        print("  Will use RSS abstracts for content.\n")
    else:
        print("  Authentication OK.\n")

    # Step 1: Fetch articles
    print("[1/3] Fetching articles from RSS feeds...")
    articles = fetch_articles()
    print(f"  Found {len(articles)} quantum-related articles.\n")

    if not articles:
        print("No new quantum-related articles found today. Generating empty report...")
        generate_report(defaultdict(list))
        print("Done.")
        return

    for a in articles:
        print(f"  - [{a['journal'][:4]}] {a['title'][:100]} ({a.get('published','')[:10]})")

    # Step 2: Download full text / PDF
    print(f"\n[2/3] Downloading full text for {len(articles)} articles...")
    for i, article in enumerate(articles):
        print(f"  [{i+1}/{len(articles)}]: {article['title'][:70]}...")
        download_fulltext(article, session=auth_session)
        time.sleep(1.5)

    # Step 3: Summarize
    print(f"\n[3/3] Generating Chinese explanations via LLM...")
    articles = summarize_articles(articles)

    articles_by_date = defaultdict(list)
    for a in articles:
        articles_by_date[a["journal"]].append(a)

    md_path, html_path = generate_report(articles_by_date)

    print(f"\n{'=' * 60}")
    print(f"Done! Report generated:")
    print(f"  Markdown: {md_path}")
    print(f"  HTML:     {html_path}")
    print(f"{'=' * 60}")


if __name__ == "__main__":
    main()
