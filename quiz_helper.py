# -*- coding: utf-8 -*-
"""
选择题快速识图辅助工具 (Windows - OpenAI / Gemini 双引擎高准版)
- Alt+Q: 全屏 2K 原画质截图 -> 主力视觉推理模型判题（支持自动无缝容灾切换备选引擎）
- Alt+E: 双模型并行交叉复核 (两套视觉模型同时独立推导，一致显示 ✓)
- Alt+W: 立即隐藏 / 重新显示上一题答案 / 在线心跳自检
- Alt+Shift+Q: 退出后台进程
"""

from __future__ import annotations

import base64
from concurrent.futures import ThreadPoolExecutor
import ctypes
from ctypes import wintypes
import io
import json
import logging
import os
from pathlib import Path
import queue
import re
import sys
import threading
import time
import tkinter as tk
from tkinter import font as tkfont
from tkinter import messagebox, simpledialog
from urllib.parse import urlparse
import urllib.request

from PIL import Image, ImageGrab
import requests


# ---------------------------------------------------------------------------
# 1. 开启 Windows 高分屏 DPI 感知，确保 2K/4K 全屏原画质截图不丢像素
# ---------------------------------------------------------------------------
def enable_dpi_awareness() -> None:
    if sys.platform != "win32":
        return
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


enable_dpi_awareness()

BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "config.json"
LOG_PATH = BASE_DIR / "quiz_helper.log"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[
        logging.FileHandler(LOG_PATH, encoding="utf-8"),
        logging.StreamHandler(sys.stdout),
    ],
)
logger = logging.getLogger("quiz_helper")

# ---------------------------------------------------------------------------
# 2. Win32 常量与 64 位函数签名
# ---------------------------------------------------------------------------
user32 = ctypes.windll.user32

user32.GetParent.argtypes = [wintypes.HWND]
user32.GetParent.restype = wintypes.HWND
user32.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
user32.GetWindowLongW.restype = wintypes.LONG
user32.SetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int, wintypes.LONG]
user32.SetWindowLongW.restype = wintypes.LONG
user32.SetWindowPos.argtypes = [
    wintypes.HWND,
    wintypes.HWND,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_int,
    wintypes.UINT,
]
user32.SetWindowPos.restype = wintypes.BOOL
user32.RegisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int, wintypes.UINT, wintypes.UINT]
user32.RegisterHotKey.restype = wintypes.BOOL
user32.UnregisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int]
user32.UnregisterHotKey.restype = wintypes.BOOL
user32.FindWindowW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR]
user32.FindWindowW.restype = wintypes.HWND
user32.FindWindowExW.argtypes = [wintypes.HWND, wintypes.HWND, wintypes.LPCWSTR, wintypes.LPCWSTR]
user32.FindWindowExW.restype = wintypes.HWND
user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
user32.GetWindowRect.restype = wintypes.BOOL

WM_HOTKEY = 0x0312
WM_QUIT = 0x0012

MOD_ALT = 0x0001
MOD_CONTROL = 0x0002
MOD_SHIFT = 0x0004
MOD_WIN = 0x0008
MOD_NOREPEAT = 0x4000

GWL_EXSTYLE = -20
WS_EX_LAYERED = 0x00080000
WS_EX_TRANSPARENT = 0x00000020
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_NOACTIVATE = 0x08000000

HWND_TOPMOST = wintypes.HWND(-1)
SWP_NOACTIVATE = 0x0010
SWP_SHOWWINDOW = 0x0040

VK_MAP: dict[str, int] = {
    "space": 0x20,
    "tab": 0x09,
    "enter": 0x0D,
    "return": 0x0D,
    "esc": 0x1B,
    "escape": 0x1B,
    "`": 0xC0,
    "~": 0xC0,
    "grave": 0xC0,
    "-": 0xBD,
    "=": 0xBB,
    "[": 0xDB,
    "]": 0xDD,
    ";": 0xBA,
    "'": 0xDE,
    ",": 0xBC,
    ".": 0xBE,
    "/": 0xBF,
    "\\": 0xDC,
}
for _i in range(1, 13):
    VK_MAP[f"f{_i}"] = 0x70 + _i - 1
for _c in "abcdefghijklmnopqrstuvwxyz":
    VK_MAP[_c] = ord(_c.upper())
for _d in "0123456789":
    VK_MAP[_d] = ord(_d)


