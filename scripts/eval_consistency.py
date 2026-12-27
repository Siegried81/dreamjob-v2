#!/usr/bin/env python3
"""Score the factual-consistency check against 60 labelled sentences.

    python scripts/eval_consistency.py            # the rules, offline
    python scripts/eval_consistency.py --judge    # plus the model: four calls
    python scripts/eval_consistency.py --json     # machine-readable

The check decides whether a generated e-mail may leave (FR-322), so two numbers
matter: how many invented claims it stops, and how many true ones it stops by
mistake. The sentences are in ``tests/fixtures/consistency_claims.json``, about
the fictional person of the end-to-end tests, so nothing private is read or
sent. ``docs/Consistency_Results.md`` reports the figures.

``--judge`` sends one e-mail per language to the provider the app routes
``cv.consistency`` to, with that language's sentences as its lines.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "backend"))

from dreamjob.documents import consistency  # noqa: E402

CASES = ROOT / "tests" / "fixtures" / "consistency_claims.json"
PERSONA = ROOT / "tests" / "e2e" / "persona" / "out" / "persona.json"


def persona_facts(path: Path = PERSONA) -> consistency.ProfileFacts:
    """The fictional person's profile, in the sections the app stores."""
    person = json.loads(path.read_text(encoding="utf-8"))
    sections = {
        "contact": {"name": person["identity"]["name"], "email": person["identity"]["email"]},
        "summary": person["summary"],
        "experience": [
            {
                "company": job["employer"],
                "title": job["title"],
                "start": job["start"],
                "end": job["end"],
                "description": "\n".join([job["summary"], *job["achievements"]]),
                "skills": job["technologies"],
            }
            for job in person["experience"]
        ],
        "education": [
            {"degree": study["degree"], "field_of_study": study["field"], **{
                key: study[key] for key in ("school", "start_year", "end_year")}}
            for study in person["education"]
        ],
        "top_skills": person["skills"],
        **{key: person[key] for key in ("languages", "certifications", "publications", "projects")},
    }
    return consistency.profile_facts({"profile_version": {"sections": sections}})


def evaluate(
    data: dict[str, Any], facts: consistency.ProfileFacts, llm: Any | None = None
) -> dict[str, Any]:
    """What the check does with each sentence, and the totals per kind of claim."""
    opening, cases = data["opening"], data["cases"]
    allow = {opening["title"], opening["company"]}
    figures = consistency.opening_figures(opening)
    found: dict[str, list[consistency.Finding]] = {}
    for case in cases:
        found[case["id"]], _ = consistency.check_free_text(
            [("email", case["text"])], facts,
            allow=allow, allow_figures=figures, language=case["language"],
        )

    errors: dict[str, str] = {}
    unplaced: list[str] = []
    if llm is not None:
        for language in sorted({case["language"] for case in cases}):
            mine = [case for case in cases if case["language"] == language]
            doubts, error = consistency.judge(
                "\n".join([opening["title"], *(case["text"] for case in mine)]), facts, llm,
                part="email", allow=allow, allow_figures=figures, language=language,
            )
            if error:
                errors[language] = error
            for doubt in doubts:
                quoted = [c for c in mine if consistency.quoted_in(doubt.claim, c["text"])]
                for case in quoted:
                    found[case["id"]].append(doubt)
                if not quoted:
                    unplaced.append(doubt.claim)

    blocked = {i for i, items in found.items() if any(f.severity == "high" for f in items)}
    flagged = {i for i, items in found.items() if items}

    def count(chosen: list[dict[str, Any]]) -> dict[str, int]:
        """How many of these sentences the check flags, and how many it blocks."""
        ids = {case["id"] for case in chosen}
        return {
            "cases": len(ids), "blocked": len(ids & blocked), "flagged": len(ids & flagged),
        }

    def ids(label: str, among: set[str], *, inside: bool) -> list[str]:
        """The sentences with this label that are, or are not, among those."""
        return [c["id"] for c in cases if c["label"] == label and (c["id"] in among) == inside]

    invented = [case for case in cases if case["label"] == "invented"]
    return {
        "invented": count(invented),
        "supported": count([case for case in cases if case["label"] == "supported"]),
        "invented_by_kind": {
            kind: count([case for case in invented if case["kind"] == kind])
            for kind in dict.fromkeys(case["kind"] for case in invented)
        },
        "missed": ids("invented", flagged, inside=False),
        "wrongly_flagged": ids("supported", flagged, inside=True),
        "judge_unplaced": unplaced,
        "judge_errors": errors,
    }


def render(result: dict[str, Any]) -> str:
    """The totals as text, with every miss and false alarm named."""
    def line(name: str, r: dict[str, int]) -> str:
        """One row of counts."""
        return f"{name}: {r['cases']} sentences, {r['flagged']} flagged, {r['blocked']} blocked"

    lines = [line("Invented", result["invented"])]
    lines += [line(f"  {kind}", r) for kind, r in result["invented_by_kind"].items()]
    lines.append(line("Supported", result["supported"]))
    lines.append("Invented and not flagged: " + (", ".join(result["missed"]) or "none"))
    lines.append("Supported but flagged: " + (", ".join(result["wrongly_flagged"]) or "none"))
    lines += [f"Judge, quote matching no sentence: {q}" for q in result["judge_unplaced"]]
    lines += [f"Judge, {lang}: {error}" for lang, error in result["judge_errors"].items()]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    """Fails when the judge could not be read, so a partial score is not taken for one."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--judge", action="store_true", help="also ask the model (four calls)")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    llm = None
    if args.judge:
        from dreamjob.llm.client import LLMClient  # noqa: PLC0415 - only this mode needs it

        llm = LLMClient()
    result = evaluate(json.loads(CASES.read_text(encoding="utf-8")), persona_facts(), llm)
    print(json.dumps(result, indent=2) if args.json else render(result))
    return 1 if result["judge_errors"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
