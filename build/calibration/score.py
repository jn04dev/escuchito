#!/usr/bin/env python3
"""Score the 90 second ES, EN, and code-switch calibration clip.

The tool accepts either one combined JSON document or separate reference and
hypothesis documents. Combined input uses this shape:

    {
      "sections": {
        "es": {"reference": "...", "hypothesis": "..."},
        "en": {"reference": "...", "hypothesis": "..."},
        "code_switch": {"reference": "...", "hypothesis": "..."}
      }
    }

For separate documents, each section value can be a string. Output is JSON with
per-section edit counts and WER. Quality limits are 8 percent for the target
tier and 15 percent for the floor tier. All three sections must pass their
limit. The model-selection floor is always the Spanish section.
"""
from __future__ import annotations

import argparse
import json
import sys
import unicodedata
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

SECTION_NAMES = ("es", "en", "code_switch")
SPANISH_FLOOR_SECTION = "es"
QUALITY_LIMITS = {"target": 0.08, "floor": 0.15}

_SECTION_ALIASES = {
    "es": "es",
    "spanish": "es",
    "en": "en",
    "english": "en",
    "code_switch": "code_switch",
    "code-switch": "code_switch",
    "codeswitch": "code_switch",
}


def normalize_words(text: str) -> list[str]:
    """Apply a small, language-neutral normalization for word scoring.

    Unicode letters and digits are retained, case is folded, and punctuation is
    treated as a token boundary. Accents remain significant, which is important
    for the Spanish section.
    """

    normalized = unicodedata.normalize("NFKC", text).casefold()
    return "".join(char if char.isalnum() else " " for char in normalized).split()


def edit_counts(
    reference_words: Sequence[str], hypothesis_words: Sequence[str]
) -> tuple[int, int, int]:
    """Return substitutions, deletions, and insertions for one alignment."""

    # Each cell holds (total errors, substitutions, deletions, insertions).
    previous = [(index, 0, 0, index) for index in range(len(hypothesis_words) + 1)]
    for ref_index, reference_word in enumerate(reference_words, start=1):
        current = [(ref_index, 0, ref_index, 0)]
        for hyp_index, hypothesis_word in enumerate(hypothesis_words, start=1):
            if reference_word == hypothesis_word:
                current.append(previous[hyp_index - 1])
                continue

            diagonal = previous[hyp_index - 1]
            substitution = (
                diagonal[0] + 1,
                diagonal[1] + 1,
                diagonal[2],
                diagonal[3],
            )
            above = previous[hyp_index]
            deletion = (above[0] + 1, above[1], above[2] + 1, above[3])
            left = current[hyp_index - 1]
            insertion = (left[0] + 1, left[1], left[2], left[3] + 1)
            # Tie order is deterministic and does not affect total WER.
            current.append(min(substitution, deletion, insertion))
        previous = current

    _, substitutions, deletions, insertions = previous[-1]
    return substitutions, deletions, insertions


def section_score(reference: str, hypothesis: str) -> dict[str, int | float]:
    reference_words = normalize_words(reference)
    hypothesis_words = normalize_words(hypothesis)
    if not reference_words:
        raise ValueError("calibration section reference must contain at least one word")
    substitutions, deletions, insertions = edit_counts(
        reference_words, hypothesis_words
    )
    errors = substitutions + deletions + insertions
    return {
        "reference_words": len(reference_words),
        "hypothesis_words": len(hypothesis_words),
        "substitutions": substitutions,
        "deletions": deletions,
        "insertions": insertions,
        "errors": errors,
        "wer": errors / len(reference_words),
    }


def word_error_rate(reference: str, hypothesis: str) -> float:
    """Return standard word error rate after ``normalize_words``."""

    return float(section_score(reference, hypothesis)["wer"])


def score_sections(
    references: Mapping[str, str], hypotheses: Mapping[str, str]
) -> dict[str, dict[str, int | float]]:
    """Compute WER independently for all required calibration sections."""

    canonical_references = _canonical_sections(references, "reference")
    canonical_hypotheses = _canonical_sections(hypotheses, "hypothesis")
    return {
        section: section_score(
            canonical_references[section], canonical_hypotheses[section]
        )
        for section in SECTION_NAMES
    }