def parse_hotkey(hotkey_str: str) -> tuple[int, int]:
    parts = [p.strip().lower() for p in hotkey_str.split("+") if p.strip()]
    if not parts:
        raise ValueError(f"无效快捷键: {hotkey_str}")

    mods = MOD_NOREPEAT
    vk = 0
    for part in parts:
        if part in ("alt", "menu"):
            mods |= MOD_ALT
        elif part in ("ctrl", "control"):
            mods |= MOD_CONTROL
        elif part == "shift":
            mods |= MOD_SHIFT
        elif part in ("win", "windows", "meta"):
            mods |= MOD_WIN
        elif part in VK_MAP:
            vk = VK_MAP[part]
        else:
            raise ValueError(f"不支持的按键名称 '{part}' (来自 '{hotkey_str}')")

    if vk == 0:
        raise ValueError(f"快捷键缺少主键: {hotkey_str}")
    return mods, vk


# ---------------------------------------------------------------------------
# 3. 配置读写
# ---------------------------------------------------------------------------
DEFAULT_CONFIG: dict = {
    "provider": "openai",
    "openai_base_url": "https://api.openai.com/v1",
    "openai_api_key": "",
    "openai_model": "gpt-4o",
    "openai_fallback_models": ["gpt-4o-mini"],
    "enable_web_search": True,
    "reasoning_effort": "high",
    "verify_reasoning_effort": "high",
    "gemini_api_key": "",
    "model": "gemini-2.5-flash",
    "fallback_models": [
        "gemini-2.5-flash-lite",
    ],
    "base_url": "https://generativelanguage.googleapis.com",
    "proxy": "",
    "thinking_budget": None,
    "hotkey_capture": "alt+q",
    "hotkey_verify": "alt+e",
    "hotkey_toggle_last": "alt+w",
    "hotkey_quit": "alt+shift+q",
    "max_image_width": 0,
    "jpeg_quality": 94,
    "display": {
        "position": "tray-left",
        "offset_x": 10,
        "offset_y": 0,
        "auto_hide_seconds": 7.0,
        "font_family": "Segoe UI",
        "font_size": 12,
        "font_bold": True,
        "text_color": "#1F1F1F",
        "outline_color": "",
        "transparent_background": True,
        "bg_color": "#1E1E1E",
        "opacity": 0.92,
        "show_loading_indicator": True,
        "loading_text": "·",
        "verify_loading_text": "··",
    },
}


def load_config() -> dict:
    cfg = json.loads(json.dumps(DEFAULT_CONFIG))
    if CONFIG_PATH.exists():
        try:
            user_cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
            for k, v in user_cfg.items():
                if k == "display" and isinstance(v, dict):
                    cfg["display"].update(v)
                else:
                    cfg[k] = v
        except Exception as exc:
            logger.warning("读取 config.json 失败，使用默认配置: %s", exc)
    else:
        save_config(cfg)
    return cfg


