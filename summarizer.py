import time

from openai import OpenAI

from config import DEEPSEEK_API_KEY, DEEPSEEK_BASE_URL

client = OpenAI(api_key=DEEPSEEK_API_KEY, base_url=DEEPSEEK_BASE_URL)

SYSTEM_PROMPT = """你是一位量子物理学领域的资深研究员，擅长用通俗易懂的语言向研究者同行讲解前沿论文。

请对以下论文进行中文讲解，结构如下：

1. **研究背景**（2-3句）：该研究领域当前面临的核心挑战
2. **核心创新**（2-3句）：本文最关键的科学突破
3. **方法概述**（3-4句）：作者使用的关键技术手段和实验方案
4. **意义与展望**（2-3句）：该成果对量子领域的潜在影响

要求：
- 语言精炼，每部分控制篇幅
- 面向有物理背景的读者，可使用专业术语但需解释关键概念
- 突出与量子科技（quantum）的关联
"""


def summarize_article(article, retries=3):
    title = article.get("title", "")
    abstract = article.get("summary", "")
    fulltext = article.get("fulltext", "")

    if fulltext and len(fulltext) > 8000:
        fulltext = fulltext[:8000]

    user_msg = f"论文标题：{title}\n\n摘要：{abstract}"
    if fulltext and "Download failed" not in fulltext and "[Full text not accessible" not in fulltext:
        user_msg += f"\n\n全文内容：\n{fulltext}"

    for attempt in range(retries):
        try:
            resp = client.chat.completions.create(
                model="deepseek-chat",
                messages=[
                    {"role": "system", "content": SYSTEM_PROMPT},
                    {"role": "user", "content": user_msg},
                ],
                temperature=0.3,
                max_tokens=2048,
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
