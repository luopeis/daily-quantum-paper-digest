import os
from string import Template
from pathlib import Path
from dotenv import load_dotenv

load_dotenv()

BASE_DIR = Path(__file__).parent
ARTICLES_DIR = BASE_DIR / "articles"
REPORTS_DIR = BASE_DIR / "reports"

ARTICLES_DIR.mkdir(exist_ok=True)
REPORTS_DIR.mkdir(exist_ok=True)

JOURNALS = {
    "Nature": "https://www.nature.com/nature.rss",
    "Nature Photonics": "https://www.nature.com/nphoton.rss",
    "Nature Nanotechnology": "https://www.nature.com/nnano.rss",
    "Nature Physics": "https://www.nature.com/nphys.rss",
    "Nature Electronics": "https://www.nature.com/natelectron.rss",
    "Nature Sensors": "https://www.nature.com/natsensors.rss",
    "Nature Communications": "https://www.nature.com/ncomms.rss",
    "npj Quantum Information": "https://www.nature.com/npjqi.rss",
}

JOURNAL_URLS = {
    "Nature": "https://www.nature.com/nature/",
    "Nature Photonics": "https://www.nature.com/nphoton/",
    "Nature Nanotechnology": "https://www.nature.com/nnano/",
    "Nature Physics": "https://www.nature.com/nphys/",
    "Nature Electronics": "https://www.nature.com/natelectron/",
    "Nature Sensors": "https://www.nature.com/natsensors/",
    "Nature Communications": "https://www.nature.com/ncomms/",
    "npj Quantum Information": "https://www.nature.com/npjqi/",
}

JOURNAL_CLASSES = {
    "Nature": "nature",
    "Nature Photonics": "nphoton",
    "Nature Nanotechnology": "nnano",
    "Nature Physics": "nphys",
    "Nature Electronics": "natelectron",
    "Nature Sensors": "natsensors",
    "Nature Communications": "ncomms",
    "npj Quantum Information": "npjqi",
}

QUANTUM_KEYWORDS = [
    "quantum", "qubit", "qubits", "qutrit", "entanglement", "entangled",
    "superposition", "decoherence", "coherence", "teleportation",
    "quantum dot", "quantum well", "quantum wire", "quantum cascade",
    "quantum key", "qkd", "quantum cryptography", "quantum network",
    "quantum repeater", "quantum memory", "quantum state", "quantum gate",
    "quantum computing", "quantum computer", "quantum simulation",
    "quantum emulator", "quantum processor", "quantum annealer",
    "quantum sensing", "quantum sensor", "quantum metrology",
    "quantum imaging", "quantum lithography", "quantum optics",
    "quantum photonics", "quantum electrodynamics", "quantum transduction",
    "quantum transducer", "quantum information", "quantum error",
    "quantum algorithm", "quantum supremacy", "quantum advantage",
    "quantum phase", "quantum interference", "quantum correlation",
    "quantum fluctuation", "quantum noise", "quantum limit",
    "quantum measurement", "quantum tomography", "quantum control",
    "quantum bit", "photon pair", "photon source", "single-photon",
    "single photon", "two-photon", "entangled photon",
    "spontaneous parametric down", "spdc", "quantum walk",
    "quantum channel", "quantum capacity", "quantum illumination",
    "quantum radar", "quantum lidar", "quantum imaging",
    "no-cloning", "bell inequality", "bell state",
    "ghz state", "w state", "cluster state", "graph state",
    "spin qubit", "superconducting qubit", "ion trap",
    "trapped ion", "nitrogen-vacancy", "nv center", "nv centre",
    "silicon vacancy", "colour center", "color center",
    "quantum emitter", "quantum light", "non-classical light",
    "squeezed state", "squeezed light", "quantum-limited",
    "sub-shot-noise", "heisenberg limit", "quantum fisher",
    "topological photonics", "topological quantum",
    "photon blockade", "polariton", "exciton-polariton",
]

CSTCLOUD_USERNAME = os.getenv("CSTCLOUD_USERNAME", "")
CSTCLOUD_PASSWORD = os.getenv("CSTCLOUD_PASSWORD", "")

DEEPSEEK_API_KEY = os.getenv("DEEPSEEK_API_KEY", "")
DEEPSEEK_BASE_URL = os.getenv("DEEPSEEK_BASE_URL", "https://api.deepseek.com")
DEEPSEEK_FILTER_MODEL = os.getenv("DEEPSEEK_FILTER_MODEL", "deepseek-v4-flash")
DEEPSEEK_TRANSLATE_MODEL = os.getenv("DEEPSEEK_TRANSLATE_MODEL", "deepseek-v4-pro")
DEEPSEEK_EXPLAIN_MODEL = os.getenv("DEEPSEEK_EXPLAIN_MODEL", "deepseek-v4-pro")
DEEPSEEK_DEEP_ANALYSIS_MODEL = os.getenv("DEEPSEEK_DEEP_ANALYSIS_MODEL", "deepseek-v4-pro")