def save_config(cfg: dict) -> None:
    CONFIG_PATH.write_text(
        json.dumps(cfg, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


# ---------------------------------------------------------------------------
# 4. 高清原画质截图与 GPT-6.3 / Gemini-4 双引擎严谨推理
# ---------------------------------------------------------------------------
SYSTEM_PROMPT = """你是一位治学极其严谨的大学全科竞赛与考试解题专家，同时具备实时联网搜索（web_search）能力。请仔细审阅屏幕截图中的客观题并给出满分答案。

【核心审题与推理准则（必须在内部思考中完整执行）】
1. 智能联网检索原题与权威资料（关键！）：
   - 当截图中的题目属于**听力题（页面无听力原文，如剑雅 IELTS、四六级、托福听力等）**、**未完整截入阅读原文的阅读题**、**真题/网课题库原题**，或涉及**具体法规条文、史实时政、专业细节**时：**必须立即调用联网搜索（web_search）检索题干特征词/标题以获取听力原文或官方标准答案**，严禁因缺少音频就直接放弃输出 `?`！
   - 当题目条件已完全自洽（如数学公式计算、概率推导、代码逻辑题），可直接严谨推导并反向验算；若有丝毫拿不准，同样可调用联网搜索核实。
2. 精准审题与符号辨识：
   - 仔细辨认数学/代码细节：上下标（如 x² 与 x³、a₁ 与 aᵢ）、上划线/补集（Ā）、导数撇号（f'(x)）、负号（-）、不等号方向（<, ≤, >, ≥）、矩阵转置/逆（Aᵀ, A⁻¹）、逻辑符号及代码标点。
   - 特别警惕否定词陷阱：看清题干问的是“正确的”还是“错误的 / 不正确的 / 不属于 / 不可能的”。
   - 绝对不要被截图中已勾选、已高亮或鼠标悬停的选项误导！页面上已选中的状态可能是错的，你必须完全独立重新推导或查证。
3. 准确识别题型：
   - 单选题（标注“单选”或选项前为圆形单选框 ○）：选出唯一最准确的一项。
   - 多选题（标注“多选/多项/不定项”或选项前为方形复选框 □）：必须对 A、B、C、D（及 E/F）每一项逐一独立证明真伪，严防漏选或多选，按字母升序输出（如 ACD）。
   - 判断题（对/错、True/False、正确/错误、√/×）：若选项带 A/B 字母则输出 A(√) 或 B(×)，若无字母仅输出 √ 或 ×。
4. 多题同屏规则：
   - 若页面主答题区只有 1 道当前焦点题目（忽略侧边/底部题号导航栏），只输出该题答案。
   - 若页面纵向平铺了多道题目，仅作答**题干和全部选项均完整显示在屏幕内**的题目（严格跳过底部边缘被截断、看不全选项的半道题，例如只露出了题干没露出选项的题不要输出），按页面真实题号顺序输出（最多 8 道），以空格分隔，例如：11A 12B 13A

【最终输出格式铁律（非思考部分）】
- 严禁输出任何解释过程、引用链接、多余标点或 Markdown！
- 单题仅输出答案本身，例如：B 或 ACD 或 √
- 多题仅输出“题号+答案”，例如：11A 12B 13A
- 仅当屏幕中完全没有任何题目（或全网检索后仍完全无法作答）时，才输出：?"""


def capture_primary_screen_b64(max_width: int = 0, jpeg_quality: int = 94) -> str:
    """截取整个主屏幕，默认保留 100% 原生分辨率以确保公式角标和细小符号清晰无损。"""
    img = ImageGrab.grab(all_screens=False)
    if img.mode != "RGB":
        img = img.convert("RGB")
    w, h = img.size
    if max_width and max_width > 0 and w > max_width:
        new_h = int(h * (max_width / w))
        img = img.resize((max_width, new_h), Image.Resampling.LANCZOS)

    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=jpeg_quality, subsampling=0, optimize=True)
    return base64.b64encode(buf.getvalue()).decode("ascii")


def is_local_url(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    return host in ("localhost", "127.0.0.1", "::1")


def resolve_proxies(cfg: dict, target_url: str) -> dict[str, str] | None:
    if is_local_url(target_url):
        return None
    proxy = (cfg.get("proxy") or "").strip()
    if proxy:
        return {"http": proxy, "https": proxy}
    sys_proxies = urllib.request.getproxies()
    if sys_proxies:
        return sys_proxies
    return None


def clean_answer_text(raw: str) -> str:
    text = raw.strip()
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.DOTALL).strip()
    text = re.sub(r"^```[a-zA-Z]*\s*", "", text)
    text = re.sub(r"\s*```$", "", text)
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if lines:
        text = lines[-1]
    text = re.sub(r"^(答案[是为：:]\s*|Answer[:\s]*)", "", text, flags=re.IGNORECASE).strip()
    text = text.rstrip("。.!！")
    if len(text) > 56:
        text = text[:56] + "…"
    return text or "?"


def _call_openai_responses_search(
    image_b64: str,
    model: str,
    effort: str | None,
    cfg: dict,
    timeout_sec: int = 55,
) -> tuple[int, str]:
    """通过 OpenAI /v1/responses 接口启用内置 web_search 联网搜题与深度推理。"""
    api_key = (cfg.get("openai_api_key") or os.environ.get("OPENAI_API_KEY") or "").strip()
    base_url = (cfg.get("openai_base_url") or "https://api.openai.com/v1").rstrip("/")
    url = f"{base_url}/responses"

    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    payload: dict = {
        "model": model,
        "instructions": SYSTEM_PROMPT,
        "tools": [{"type": "web_search"}],
        "input": [
            {
                "role": "user",
                "content": [
                    {
                        "type": "input_text",
                        "text": "请审题（若为听力题/原题题库请联网搜索原文与标准答案）并仅按格式输出最终答案：",
                    },
                    {
                        "type": "input_image",
                        "image_url": f"data:image/jpeg;base64,{image_b64}",
                        "detail": "high",
                    },
                ],
            }
        ],
    }
    if effort:
        payload["reasoning"] = {"effort": effort}

    session = requests.Session()
    if is_local_url(url):
        session.trust_env = False
    proxies = resolve_proxies(cfg, url)

    resp = session.post(url, headers=headers, json=payload, proxies=proxies, timeout=timeout_sec)
    if resp.status_code != 200:
        logger.warning("Responses+Search [%s] HTTP %s: %s", model, resp.status_code, resp.text[:220])
        return resp.status_code, ""

    data = resp.json()
    text_chunks: list[str] = []
    searched = False
    for item in data.get("output") or []:
        itype = item.get("type")
        if itype == "web_search_call":
            searched = True
        elif itype == "message":
            for part in item.get("content") or []:
                if isinstance(part, dict) and part.get("type") in ("output_text", "text") and part.get("text"):
                    text_chunks.append(part["text"])

    if not text_chunks and data.get("output_text"):
        text_chunks.append(str(data["output_text"]))

    ans = clean_answer_text("".join(text_chunks))
    logger.info(
        "GPT+Search [%s | effort=%s | web_search=%s] -> %s",
        model,
        effort,
        searched,
        ans,
    )
    return 200, ans


def _call_openai_model(
    image_b64: str,
    model: str,
    effort: str | None,
    cfg: dict,
    timeout_sec: int = 50,
) -> tuple[int, str]:
    """调用 OpenAI 兼容视觉推理接口（若开启 enable_web_search 优先走 /responses 联网搜索，不支持则自动回退 /chat/completions）。"""
    if cfg.get("enable_web_search", True):
        try:
            code, ans = _call_openai_responses_search(image_b64, model, effort, cfg, timeout_sec=timeout_sec)
            if code == 200 and ans:
                return 200, ans
        except requests.exceptions.RequestException as exc:
            logger.warning("Responses 联网接口异常，回退 chat/completions: %s", exc)

    api_key = (cfg.get("openai_api_key") or os.environ.get("OPENAI_API_KEY") or "").strip()
    base_url = (cfg.get("openai_base_url") or "https://api.openai.com/v1").rstrip("/")
    url = f"{base_url}/chat/completions"

    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    payload: dict = {
        "model": model,
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "请严谨推导并仅按格式输出截图中题目的正确答案："},
                    {
                        "type": "image_url",
                        "image_url": {
                            "url": f"data:image/jpeg;base64,{image_b64}",
                            "detail": "high",
                        },
                    },
                ],
            },
        ],
    }
    if effort:
        payload["reasoning_effort"] = effort

    session = requests.Session()
    if is_local_url(url):
        session.trust_env = False
    proxies = resolve_proxies(cfg, url)

    resp = session.post(url, headers=headers, json=payload, proxies=proxies, timeout=timeout_sec)
    if resp.status_code == 400 and "reasoning_effort" in payload:
        payload.pop("reasoning_effort", None)
        resp = session.post(url, headers=headers, json=payload, proxies=proxies, timeout=timeout_sec)

    if resp.status_code != 200:
        logger.warning("GPT 模型 [%s] HTTP %s: %s", model, resp.status_code, resp.text[:240])
        return resp.status_code, ""

    data = resp.json()
    choices = data.get("choices") or []
    if not choices:
        return 200, "?"

    msg = choices[0].get("message") or {}
    content = msg.get("content") or ""
    if isinstance(content, list):
        content = "".join(
            part.get("text", "") for part in content if isinstance(part, dict) and part.get("type") != "thinking"
        )
    usage = data.get("usage") or {}
    r_tokens = (usage.get("completion_tokens_details") or {}).get("reasoning_tokens", 0)
    ans = clean_answer_text(str(content))
    logger.info("GPT [%s | effort=%s] -> %s (reasoning=%s tokens)", model, effort, ans, r_tokens)
    return 200, ans