def score_calibration(
    references: Mapping[str, str],
    hypotheses: Mapping[str, str],
    *,
    tier: str,
    platform_name: str | None = None,
    model: str | None = None,
) -> dict[str, Any]:
    """Score a target or floor artifact and apply its per-section quality bar."""

    if tier not in QUALITY_LIMITS:
        raise ValueError(f"unknown model tier: {tier!r}")
    limit = QUALITY_LIMITS[tier]
    sections = score_sections(references, hypotheses)
    for score in sections.values():
        score["limit"] = limit
        score["passes"] = score["wer"] <= limit

    result: dict[str, Any] = {
        "tier": tier,
        "limit": limit,
        "sections": sections,
        "passes": all(bool(score["passes"]) for score in sections.values()),
        "selection_floor": {
            "section": SPANISH_FLOOR_SECTION,
            "wer": sections[SPANISH_FLOOR_SECTION]["wer"],
            "passes": sections[SPANISH_FLOOR_SECTION]["passes"],
        },
    }
    if platform_name is not None:
        result["platform"] = platform_name
    if model is not None:
        result["model"] = model
    return result


def _canonical_sections(
    sections: Mapping[str, str], description: str
) -> dict[str, str]:
    canonical: dict[str, str] = {}
    for supplied_name, text in sections.items():
        key = _SECTION_ALIASES.get(str(supplied_name).casefold())
        if key is None:
            continue
        if key in canonical:
            raise ValueError(f"duplicate {description} section: {key}")
        if not isinstance(text, str):
            raise TypeError(f"{description} section {key!r} must be text")
        canonical[key] = text
    missing = [section for section in SECTION_NAMES if section not in canonical]
    if missing:
        raise ValueError(f"missing {description} section(s): {', '.join(missing)}")
    return canonical


def _load_json(path: str | Path) -> Mapping[str, Any]:
    with Path(path).open("r", encoding="utf-8") as input_file:
        document = json.load(input_file)
    if not isinstance(document, Mapping):
        raise TypeError(f"{path}: top-level JSON value must be an object")
    return document


def _section_object(document: Mapping[str, Any]) -> Mapping[str, Any]:
    sections = document.get("sections", document)
    if not isinstance(sections, Mapping):
        raise TypeError("sections must be a JSON object")
    return sections


def _combined_sections(
    document: Mapping[str, Any]
) -> tuple[dict[str, str], dict[str, str]]:
    references: dict[str, str] = {}
    hypotheses: dict[str, str] = {}
    for supplied_name, entry in _section_object(document).items():
        key = _SECTION_ALIASES.get(str(supplied_name).casefold())
        if key is None:
            continue
        if not isinstance(entry, Mapping):
            raise TypeError(f"combined section {key!r} must be an object")
        reference = entry.get("reference")
        hypothesis = entry.get("hypothesis")
        if not isinstance(reference, str) or not isinstance(hypothesis, str):
            raise TypeError(
                f"combined section {key!r} needs text reference and hypothesis"
            )
        references[key] = reference
        hypotheses[key] = hypothesis
    return references, hypotheses


def _text_sections(
    document: Mapping[str, Any], description: str
) -> dict[str, str]:
    sections: dict[str, str] = {}
    for supplied_name, entry in _section_object(document).items():
        key = _SECTION_ALIASES.get(str(supplied_name).casefold())
        if key is None:
            continue
        if isinstance(entry, str):
            sections[key] = entry
            continue
        if isinstance(entry, Mapping) and isinstance(entry.get(description), str):
            sections[key] = entry[description]
            continue
        raise TypeError(f"{description} section {key!r} must contain text")
    return sections


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "reference",
        help="combined score JSON, or reference JSON when hypothesis is supplied",
    )
    parser.add_argument(
        "hypothesis",
        nargs="?",
        help="optional separate hypothesis JSON",
    )
    parser.add_argument("--tier", choices=tuple(QUALITY_LIMITS), default="target")
    parser.add_argument("--platform", dest="platform_name")
    parser.add_argument("--model")
    parser.add_argument(
        "--allow-failure",
        action="store_true",
        help="return exit status 0 even when a section misses its quality bar",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        reference_document = _load_json(args.reference)
        if args.hypothesis:
            hypothesis_document = _load_json(args.hypothesis)
            references = _text_sections(reference_document, "reference")
            hypotheses = _text_sections(hypothesis_document, "hypothesis")
        else:
            references, hypotheses = _combined_sections(reference_document)
        result = score_calibration(
            references,
            hypotheses,
            tier=args.tier,
            platform_name=args.platform_name,
            model=args.model,
        )
    except (OSError, json.JSONDecodeError, TypeError, ValueError) as exc:
        print(f"score.py: {exc}", file=sys.stderr)
        return 2

    json.dump(result, sys.stdout, ensure_ascii=False, indent=2, sort_keys=True)
    sys.stdout.write("\n")
    return 0 if result["passes"] or args.allow_failure else 1


if __name__ == "__main__":
    raise SystemExit(main())
