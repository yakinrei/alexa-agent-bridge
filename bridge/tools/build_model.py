#!/usr/bin/env python3
"""Generate official Alexa interaction models for all 13 supported locales.

Usage:
  python tools/build_model.py                 # generate all 13 models (no personal data)
  python tools/build_model.py --locale pt-BR  # generate a single locale
  python tools/build_model.py --discover      # populate PROJECT_NAME from local backend/config
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

BRIDGE_DIR = Path(__file__).resolve().parent.parent
if str(BRIDGE_DIR) not in sys.path:
    sys.path.insert(0, str(BRIDGE_DIR))

from i18n import SUPPORTED_ALEXA_LOCALES, get_agent_aliases, is_no_space_locale, load_locale

MODELS_DIR = BRIDGE_DIR / "models"


def _unique(items: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        clean = " ".join(item.strip().split())
        if clean and clean.lower() not in seen:
            seen.add(clean.lower())
            out.append(clean)
    return out


def _build_project_values(projects: list[str]) -> list[dict[str, Any]]:
    names = _unique(projects) or ["website", "app", "docs"]
    return [{"name": {"value": name}} for name in names]


def _build_agent_values(locale_data: dict[str, Any]) -> list[dict[str, Any]]:
    alias_map = get_agent_aliases(locale_data)
    values: list[dict[str, Any]] = []
    for backend_id, aliases in alias_map.items():
        uniq = _unique(aliases)
        if not uniq:
            continue
        primary = uniq[0]
        entry: dict[str, Any] = {"name": {"value": primary}}
        if len(uniq) > 1:
            entry["name"]["synonyms"] = uniq[1:]
        values.append(entry)
    return values


def build_interaction_model(locale_code: str, projects: list[str] | None = None) -> dict[str, Any]:
    _, loc = load_locale(locale_code)
    invocation = str(loc["invocation"]).strip()
    carriers = [str(x).strip() for x in loc.get("carriers", []) if x.strip()]
    preps = [str(x).strip() for x in loc.get("prepositions", []) if x.strip()]
    create_words = [str(x).strip() for x in loc.get("create_words", []) if x.strip()]
    select_verbs = [str(x).strip() for x in loc.get("select_verbs", []) if x.strip()]
    task_verbs = [str(x).strip() for x in loc.get("task_verbs", []) if x.strip()]
    no_space = is_no_space_locale(loc)
    sep = "" if no_space else " "

    select_samples = [
        "{project}",
        f"{{agent}}{sep}{{project}}",
        f"{{project}}{sep}{{agent}}",
    ]
    for c in carriers:
        select_samples.append(f"{c}{sep}{{project}}")
        select_samples.append(f"{c}{sep}{{agent}}{sep}{{project}}")
        select_samples.append(f"{c}{sep}{{project}}{sep}{{agent}}")
    for v in select_verbs:
        select_samples.append(f"{v}{sep}{{project}}")
        select_samples.append(f"{v}{sep}{{agent}}{sep}{{project}}")
        select_samples.append(f"{v}{sep}{{project}}{sep}{{agent}}")
        if carriers:
            select_samples.append(f"{v}{sep}{carriers[0]}{sep}{{project}}")
    for p in preps[:1]:
        select_samples.append(f"{p}{sep}{{project}}")
        select_samples.append(f"{{project}}{sep}{p}{sep}{{agent}}")

    create_samples: list[str] = []
    for w in create_words:
        create_samples.append(f"{w}{sep}{{command}}")
        for c in carriers[:2]:
            create_samples.append(f"{w}{sep}{c}{sep}{{command}}")

    # Every AMAZON.SearchQuery sample MUST include a carrier phrase.
    run_samples: list[str] = []
    for c in carriers:
        run_samples.append(f"{c}{sep}{{command}}")
        for p in preps[:1]:
            run_samples.append(f"{p}{sep}{c}{sep}{{command}}")
    for v in task_verbs:
        run_samples.append(f"{v}{sep}{{command}}")

    status_samples = [str(x).strip() for x in loc.get("status_samples", []) if x.strip()]
    cancel_samples = [str(x).strip() for x in loc.get("cancel_samples", []) if x.strip()]

    return {
        "interactionModel": {
            "languageModel": {
                "invocationName": invocation,
                "intents": [
                    {"name": "AMAZON.CancelIntent", "samples": []},
                    {"name": "AMAZON.HelpIntent", "samples": []},
                    {"name": "AMAZON.StopIntent", "samples": []},
                    {"name": "AMAZON.NavigateHomeIntent", "samples": []},
                    {"name": "AMAZON.YesIntent", "samples": []},
                    {"name": "AMAZON.NoIntent", "samples": []},
                    {
                        "name": "StatusIntent",
                        "slots": [
                            {"name": "task_id", "type": "AMAZON.NUMBER"},
                            {"name": "project", "type": "PROJECT_NAME"},
                            {"name": "agent", "type": "AGENT_NAME"},
                        ],
                        "samples": _unique(status_samples),
                    },
                    {
                        "name": "CancelTaskIntent",
                        "slots": [
                            {"name": "task_id", "type": "AMAZON.NUMBER"},
                            {"name": "project", "type": "PROJECT_NAME"},
                            {"name": "agent", "type": "AGENT_NAME"},
                        ],
                        "samples": _unique(cancel_samples),
                    },
                    {
                        "name": "SelectProtocolIntent",
                        "slots": [
                            {"name": "agent", "type": "AGENT_NAME"},
                            {"name": "project", "type": "PROJECT_NAME"},
                        ],
                        "samples": _unique(select_samples),
                    },
                    {
                        "name": "CreateProjectIntent",
                        "slots": [{"name": "command", "type": "AMAZON.SearchQuery"}],
                        "samples": _unique(create_samples),
                    },
                    {
                        "name": "RunTaskIntent",
                        "slots": [{"name": "command", "type": "AMAZON.SearchQuery"}],
                        "samples": _unique(run_samples),
                    },
                ],
                "types": [
                    {
                        "name": "AGENT_NAME",
                        "values": _build_agent_values(loc),
                    },
                    {
                        "name": "PROJECT_NAME",
                        "values": _build_project_values(projects or []),
                    },
                ],
            }
        }
    }


def _discover_local_projects() -> list[str]:
    from backends import get_backend
    from server import load_bridge_projects, load_dotenv

    load_dotenv(BRIDGE_DIR / ".env")
    backend = get_backend()
    mapping = backend.list_projects(load_bridge_projects())
    return sorted(mapping.keys())


def main() -> None:
    parser = argparse.ArgumentParser(description="Build Alexa interaction models for all supported locales.")
    parser.add_argument("--locale", help="Build only a single locale (e.g. pt-BR, en-US, ja-JP).")
    parser.add_argument("--discover", action="store_true", help="Populate PROJECT_NAME from local backend discovery.")
    parser.add_argument("--out-dir", type=Path, default=MODELS_DIR, help="Output directory for generated models.")
    args = parser.parse_args()

    locales = [args.locale] if args.locale else list(SUPPORTED_ALEXA_LOCALES.keys())
    projects = _discover_local_projects() if args.discover else []
    args.out_dir.mkdir(parents=True, exist_ok=True)

    for code in locales:
        if code not in SUPPORTED_ALEXA_LOCALES:
            raise SystemExit(f"Unsupported locale '{code}'. Supported: {', '.join(SUPPORTED_ALEXA_LOCALES.keys())}")
        model = build_interaction_model(code, projects=projects)
        out_path = args.out_dir / f"{code}.json"
        out_path.write_text(json.dumps(model, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(f"Generated {out_path.name} (invocation='{model['interactionModel']['languageModel']['invocationName']}')")


if __name__ == "__main__":
    main()