def _call_gemini_model(
    image_b64: str,
    model: str,
    cfg: dict,
    timeout_sec: int = 35,
) -> tuple[int, str]:
    """调用单个指定的 Gemini 模型。"""
    api_key = (cfg.get("gemini_api_key") or os.environ.get("GEMINI_API_KEY") or "").strip()
    if not api_key:
        return 401, ""
    base_url = (cfg.get("base_url") or "https://generativelanguage.googleapis.com").rstrip("/")
    url = f"{base_url}/v1beta/models/{model}:generateContent?key={api_key}"

    gen_config: dict = {
        "temperature": 0.0,
        "maxOutputTokens": 8192,
    }
    thinking_budget = cfg.get("thinking_budget")
    if thinking_budget is not None:
        gen_config["thinkingConfig"] = {"thinkingBudget": int(thinking_budget)}

    payload = {
        "systemInstruction": {
            "parts": [{"text": SYSTEM_PROMPT}],
        },
        "contents": [
            {
                "parts": [
                    {"text": "请严谨推导并仅按格式输出截图中题目的正确答案："},
                    {
                        "inline_data": {
                            "mime_type": "image/jpeg",
                            "data": image_b64,
                        }
                    },
                ]
            }
        ],
        "generationConfig": gen_config,
    }

    proxies = resolve_proxies(cfg, url)
    resp = requests.post(url, json=payload, proxies=proxies, timeout=timeout_sec)

    if resp.status_code == 400 and "thinkingConfig" in gen_config:
        gen_config.pop("thinkingConfig", None)
        resp = requests.post(url, json=payload, proxies=proxies, timeout=timeout_sec)

    if resp.status_code != 200:
        logger.warning("Gemini [%s] HTTP %s: %s", model, resp.status_code, resp.text[:240])
        return resp.status_code, ""

    data = resp.json()
    candidates = data.get("candidates") or []
    if not candidates:
        return 200, "?"

    parts = (candidates[0].get("content") or {}).get("parts") or []
    answer_chunks = [
        p.get("text", "")
        for p in parts
        if isinstance(p, dict) and not p.get("thought") and p.get("text")
    ]
    usage = data.get("usageMetadata") or {}
    ans = clean_answer_text("".join(answer_chunks))
    logger.info("Gemini [%s] -> %s (thoughts=%s tokens)", model, ans, usage.get("thoughtsTokenCount", 0))
    return 200, ans


