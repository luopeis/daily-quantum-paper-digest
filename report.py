import re
from datetime import datetime
from pathlib import Path

import markdown as md_lib

from config import JOURNALS, REPORTS_DIR

CSS = """
<style>
body { font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif; max-width: 900px; margin: 0 auto; padding: 2rem; background: #fafafa; color: #222; }
h1 { border-bottom: 3px solid #1a73e8; padding-bottom: 0.5rem; color: #1a73e8; }
h2 { margin-top: 2.5rem; color: #174ea6; font-size: 1.3rem; }
h3 { margin-top: 0; color: #444; font-size: 1rem; }
.article { background: white; border-radius: 8px; padding: 1.5rem; margin: 1.5rem 0; box-shadow: 0 1px 3px rgba(0,0,0,0.1); }
.article a { color: #1a73e8; word-break: break-all; }
.meta { color: #666; font-size: 0.85rem; margin-bottom: 1rem; }
.meta span { margin-right: 1.5rem; }
.section { margin: 0.8rem 0; }
.section strong { color: #174ea6; }
hr { border: none; border-top: 1px solid #eee; margin: 1.5rem 0; }
</style>
"""


def _escape_html(text):
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _build_markdown(articles_by_date, date_str):
    lines = [
        f"# 量子论文日报 — {date_str}",
        "",
        f"> 自动抓取自 {', '.join(f'**{j}**' for j in JOURNALS)}，共 {sum(len(v) for v in articles_by_date.values())} 篇量子相关文章。",
        "",
        "---",
        "",
    ]

    for journal, articles in articles_by_date.items():
        if not articles:
            continue
        lines.append(f"## {journal}（{len(articles)} 篇）")
        lines.append("")
        for art in articles:
            authors = ", ".join(art.get("authors", []))
            pub = art.get("published", "")[:10]
            doi = art.get("doi", "")
            lines.append(f"### [{art['title']}]({art['link']})")
            lines.append("")
            lines.append(f"**{authors}**")
            lines.append("")
            lines.append(f"- 期刊: {journal}")
            lines.append(f"- 发表日期: {pub}")
            lines.append(f"- DOI: [{doi}](https://doi.org/{doi})")
            lines.append("")
            lines.append("**原文摘要：**")
            lines.append("")
            lines.append(f"> {art.get('summary', 'N/A')}")
            lines.append("")
            lines.append("**本文讲解：**")
            lines.append("")
            explanation = art.get("explanation", "")
            if "[LLM 讲解生成失败" in explanation:
                explanation += f"\n\n（摘要版本：{art.get('summary', '')}）"
            lines.append(explanation)
            lines.append("")
            lines.append("---")
            lines.append("")
    return "\n".join(lines)


def _build_html(md_text):
    body = md_lib.markdown(md_text, extensions=["fenced_code", "tables", "nl2br"])
    # Convert h3 to clickable links with icon
    body = re.sub(
        r'<h3>\[(.*?)\]\((.*?)\)</h3>',
        r'<h3><a href="\2" target="_blank">\1</a></h3>',
        body,
    )
    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
{CSS}
</head>
<body>
{body}
</body>
</html>"""


def generate_report(articles_by_date):
    today = datetime.now().strftime("%Y-%m-%d")
    md_text = _build_markdown(articles_by_date, today)

    md_path = REPORTS_DIR / f"{today}.md"
    md_path.write_text(md_text, encoding="utf-8")

    html_text = _build_html(md_text)
    html_path = REPORTS_DIR / f"{today}.html"
    html_path.write_text(html_text, encoding="utf-8")

    print(f"Reports written: {md_path}, {html_path}")
    return str(md_path), str(html_path)
