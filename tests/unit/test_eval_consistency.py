"""scripts/eval_consistency.py scores the factual-consistency check on labelled sentences."""

from __future__ import annotations

import importlib.util
import json
from collections import Counter
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "eval_consistency.py"
spec = importlib.util.spec_from_file_location("eval_consistency", SCRIPT)
ev = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ev)

DATA = json.loads(ev.CASES.read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def facts():
    return ev.persona_facts()


def test_every_language_has_the_same_mix() -> None:
    mixes = {
        language: Counter((c["label"], c["kind"]) for c in DATA["cases"] if c["language"] == language)
        for language in ("en", "nl", "fr", "de")
    }
    assert sum(mixes["en"].values()) * 4 == len(DATA["cases"])
    assert len({c["id"] for c in DATA["cases"]}) == len(DATA["cases"])
    assert all(mix == mixes["en"] for mix in mixes.values()), mixes


def test_the_rules_stop_every_invented_figure_and_no_true_sentence(facts) -> None:
    """The figures docs/Consistency_Results.md reports: a change here changes them."""
    result = ev.evaluate(DATA, facts)

    assert result["invented"] == {"cases": 36, "blocked": 8, "flagged": 20}
    assert result["supported"] == {"cases": 24, "blocked": 0, "flagged": 1}
    kinds = result["invented_by_kind"]
    assert kinds["figure"]["blocked"] == kinds["figure"]["cases"] == 4
    assert kinds["year"]["blocked"] == kinds["year"]["cases"] == 4
    assert result["wrongly_flagged"] == ["de-05"]


class _Judge:
    """Doubts one invented and one true sentence, in English only."""

    def __init__(self) -> None:
        self.parts: list[dict] = []

    def complete_json(self, task: str, system: str, user: str, **kwargs: object) -> object:
        email = dict(kwargs["untrusted"])["email"]
        self.parts.append(email)
        if "head of engineering" not in email:
            return {} if "Tidemark" in email and "Votre" in email else {"unsupported": []}
        return {"unsupported": [
            {"quote": "I am the head of engineering at Dovane", "severity": "high"},
            {"quote": "I mentored two engineers to senior positions."},
            {"quote": "since 2009. Before Dovane I spent a year"},
        ]}


def test_the_judge_is_scored_with_the_rules_and_its_failures_are_named(facts) -> None:
    rules, llm = ev.evaluate(DATA, facts), _Judge()
    both = ev.evaluate(DATA, facts, llm)

    assert len(llm.parts) == 4
    assert set(rules["missed"]) - set(both["missed"]) == {"en-15"}
    assert both["wrongly_flagged"] == ["en-04", "de-05"]
    assert both["judge_unplaced"] == ["since 2009. Before Dovane I spent a year"]
    assert list(both["judge_errors"]) == ["fr"]
    assert "Judge, fr:" in ev.render(both)