def ask_openai_chain(image_b64: str, cfg: dict, effort: str | None = None) -> str:
    primary = (cfg.get("openai_model") or "gpt-4o").strip()
    fallbacks = cfg.get("openai_fallback_models") or []
    chain = [primary] + [m for m in fallbacks if m and m != primary]
    use_effort = effort or cfg.get("reasoning_effort", "high")

    for model in chain:
        try:
            code, ans = _call_openai_model(image_b64, model, use_effort, cfg, timeout_sec=45)
            if code == 200 and ans:
                return ans
            if code in (401, 403):
                break
        except requests.exceptions.RequestException as exc:
            logger.warning("OpenAI 网关 [%s] 连接异常: %s", model, exc)
            # 本地端口未启动时直接跳出，走 Gemini 容灾
            if is_local_url(cfg.get("openai_base_url", "")):
                break
    return ""


def ask_gemini_chain(image_b64: str, cfg: dict) -> str:
    api_key = (cfg.get("gemini_api_key") or os.environ.get("GEMINI_API_KEY") or "").strip()
    if not api_key:
        return ""
    primary = (cfg.get("model") or "gemini-2.5-flash").strip()
    fallbacks = cfg.get("fallback_models") or []
    chain = [primary] + [m for m in fallbacks if m and m != primary]

    for model in chain:
        try:
            code, ans = _call_gemini_model(image_b64, model, cfg, timeout_sec=35)
            if code == 200 and ans:
                return ans
            if code in (401, 403):
                break
        except requests.exceptions.RequestException as exc:
            logger.warning("Gemini [%s] 请求异常: %s", model, exc)
    return ""


def solve_question(image_b64: str, cfg: dict) -> str:
    """主力判题：优先使用配置的 provider（默认 GPT-6.3-Astra high），失败自动无缝容灾至另一引擎。"""
    provider = (cfg.get("provider") or "openai").lower()
    if provider == "openai":
        ans = ask_openai_chain(image_b64, cfg)
        if ans:
            return ans
        logger.info("本地 GPT 网关未响应，自动无缝切换 Gemini-4 备选引擎")
        ans = ask_gemini_chain(image_b64, cfg)
        return ans or "连接失败"

    ans = ask_gemini_chain(image_b64, cfg)
    if ans:
        return ans
    ans = ask_openai_chain(image_b64, cfg)
    return ans or "连接失败"


def solve_dual_verify(image_b64: str, cfg: dict) -> str:
    """Alt+E 跨引擎双模型交叉验证：主模型与第二引擎并行独立推导比对！"""
    verify_effort = cfg.get("verify_reasoning_effort", "high")
    has_gemini = bool((cfg.get("gemini_api_key") or os.environ.get("GEMINI_API_KEY") or "").strip())

    def call_gpt() -> str:
        return ask_openai_chain(image_b64, cfg, effort=verify_effort)

    def call_second() -> str:
        if has_gemini:
            ans = ask_gemini_chain(image_b64, cfg)
            if ans:
                return ans
        fallbacks = cfg.get("openai_fallback_models") or ["gpt-4o-mini"]
        second_model = fallbacks[0] if fallbacks else "gpt-4o-mini"
        try:
            code, ans = _call_openai_model(image_b64, second_model, "high", cfg, timeout_sec=45)
            return ans if code == 200 else ""
        except Exception:
            return ""

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(call_gpt)
        f2 = pool.submit(call_second)
        a1 = f1.result()
        a2 = f2.result()

    if a1 and a2:
        if a1.replace(" ", "").upper() == a2.replace(" ", "").upper():
            return f"{a1}✓"
        return f"{a1}|{a2}"
    return a1 or a2 or "连接失败"


# ---------------------------------------------------------------------------
# 5. 任务栏最底部透明悬浮文字窗口
# ---------------------------------------------------------------------------
TRANSPARENT_KEY = "#EFEFF0"