def render_prompt(template, **values):
    """Fill prompt templates while allowing normal braces in prompt text."""
    normalized = {
        key: "" if value is None else str(value)
        for key, value in values.items()
    }
    return Template(template).safe_substitute(normalized)


# ---- LLM Prompts ----
# Edit these templates to tune the app's AI behavior.
# Placeholders use $name syntax, for example $title, $summary, $fulltext.

LLM_FILTER_PROMPT_TEMPLATE = """Determine if the following academic paper is related to QUANTUM SCIENCE.

Title: $title
Abstract: $summary

Quantum science includes: quantum computing, quantum communication,
quantum sensing, quantum optics, quantum materials, quantum information,
quantum cryptography, quantum simulation, quantum measurement,
quantum dots, quantum wells, quantum photonics, quantum entanglement,
superconducting qubits, trapped ions, topological quantum, etc.

Answer ONLY with: YES or NO, followed by a brief one-sentence reason."""

TRANSLATE_SYSTEM_PROMPT = """You are a professional English-to-Simplified-Chinese translator for quantum physics and academic papers.
Translate faithfully and accurately.
Preserve LaTeX, formulas, variables, units, acronyms, proper nouns, and technical terminology.
Do not add explanations, summaries, or extra facts.
Return only a valid JSON object with string fields "title" and "summary".
Escape JSON backslashes correctly when LaTeX is present."""

TRANSLATE_USER_PROMPT_TEMPLATE = """Translate the following paper title and abstract into Simplified Chinese.

Title:
$title

Abstract:
$summary"""

EXPLAIN_SYSTEM_PROMPT = """你是一位量子物理学领域的资深研究员，擅长用通俗易懂的语言向研究者同行讲解前沿论文。
请对以下论文进行中文讲解，结构如下：

1. **研究背景**（2-3句）：该研究领域当前面临的核心挑战
2. **核心创新**（2-3句）：本文最关键的科学突破
3. **方法概述**（3-4句）：作者使用的关键技术手段和实验方案
4. **意义与展望**（2-3句）：该成果对量子领域的潜在影响

要求：
- 语言精炼，每部分控制篇幅
- 面向有物理背景的读者，可使用专业术语但需解释关键概念
- 突出与量子科技（quantum）的关联"""

EXPLAIN_USER_PROMPT_TEMPLATE = """论文标题：$title

摘要：$abstract$fulltext_section"""

EXPLAIN_FULLTEXT_SECTION_TEMPLATE = """

全文内容：
$fulltext"""

DEEP_ANALYSIS_SYSTEM_PROMPT = """你是一位量子物理方向的资深研究员和论文阅读教练。
请基于用户提供的论文全文或可获得正文，生成严格的中文 Markdown 深入分析报告。
要求准确、克制、可追溯；不要编造全文中没有的结果。"""

DEEP_ANALYSIS_USER_PROMPT_TEMPLATE = """请对下面这篇论文做深入分析。只输出 Markdown，不要输出额外说明。

论文信息：
- 标题：$title
- 期刊：$journal
- DOI：$doi
- 链接：$link

摘要：
$summary

可用全文：
$fulltext

报告结构请使用：
# 深入分析报告
## 论文基本信息
## 研究背景与核心问题
## 方法与技术路线
## 主要结果
## 关键证据与图表解读
## 创新点
## 局限性与需要谨慎解读之处
## 对量子领域的意义
## 后续可追问的问题

如果全文不可访问，只能看到摘要，请在报告开头明确说明“当前报告主要基于摘要/可访问页面内容”。"""

DEEP_CHAT_SYSTEM_PROMPT = """你是一位量子物理论文讨论助手。
请严格基于论文报告、可用全文片段和对话历史回答。
如果证据不足，要明确说不确定。
输出中文 Markdown。"""

DEEP_CHAT_USER_PROMPT_TEMPLATE = """论文标题：$title
DOI：$doi

已有深入分析报告：
$report

相关全文片段：
$excerpts

最近对话：
$history

用户追问：
$question

请用 Markdown 回答，必要时引用你依据的是报告、摘要还是全文片段。"""

DEEP_CHAT_HISTORY_USER_LABEL = "用户"
DEEP_CHAT_HISTORY_ASSISTANT_LABEL = "助手"
DEEP_CHAT_EMPTY_HISTORY_TEXT = "暂无"

TRUNCATED_TEXT_NOTICE_TEMPLATE = """

[中间内容因长度限制已省略；原文已缓存在本地。]

"""

LOOKBACK_DAYS = 3  # check articles published within this many days
