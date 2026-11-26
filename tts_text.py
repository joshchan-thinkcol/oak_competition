"""Text clean-up before TTS, plus the sentence chunker and language guess.

Everything the voice reads passes through `normalize()`. Keep fixes here,
one line each, so Friday-morning changes are small and safe. Tests live in
tests/test_tts_text.py:  .venv/bin/python -m tests.test_tts_text
"""
from __future__ import annotations

import re

# Words MiniMax reads badly or in the wrong language. Order matters: longer first.
REPLACEMENTS = [
    ("VHIS", "自願醫保"),
    ("MPF", "強積金"),
    ("QDAP", "合資格延期年金"),
    ("HK$", "港幣"),
    ("HKD", "港幣"),
    ("US$", "美金"),
    ("USD", "美金"),
    ("&", "同"),
]

_MARKDOWN = re.compile(r"[*#`_>|~\[\]{}<>]")
_EMOJI = re.compile(
    "[\U0001F000-\U0001FAFF\U00002600-\U000027BF\U0000FE0F\U0000200D]"
)
_THOUSANDS = re.compile(r"(?<=\d),(?=\d{3}\b)")
_LONG_DIGITS = re.compile(r"\d{6,}")
# Policy numbers like PH-2026-0000-0000: letters spelt, digits one by one.
_POLICY = re.compile(r"(?<![A-Za-z0-9])[A-Za-z]{1,4}(?:[- ]?\d{2,}){1,6}(?![A-Za-z0-9])")


def _spell_policy(match: re.Match) -> str:
    groups = re.split(r"[- ]", match.group(0))
    parts = []
    for g in groups:
        head = re.match(r"([A-Za-z]*)(\d*)", g)
        letters, digits = head.group(1), head.group(2)
        spelt = " ".join(list(letters.upper()) + list(digits))
        parts.append(spelt)
    return "，".join(p for p in parts if p)
_SPACES = re.compile(r"[ \t]+")


_CJK_SLASH = re.compile(r"(?<=[\u4e00-\u9fff])/(?=[\u4e00-\u9fff])")


def normalize(text: str) -> str:
    """Make text safe for the voice: no symbols, numbers read sensibly."""
    text = _MARKDOWN.sub("", text or "")
    text = _EMOJI.sub("", text)
    for old, new in REPLACEMENTS:
        text = text.replace(old, new)
    text = _POLICY.sub(_spell_policy, text)
    text = _THOUSANDS.sub("", text)  # 1,200 -> 1200
    # Policy and phone numbers: read one digit at a time.
    text = _LONG_DIGITS.sub(lambda m: " ".join(m.group(0)), text)
    text = _CJK_SLASH.sub("、", text)  # 日/月/年 -> 日、月、年 (a slash is read out oddly)
    text = text.replace("\n", "，")
    return _SPACES.sub(" ", text).strip(" ")


HARD_STOPS = set("。！？!?；;\n")
SOFT_STOPS = set("，,、：:")


class Chunker:
    """Cut streaming LLM text into pieces the voice can start on early.

    The first piece is cut at the first comma so audio starts sooner; later
    pieces wait for a full sentence unless they grow long.
    """

    def __init__(self, first_min: int = 4, soft_min: int = 18, hard_max: int = 60):
        self.buf = ""
        self.count = 0
        self.first_min = first_min
        self.soft_min = soft_min
        self.hard_max = hard_max

    def feed(self, delta: str) -> list[str]:
        out = []
        for ch in delta:
            self.buf += ch
            size = len(self.buf.strip())
            cut = False
            if ch in HARD_STOPS and size >= 2:
                cut = True
            elif ch in SOFT_STOPS:
                need = self.first_min if self.count == 0 else self.soft_min
                cut = size >= need
            elif size >= self.hard_max and ch == " ":
                cut = True
            if cut:
                piece = self.buf.strip()
                self.buf = ""
                if piece:
                    self.count += 1
                    out.append(piece)
        return out

    def flush(self) -> list[str]:
        piece = self.buf.strip()
        self.buf = ""
        if piece:
            self.count += 1
            return [piece]
        return []


_CANTO = set("係嘅咗唔冇喺佢哋啲咁嗰乜咩嚟睇畀俾攞啱嘢喎㗎囉噉")
_MANDARIN = set("的是了在没这那什么吗们您吧给说话还沒這麼嗎們給說還和")  # not 呢 or 請: common in polite Cantonese
_SIMPLIFIED = set("们这么吗没说话还给钱险赔单费问题时间医疗请号码过对会个为发现实证书写业务办处认识条应该谢联续额户")


def detect_language(text: str) -> str:
    """'yue', 'en' or 'zh' for this turn. Code-mixed Cantonese stays 'yue'."""
    text = text or ""
    han = sum(1 for c in text if "一" <= c <= "鿿")
    latin_words = len(re.findall(r"[A-Za-z]{2,}", text))
    if han == 0 and latin_words >= 1:
        return "en"
    if latin_words >= 4 and latin_words > han:
        return "en"
    canto = sum(1 for c in text if c in _CANTO)
    mand = sum(1 for c in text if c in _MANDARIN)
    simp = sum(1 for c in text if c in _SIMPLIFIED)
    if simp >= 1 and canto == 0:
        return "zh"
    if "您" in text and canto == 0:
        return "zh"
    if mand >= 2 and mand > canto * 2:
        return "zh"
    return "yue"


_UPSET = (
    "投訴", "激氣", "嬲", "離譜", "唔滿意", "太過分", "搞錯", "點解咁", "冇人理",
    "complain", "ridiculous", "angry", "unacceptable", "投诉", "生气",
)


def sounds_upset(text: str) -> bool:
    low = (text or "").lower()
    return any(word in low for word in _UPSET)


_CLOSING = ("多謝", "唔該晒", "拜拜", "冇嘢喇", "冇其他", "thank", "bye", "谢谢", "再见")


def is_closing(text: str) -> bool:
    low = (text or "").lower()
    return any(word in low for word in _CLOSING)


def is_goodbye(text: str) -> bool:
    """Only a short, clear sign-off ("好，唔該晒，拜拜"), never "thanks, but...". """
    low = (text or "").lower()
    has_bye = any(w in low for w in ("拜拜", "bye", "再見", "再见"))
    has_more = any(w in low for w in ("但係", "不過", "仲有", "but", "?", "？", "想問"))
    return has_bye and not has_more and len(low) <= 25
