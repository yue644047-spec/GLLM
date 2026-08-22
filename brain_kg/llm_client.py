"""LLM 客户端：优先调用 OpenAI 兼容接口（如本地 Qwen / OpenAI），未配置时回退模拟回复"""
import re
import requests

from config import Config

_CJK_RE = re.compile(r"[\u4e00-\u9fff]")


def generate_response(prompt: str, temperature: float = 0.7, json_mode: bool = False) -> str:
    if not Config.LLM_BASE_URL:
        return f"[模拟LLM] 根据路径生成回答 (T={temperature})"

    url = f"{Config.LLM_BASE_URL}/chat/completions"
    headers = {"Content-Type": "application/json"}
    if Config.LLM_API_KEY:
        headers["Authorization"] = f"Bearer {Config.LLM_API_KEY}"

    payload = {
        "model": Config.LLM_MODEL,
        "messages": [{"role": "user", "content": prompt}],
        "temperature": temperature,
    }
    if json_mode:
        # JSON 模式：强制 LLM 输出合法 JSON（DeepSeek/OpenAI 均支持）
        payload["response_format"] = {"type": "json_object"}
    resp = requests.post(url, json=payload, headers=headers, timeout=Config.LLM_TIMEOUT)
    resp.raise_for_status()
    data = resp.json()
    return data["choices"][0]["message"]["content"]


def translate_to_english(text: str) -> str:
    """把中文术语翻译成英文（用于 arXiv 检索）。

    - 纯英文/数字原样返回，不调 LLM；
    - 含中文且配置了 LLM 时翻译；LLM 不可用或输出异常时回退原词。
    """
    if not _CJK_RE.search(text):
        return text
    if not Config.LLM_BASE_URL:
        return text
    prompt = (
        "Translate the Chinese knowledge-graph term below into its standard English technical "
        "term, suitable for an arXiv paper search. Output ONLY the English term on one line, "
        "no explanations, no quotes.\n\n"
        f"中文: {text}"
    )
    try:
        en = generate_response(prompt, temperature=0).strip()
        en = re.sub(r"[\"'‘’“”]", "", en).splitlines()[0].strip()
        if en and not _CJK_RE.search(en) and len(en) <= 200:
            return en
    except Exception:
        pass
    return text