class TaskbarOverlay:
    def __init__(self, root: tk.Tk, cfg: dict) -> None:
        self.root = root
        self.cfg = cfg
        self.hide_after_id: str | None = None
        self.visible = False
        self.last_answer = ""
        self.busy = False

        self.win = tk.Toplevel(root)
        self.win.withdraw()
        self.win.overrideredirect(True)
        self.win.attributes("-topmost", True)

        disp = cfg["display"]
        self.transparent_bg = bool(disp.get("transparent_background", True))
        bg = TRANSPARENT_KEY if self.transparent_bg else disp.get("bg_color", "#1E1E1E")
        self.win.configure(bg=bg)

        if self.transparent_bg:
            self.win.wm_attributes("-transparentcolor", TRANSPARENT_KEY)
        else:
            self.win.wm_attributes("-alpha", float(disp.get("opacity", 0.92)))

        weight = "bold" if disp.get("font_bold", True) else "normal"
        self.font = tkfont.Font(
            family=disp.get("font_family", "Segoe UI"),
            size=int(disp.get("font_size", 12)),
            weight=weight,
        )

        self.canvas = tk.Canvas(
            self.win,
            bg=bg,
            highlightthickness=0,
            bd=0,
        )
        self.canvas.pack(fill="both", expand=True)

        self.win.update_idletasks()
        self._apply_win32_styles()

    def _get_toplevel_hwnd(self) -> int:
        frame = self.win.wm_frame()
        if frame and frame != "0x0":
            return int(frame, 16)
        hwnd = self.win.winfo_id()
        parent = user32.GetParent(hwnd)
        return parent or hwnd

    def _apply_win32_styles(self) -> None:
        if sys.platform != "win32":
            return
        hwnd = self._get_toplevel_hwnd()
        ex_style = user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
        ex_style |= WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE
        user32.SetWindowLongW(hwnd, GWL_EXSTYLE, ex_style)

    def show_text(self, text: str, auto_hide: bool = True, record_last: bool = False) -> None:
        if record_last and text:
            self.last_answer = text

        if self.hide_after_id is not None:
            self.root.after_cancel(self.hide_after_id)
            self.hide_after_id = None

        disp = self.cfg["display"]
        bg = TRANSPARENT_KEY if self.transparent_bg else disp.get("bg_color", "#1E1E1E")
        text_color = disp.get("text_color", "#1F1F1F")
        outline_color = (disp.get("outline_color") or "").strip()

        pad_x = 6
        pad_y = 2
        text_w = max(self.font.measure(text), 10)
        text_h = self.font.metrics("linespace")
        win_w = text_w + pad_x * 2
        win_h = text_h + pad_y * 2

        self.canvas.configure(width=win_w, height=win_h, bg=bg)
        self.canvas.delete("all")

        cx = win_w // 2
        cy = win_h // 2

        if outline_color and outline_color.lower() != TRANSPARENT_KEY.lower():
            for dx, dy in ((-1, 0), (1, 0), (0, -1), (0, 1)):
                self.canvas.create_text(
                    cx + dx,
                    cy + dy,
                    text=text,
                    font=self.font,
                    fill=outline_color,
                )

        self.canvas.create_text(
            cx,
            cy,
            text=text,
            font=self.font,
            fill=text_color,
        )

        screen_w = user32.GetSystemMetrics(0)
        screen_h = user32.GetSystemMetrics(1)
        offset_x = int(disp.get("offset_x", 10))
        offset_y = int(disp.get("offset_y", 0))
        pos = (disp.get("position") or "tray-left").lower()

        if pos == "tray-left":
            tray_hwnd = user32.FindWindowW("Shell_TrayWnd", None)
            notify_hwnd = (
                user32.FindWindowExW(tray_hwnd, None, "TrayNotifyWnd", None)
                if tray_hwnd
                else None
            )
            rect = wintypes.RECT()
            if notify_hwnd and user32.GetWindowRect(notify_hwnd, ctypes.byref(rect)):
                x = rect.left - win_w - offset_x
                y = (rect.top + rect.bottom - win_h) // 2 + offset_y
            else:
                x = screen_w - win_w - 485
                y = screen_h - 30 - win_h // 2 + offset_y
        elif pos == "bottom-left":
            x = offset_x
            y = screen_h - win_h - offset_y
        elif pos == "bottom-center":
            x = (screen_w - win_w) // 2 + offset_x
            y = screen_h - win_h - offset_y
        else:
            x = screen_w - win_w - offset_x
            y = screen_h - win_h - offset_y

        self.win.geometry(f"{win_w}x{win_h}+{x}+{y}")
        self.win.deiconify()
        self._apply_win32_styles()

        hwnd = self._get_toplevel_hwnd()
        user32.SetWindowPos(
            hwnd,
            HWND_TOPMOST,
            x,
            y,
            win_w,
            win_h,
            SWP_NOACTIVATE | SWP_SHOWWINDOW,
        )
        self.visible = True

        if auto_hide:
            base_sec = float(disp.get("auto_hide_seconds", 7.0))
            item_count = len(text.split())
            actual_sec = min(18.0, max(base_sec, 4.0 + 2.2 * item_count)) if item_count > 1 else base_sec
            delay_ms = int(actual_sec * 1000)
            if delay_ms > 0:
                self.hide_after_id = self.root.after(delay_ms, self.hide)

    def hide(self) -> None:
        if self.hide_after_id is not None:
            self.root.after_cancel(self.hide_after_id)
            self.hide_after_id = None
        self.win.withdraw()
        self.visible = False

    def toggle_last(self) -> None:
        if self.visible:
            self.hide()
        elif self.last_answer:
            self.show_text(self.last_answer, auto_hide=True, record_last=False)
        else:
            # 尚未答过题时按 Alt+W 作为存活自检，立即闪现“在线” 2 秒
            self.show_text("在线", auto_hide=False, record_last=False)
            self.hide_after_id = self.root.after(2000, self.hide)


