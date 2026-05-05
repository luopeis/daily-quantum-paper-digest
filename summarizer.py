import time

from openai import OpenAI

from config import (
    DEEPSEEK_API_KEY,
    DEEPSEEK_BASE_URL,
    DEEPSEEK_EXPLAIN_MODEL,
    EXPLAIN_FULLTEXT_SECTION_TEMPLATE,
    EXPLAIN_SYSTEM_PROMPT,
    EXPLAIN_USER_PROMPT_TEMPLATE,
    EXPLAIN_MAX_TOKENS, render_prompt,
)

client = OpenAI(api_key=DEEPSEEK_API_KEY, base_url=DEEPSEEK_BASE_URL)


def summarize_article(article, retries=3):
    title = article.get("title", "")
    abstract = article.get("summary", "")
    fulltext = article.get("fulltext", "")

    if fulltext and len(fulltext) > 8000:
        fulltext = fulltext[:8000]

    fulltext_section = ""
    if (
        fulltext
        and "Download failed" not in fulltext
        and "[Full text not accessible" not in fulltext
    ):
        fulltext_section = render_prompt(
            EXPLAIN_FULLTEXT_SECTION_TEMPLATE,
            fulltext=fulltext,
        )

    user_msg = render_prompt(
        EXPLAIN_USER_PROMPT_TEMPLATE,
        title=title,
        abstract=abstract,
        fulltext_section=fulltext_section,
    )

    for attempt in range(retries):
        try:
            resp = client.chat.completions.create(
                model=DEEPSEEK_EXPLAIN_MODEL,
                messages=[
                    {"role": "system", "content": EXPLAIN_SYSTEM_PROMPT},
                    {"role": "user", "content": user_msg},
                ],
                temperature=0.3,
                max_tokens=EXPLAIN_MAX_TOKENS,
            )
            return resp.choices[0].message.content
        except Exception as e:
            if attempt < retries - 1:
                time.sleep(2 ** attempt)
            else:
                return f"[LLM 讲解生成失败: {e}]"


def summarize_articles(articles):
    results = []
    for i, article in enumerate(articles):
        print(f"  Summarizing [{i+1}/{len(articles)}]: {article['title'][:80]}...")
        article["explanation"] = summarize_article(article)
        results.append(article)
    return results
