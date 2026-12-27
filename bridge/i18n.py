"""Internationalization loader & utterance parsing for 13 official Alexa locales."""

from __future__ import annotations

import difflib
import json
import re
import unicodedata
from pathlib import Path
from typing import Any

LOCALES_DIR = Path(__file__).resolve().parent / "locales"

# Official Alexa locales supported in v1 -> base locale file in bridge/locales/
SUPPORTED_ALEXA_LOCALES: dict[str, str] = {
    "pt-BR": "pt-BR",
    "en-US": "en",
    "en-GB": "en",
    "es-ES": "es",
    "es-MX": "es",
    "es-US": "es",
    "fr-FR": "fr",
    "fr-CA": "fr",
    "de-DE": "de",
    "it-IT": "it",
    "nl-NL": "nl",
    "ja-JP": "ja",
    "hi-IN": "hi",
}

_LOCALE_CACHE: dict[str, dict[str, Any]] = {}


def normalize_key(name: str) -> str:
    """Normalize project names for resilient matching across accents, hyphens, and scripts."""
    text = name.strip().lower()
    nfd = unicodedata.normalize("NFD", text)
    without_marks = "".join(ch for ch in nfd if unicodedata.category(ch) != "Mn")
    cleaned = re.sub(r"[-_+./\\,:;]+", " ", without_marks)
    # Keep Unicode word characters (supports Latin, Devanagari, Japanese Kana/Kanji).
    cleaned = re.sub(r"[^\w ]+", " ", cleaned, flags=re.UNICODE)
    return " ".join(cleaned.split())


def resolve_locale_code(requested: str | None, default_locale: str = "en-US") -> str:
    """Resolve request.locale -> BRIDGE_LOCALE -> en-US."""
    for candidate in (requested, default_locale, "en-US"):
        if not candidate:
            continue
        raw = candidate.strip().replace("_", "-")
        if not raw:
            continue
        for supported in SUPPORTED_ALEXA_LOCALES:
            if supported.lower() == raw.lower():
                return supported
        lang = raw.split("-", 1)[0].lower()
        for supported in SUPPORTED_ALEXA_LOCALES:
            if supported.split("-", 1)[0].lower() == lang:
                return supported
    return "en-US"


def load_locale(locale_code: str | None, default_locale: str = "en-US") -> tuple[str, dict[str, Any]]:
    """Return (resolved_locale_code, locale_data_dict)."""
    resolved = resolve_locale_code(locale_code, default_locale)
    base_name = SUPPORTED_ALEXA_LOCALES[resolved]
    if base_name not in _LOCALE_CACHE:
        path = LOCALES_DIR / f"{base_name}.json"
        if not path.is_file():
            path = LOCALES_DIR / "en.json"
        _LOCALE_CACHE[base_name] = json.loads(path.read_text(encoding="utf-8"))
    return resolved, _LOCALE_CACHE[base_name]


def t(locale_data: dict[str, Any], key: str, **kwargs: Any) -> str:
    """Format a localized speech string safely."""
    template = locale_data.get("speech", {}).get(key) or ""
    if not template:
        fallback_data = load_locale("en-US")[1]
        template = fallback_data.get("speech", {}).get(key, key)
    try:
        return template.format(**kwargs)
    except Exception:
        return template


def is_no_space_locale(locale_data: dict[str, Any]) -> bool:
    """True for scripts like Japanese that do not separate words with spaces."""
    return bool(locale_data.get("no_space_script", False))


def strip_carrier_prefix(text: str, locale_data: dict[str, Any]) -> str:
    """Remove an optional leading carrier phrase (e.g., 'project ', 'in project ', 'プロジェクト')."""
    stripped = text.strip()
    carriers = sorted(locale_data.get("carriers", []), key=len, reverse=True)
    preps = sorted(locale_data.get("prepositions", []), key=len, reverse=True)
    no_space = is_no_space_locale(locale_data)

    norm_text = stripped.lower()
    for prep in preps:
        for carrier in carriers:
            combo = f"{prep}{carrier}" if no_space else f"{prep} {carrier}"
            combo_l = combo.lower()
            if no_space and norm_text.startswith(combo_l):
                return stripped[len(combo) :].lstrip(" 、。,.：:;-")
            if not no_space and norm_text.startswith(combo_l + " "):
                return stripped[len(combo) :].strip()

    for carrier in carriers:
        carrier_l = carrier.lower()
        if no_space and norm_text.startswith(carrier_l):
            return stripped[len(carrier) :].lstrip(" 、。,.：:;-")
        if not no_space and norm_text.startswith(carrier_l + " "):
            return stripped[len(carrier) :].strip()

    return stripped