# ---------------------------------------------------------------------------
# 6. 全局热键监听线程与主控制器
# ---------------------------------------------------------------------------
HOTKEY_ID_CAPTURE = 1
HOTKEY_ID_TOGGLE = 2
HOTKEY_ID_QUIT = 3
HOTKEY_ID_VERIFY = 4


class QuizHelperApp:
    def __init__(self, test_text: str | None = None) -> None:
        self.cfg = load_config()
        self.root = tk.Tk()
        self.root.withdraw()
        self.event_queue: queue.Queue[str] = queue.Queue()
        self.hotkey_thread_id: int | None = None
        self.test_text = test_text
        self._mutex_handle = None

        if not self.test_text and sys.platform == "win32":
            kernel32 = ctypes.windll.kernel32
            kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
            kernel32.CreateMutexW.restype = wintypes.HANDLE
            self._mutex_handle = kernel32.CreateMutexW(None, False, "Local\\QuizHelperSingletonMutex")
            if kernel32.GetLastError() == 183:  # ERROR_ALREADY_EXISTS
                self.test_text = "已在运行"

        if not self.test_text:
            self._ensure_api_key()

        self.overlay = TaskbarOverlay(self.root, self.cfg)

    def _ensure_api_key(self) -> None:
        has_oai = bool((self.cfg.get("openai_api_key") or os.environ.get("OPENAI_API_KEY") or "").strip())
        has_gem = bool((self.cfg.get("gemini_api_key") or os.environ.get("GEMINI_API_KEY") or "").strip())
        if has_oai or has_gem:
            return
        entered = simpledialog.askstring(
            "配置 API Key",
            "请输入你的 OpenAI / Gemini API Key：",
            parent=self.root,
        )
        if entered and entered.strip():
            val = entered.strip()
            if val.startswith("AIza"):
                self.cfg["gemini_api_key"] = val
                self.cfg["provider"] = "gemini"
            else:
                self.cfg["openai_api_key"] = val
                self.cfg["provider"] = "openai"
            save_config(self.cfg)
        else:
            messagebox.showwarning("未填写 API Key", f"请编辑配置文件填写后再启动：\n{CONFIG_PATH}")
            sys.exit(0)

    def _hotkey_loop(self) -> None:
        self.hotkey_thread_id = ctypes.windll.kernel32.GetCurrentThreadId()
        bindings = [
            (HOTKEY_ID_CAPTURE, self.cfg.get("hotkey_capture", "alt+q"), "capture"),
            (HOTKEY_ID_VERIFY, self.cfg.get("hotkey_verify", "alt+e"), "verify"),
            (HOTKEY_ID_TOGGLE, self.cfg.get("hotkey_toggle_last", "alt+w"), "toggle"),
            (HOTKEY_ID_QUIT, self.cfg.get("hotkey_quit", "alt+shift+q"), "quit"),
        ]
        registered_ids: list[int] = []

        for hk_id, hk_str, action in bindings:
            if not hk_str:
                continue
            try:
                mods, vk = parse_hotkey(hk_str)
                ok = user32.RegisterHotKey(None, hk_id, mods, vk)
                if ok:
                    registered_ids.append(hk_id)
                    logger.info("已注册快捷键 [%s] -> %s", hk_str, action)
                else:
                    logger.error("快捷键 [%s] 注册失败（可能与其他软件冲突）", hk_str)
                    self.event_queue.put(f"hotkey_error:{hk_str}")
            except Exception as exc:
                logger.error("解析快捷键 [%s] 失败: %s", hk_str, exc)

        msg = wintypes.MSG()
        try:
            while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) != 0:
                if msg.message == WM_HOTKEY:
                    if msg.wParam == HOTKEY_ID_CAPTURE:
                        self.event_queue.put("capture")
                    elif msg.wParam == HOTKEY_ID_VERIFY:
                        self.event_queue.put("verify")
                    elif msg.wParam == HOTKEY_ID_TOGGLE:
                        self.event_queue.put("toggle")
                    elif msg.wParam == HOTKEY_ID_QUIT:
                        self.event_queue.put("quit")
                        break
                user32.TranslateMessage(ctypes.byref(msg))
                user32.DispatchMessageW(ctypes.byref(msg))
        finally:
            for hk_id in registered_ids:
                user32.UnregisterHotKey(None, hk_id)

    def _on_capture_triggered(self, dual_verify: bool = False) -> None:
        if self.overlay.busy:
            return
        self.overlay.busy = True

        was_visible = self.overlay.visible
        if was_visible:
            self.overlay.hide()
            self.root.update_idletasks()
            time.sleep(0.03)

        try:
            image_b64 = capture_primary_screen_b64(
                max_width=int(self.cfg.get("max_image_width", 0)),
                jpeg_quality=int(self.cfg.get("jpeg_quality", 94)),
            )
        except Exception as exc:
            logger.exception("截图失败: %s", exc)
            self.overlay.busy = False
            self.overlay.show_text("截图失败", auto_hide=True)
            return

        disp = self.cfg["display"]
        if disp.get("show_loading_indicator", True):
            dot = disp.get("verify_loading_text", "··") if dual_verify else disp.get("loading_text", "·")
            self.overlay.show_text(dot, auto_hide=False, record_last=False)

        def worker() -> None:
            t0 = time.perf_counter()
            try:
                if dual_verify:
                    ans = solve_dual_verify(image_b64, self.cfg)
                else:
                    ans = solve_question(image_b64, self.cfg)
                cost = time.perf_counter() - t0
                logger.info("%s完成 (%.2fs) -> %s", "跨厂商双旗舰复核" if dual_verify else "识别", cost, ans)
            except Exception as exc:
                logger.exception("未预期异常: %s", exc)
                ans = "错误"
            self.event_queue.put(f"answer:{ans}")

        threading.Thread(target=worker, daemon=True).start()

    def _poll_queue(self) -> None:
        try:
            while True:
                item = self.event_queue.get_nowait()
                if item == "capture":
                    self._on_capture_triggered(dual_verify=False)
                elif item == "verify":
                    self._on_capture_triggered(dual_verify=True)
                elif item == "toggle":
                    self.overlay.toggle_last()
                elif item == "quit":
                    self.shutdown()
                    return
                elif item.startswith("answer:"):
                    self.overlay.busy = False
                    ans = item[len("answer:") :]
                    self.overlay.show_text(ans, auto_hide=True, record_last=True)
                elif item.startswith("hotkey_error:"):
                    hk = item[len("hotkey_error:") :]
                    self.overlay.show_text(f"热键冲突:{hk}", auto_hide=True)
        except queue.Empty:
            pass
        self.root.after(40, self._poll_queue)

    def shutdown(self) -> None:
        logger.info("正在退出选择题辅助工具...")
        if self.hotkey_thread_id:
            user32.PostThreadMessageW(self.hotkey_thread_id, WM_QUIT, 0, 0)
        self.overlay.hide()
        self.root.quit()
        self.root.destroy()

    def run(self) -> None:
        if self.test_text is not None:
            self.overlay.show_text(self.test_text, auto_hide=False)
            self.root.after(1500, self.shutdown)
            self.root.mainloop()
            return

        t = threading.Thread(target=self._hotkey_loop, daemon=True)
        t.start()

        self.overlay.show_text("就绪", auto_hide=False)
        self.root.after(1500, self.overlay.hide)

        self.root.after(40, self._poll_queue)
        logger.info(
            "旗舰双引擎已启动 [主引擎=%s/%s(%s)] | 答题:%s | 双旗舰复核:%s | 隐藏/重显:%s | 退出:%s",
            self.cfg.get("provider"),
            self.cfg.get("openai_model"),
            self.cfg.get("reasoning_effort"),
            self.cfg.get("hotkey_capture"),
            self.cfg.get("hotkey_verify"),
            self.cfg.get("hotkey_toggle_last"),
            self.cfg.get("hotkey_quit"),
        )
        self.root.mainloop()


if __name__ == "__main__":
    test_arg = None
    if len(sys.argv) >= 3 and sys.argv[1] == "--self-test":
        test_arg = sys.argv[2]
    app = QuizHelperApp(test_text=test_arg)
    app.run()
