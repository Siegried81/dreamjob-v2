"""An ATS board that says it is empty, and a Workday board of several pages.

The egress layer is a stub; nothing here touches the network.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

import pytest
from dreamjob.adapters.ats.lever import LeverAdapter
from dreamjob.adapters.ats.workable import WorkableAdapter
from dreamjob.adapters.ats.workday import WorkdayAdapter
from dreamjob.adapters.base import PlanItem

WORKDAY = "acme.wd3.myworkdayjobs.com/External"


@dataclass
class StubResponse:
    url: str
    text: str
    status_code: int = 200
    raw_document_id: str | None = "raw-1"
    ok: bool = True


class StubEgress:
    """Answers every request with ``reply(url, json body)``."""

    def __init__(self, reply: Any) -> None:
        self.reply = reply

    async def fetch(self, url: str, **kwargs: Any) -> StubResponse:
        return StubResponse(url=url, text=json.dumps(self.reply(url, kwargs.get("json") or {})))


BOARDS = [
    (LeverAdapter, "acme", [], {"error": "moved"}),
    (WorkdayAdapter, WORKDAY, {"total": 0, "jobPostings": []}, {"total": 0, "jobs": []}),
    (WorkdayAdapter, WORKDAY, {"total": 0, "jobPostings": []}, {"total": 3, "jobPostings": []}),
    (WorkableAdapter, "acme", {"total": 0, "results": []}, {"total": 3, "jobs": []}),
]


@pytest.mark.parametrize(("cls", "slug", "empty", "changed"), BOARDS)
async def test_a_board_that_says_it_is_empty_is_not_a_breakage(cls, slug, empty, changed):
    adapter = cls(StubEgress(lambda *_: empty))
    assert await adapter.run(PlanItem(cls.key, {"slug": slug, "page": 1})) == []
    assert adapter.stated_empty == 1
    assert adapter.extraction_rate is None

    # A reply whose layout changed must still be reported as one (NFR-403).
    adapter = cls(StubEgress(lambda *_: changed))
    assert await adapter.run(PlanItem(cls.key, {"slug": slug, "page": 1})) == []
    assert adapter.stated_empty == 0
    assert adapter.extraction_rate == 0


async def test_a_workday_board_is_read_past_its_second_page():
    """Workday gives the total on the first page only, then answers 0."""
    jobs = [{"title": f"Engineer {n}", "externalPath": f"/job/{n}"} for n in range(50)]

    def reply(url: str, body: dict) -> dict:
        if not body:
            return {"jobPostingInfo": {"title": "Engineer", "externalUrl": url}}
        start = body["offset"]
        return {"total": 0 if start else 50, "jobPostings": jobs[start:start + 20]}

    adapter = WorkdayAdapter(StubEgress(reply))
    records = await adapter.fetch(PlanItem("ats.workday", {"slug": WORKDAY, "max_records": 200}))
    assert len(records) == 50