def match_create_prefix(text: str, locale_data: dict[str, Any]) -> str | None:
    """Return the remainder if text begins with a localized create word, else None."""
    stripped = text.strip()
    if not stripped:
        return None
    create_words = sorted(locale_data.get("create_words", ["create"]), key=len, reverse=True)
    carriers = sorted(locale_data.get("carriers", []), key=len, reverse=True)
    no_space = is_no_space_locale(locale_data)
    lowered = stripped.lower()

    for word in create_words:
        w_l = word.lower()
        if no_space:
            if lowered.startswith(w_l):
                rest = stripped[len(word) :].lstrip(" 、。,.：:;-")
                for carrier in carriers:
                    if rest.lower().startswith(carrier.lower()):
                        rest = rest[len(carrier) :].lstrip(" 、。,.：:;-")
                        break
                return rest
        else:
            if lowered == w_l:
                return ""
            if lowered.startswith(w_l + " "):
                rest = stripped[len(word) :].strip()
                rest_l = rest.lower()
                for carrier in carriers:
                    if rest_l.startswith(carrier.lower() + " "):
                        rest = rest[len(carrier) :].strip()
                        break
                return rest
    return None


def parse_create_command(raw_text: str, locale_data: dict[str, Any]) -> tuple[str, str]:
    """Extract (project_name, task_text) from a create utterance."""
    text = " ".join(raw_text.strip().split())
    if not text:
        return "", ""
    punct_match = re.match(r"^(?P<project>[^,.:;、。：\-]+?)\s*[,.:;、。：\-]\s*(?P<task>.+)$", text)
    if punct_match:
        return punct_match.group("project").strip(), punct_match.group("task").strip()
    parts = text.split(" ", 1)
    if len(parts) == 2:
        return parts[0].strip(), parts[1].strip()
    return text.strip(), ""


def parse_command(
    raw_text: str,
    known_aliases: list[str],
    locale_data: dict[str, Any],
    default_project: str = "",
    explicit_project: str = "",
) -> tuple[str, str]:
    """Extract (project_name, task_text) across space-delimited and CJK/Japanese utterances."""
    text = " ".join(raw_text.strip().split())
    if explicit_project.strip():
        return explicit_project.strip(), text

    candidate = strip_carrier_prefix(text, locale_data)
    no_space = is_no_space_locale(locale_data)
    norm_candidate = normalize_key(candidate)
    sorted_aliases = sorted(known_aliases, key=len, reverse=True)

    # Exact prefix match (handles both space-separated and Japanese/no-space scripts).
    for alias in sorted_aliases:
        if not alias:
            continue
        if norm_candidate == alias:
            return alias, ""
        if no_space and candidate.lower().startswith(alias.lower()):
            rest = candidate[len(alias) :].lstrip(" 、。,.：:;-はをにで")
            if rest:
                return alias, rest
        if not no_space and norm_candidate.startswith(alias + " "):
            alias_words = len(alias.split())
            tokens = re.split(r"[\s,.:;\-]+", candidate.strip())
            rest = " ".join(tokens[alias_words:]).strip()
            if rest:
                return alias, rest

    # Fuzzy prefix fallback for minor voice-transcription slips (space-separated languages).
    if not no_space:
        cand_words = norm_candidate.split()
        best_score = 0.0
        best_alias = ""
        best_rest = ""
        for alias in sorted_aliases:
            a_words = alias.split()
            if len(cand_words) > len(a_words):
                prefix = " ".join(cand_words[: len(a_words)])
                score = difflib.SequenceMatcher(None, prefix, alias).ratio()
                if score >= 0.86 and score > best_score:
                    tokens = re.split(r"[\s,.:;\-]+", candidate.strip())
                    rest = " ".join(tokens[len(a_words) :]).strip()
                    if rest:
                        best_score = score
                        best_alias = alias
                        best_rest = rest
        if best_alias:
            return best_alias, best_rest

    # Punctuation split fallback (e.g., "Sites, check deploy").
    punct_match = re.match(r"^(?P<project>[^,.:;、。：\-]+?)\s*[,.:;、。：\-]\s*(?P<task>.+)$", candidate)
    if punct_match:
        return punct_match.group("project").strip(), punct_match.group("task").strip()

    # If the user explicitly used a carrier prefix ("project Foo check status"), split first token.
    if candidate != text:
        parts = candidate.split(" ", 1)
        if len(parts) == 2 and parts[0].strip() and parts[1].strip():
            return parts[0].strip(), parts[1].strip()
        if parts and parts[0].strip():
            return parts[0].strip(), ""

    return default_project, text
