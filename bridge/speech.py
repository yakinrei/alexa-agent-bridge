"""Speech text cleanup and summarization for Alexa TTS (zero external deps)."""

from __future__ import annotations

import re

_CODE_BLOCK_RE = re.compile(r"(```[\s\S]*?```|~~~[\s\S]*?~~~)")
_HTML_COMMENT_RE = re.compile(r"<!--[\s\S]*?-->")
_PLUGIN_CARD_RE = re.compile(r"<plugin-card[^>]*>[\s\S]*?</plugin-card>", re.IGNORECASE)
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_MD_IMAGE_RE = re.compile(r"!\[[^\]]*\]\([^)]*\)")
_MD_LINK_RE = re.compile(r"\[([^\]]+)\]\(([^)]+)\)")
_URL_RE = re.compile(r"https?://[^\s)\]`\"']+", re.IGNORECASE)
_URI_RE = re.compile(r"(?:file|customization)://[^\s)\]`\"']+", re.IGNORECASE)
_WIN_PATH_RE = re.compile(r"[A-Za-z]:\\(?:[^\s`\"'()<>|*?]+\\)+([^\s`\"'()<>|*?\\]+)")
_EMOJI_RE = re.compile(r"[\U0001F300-\U0001FAFF\u2600-\u27BF\uFE0F]")
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])\s+|(?<=[。！？])")


def clean_markdown_for_speech(raw_text: str) -> str:
    """Strip code blocks, tables, URLs, paths, emojis, and markdown syntax."""
    if not raw_text:
        return ""
    text = str(raw_text)
    text = _CODE_BLOCK_RE.sub("\n__CODE_BLOCK__\n", text)
    text = re.sub(r"(?:^|\n)[^\n]*:\s*\n+__CODE_BLOCK__", "\n", text)
    text = text.replace("__CODE_BLOCK__", " ")

    text = _HTML_COMMENT_RE.sub(" ", text)
    text = _PLUGIN_CARD_RE.sub(" ", text)
    text = _HTML_TAG_RE.sub(" ", text)
    text = _MD_IMAGE_RE.sub(" ", text)
    text = _MD_LINK_RE.sub(r"\1", text)

    cleaned_lines: list[str] = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            cleaned_lines.append("")
            continue
        if re.match(r"^\|.*\|$", line) or re.match(r"^[\s|:\-]+$", line):
            continue
        if re.match(r"^[-*_]{3,}$", line):
            continue
        line = re.sub(r"^>\s*", "", line)
        line = re.sub(r"^\[!(?:NOTE|TIP|IMPORTANT|WARNING|CAUTION)\]\s*", "", line, flags=re.IGNORECASE)
        if re.match(r"^#{1,6}\s+", line):
            heading = re.sub(r"^#{1,6}\s+", "", line)
            heading = re.sub(r"[*_`]", "", heading).strip()
            if len(heading) < 28 and not re.search(r"[.!?。！？]$", heading):
                continue
            line = heading + "."
        line = re.sub(r"^(?:[-*+•▪▸►]|\d+[.)])\s+", "", line)
        cleaned_lines.append(line)

    text = "\n".join(cleaned_lines)
    text = re.sub(r"https?://(?:localhost|127\.0\.0\.1):(\d+)(?:/[^\s)\]`\"']*)?", r"localhost \1", text, flags=re.IGNORECASE)
    text = _URL_RE.sub(" ", text)
    text = _URI_RE.sub(" ", text)
    text = _WIN_PATH_RE.sub(r"\1", text)

    text = re.sub(r"`([^`]+)`", r"\1", text)
    text = re.sub(r"\*\*([^*]+)\*\*", r"\1", text)
    text = re.sub(r"__([^_]+)__", r"\1", text)
    text = re.sub(r"\*([^*\n]+)\*", r"\1", text)
    text = re.sub(r"~~([^~]+)~~", r"\1", text)
    text = re.sub(r"\s*(?:→|->|=>)\s*", " - ", text)
    text = _EMOJI_RE.sub(" ", text)
    text = re.sub(r"[*_`~#<>{}\[\]|\\]", " ", text)

    paragraphs = [re.sub(r"\s+", " ", p).strip() for p in re.split(r"\n+", text)]
    paragraphs = [p for p in paragraphs if p]
    joined = " ".join(p if re.search(r"[.!?:;。！？]$", p) else f"{p}." for p in paragraphs)
    joined = re.sub(r"\s+([.,!?;:])", r"\1", joined)
    joined = re.sub(r"\.{2,}", ".", joined)
    return re.sub(r"\s+", " ", joined).strip()


def summarize_for_speech(raw_text: str, max_chars: int = 260, fallback: str = "") -> str:
    """Return 1-3 clean sentences suitable for Alexa TTS within max_chars."""
    cleaned = clean_markdown_for_speech(raw_text)
    if not cleaned:
        return fallback
    sentences = [s.strip() for s in _SENTENCE_SPLIT_RE.split(cleaned) if s.strip()]
    if len(sentences) > 1:
        sentences = [s for s in sentences if not s.endswith(":")]
    if not sentences:
        return fallback

    acc = ""
    for sent in sentences:
        candidate = f"{acc} {sent}".strip() if acc else sent
        if len(candidate) <= max_chars:
            acc = candidate
            if len(acc) >= int(max_chars * 0.7):
                break
        elif not acc:
            cut = sent[:max_chars]
            clause_idx = max(cut.rfind("; "), cut.rfind(", "), cut.rfind(" — "))
            if clause_idx > int(max_chars * 0.5):
                cut = cut[:clause_idx]
            else:
                space_idx = cut.rfind(" ")
                if space_idx > int(max_chars * 0.5):
                    cut = cut[:space_idx]
            acc = re.sub(r"[,;:\-\s]+$", "", cut).strip()
            if acc and not re.search(r"[.!?。！？]$", acc):
                acc += "."
            break
        else:
            break
    return acc or fallback
