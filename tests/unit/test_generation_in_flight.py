"""One opportunity, one generation at a time (FR-321, NFR-104, NFR-502).

The package row is created before its documents are written, so for a minute or
two it exists with nothing in it.  These tests hold a generation open half way
and look at what the rest of the application sees.
"""

from __future__ import annotations

import threading
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from typing import Any

import pytest

from tests.unit.test_apply_packages import isolated_db, seed  # noqa: F401 - fixture


@contextmanager
def _held_generation(
    monkeypatch: pytest.MonkeyPatch, ids: dict[str, str]
) -> Iterator[dict[str, Any]]:
    """Run ``generate_package`` in a thread, stopped inside the first briefing."""
    from dreamjob.documents import briefing
    from dreamjob.pipeline import apply_packages

    original = briefing.generate_briefing
    reached, release = threading.Event(), threading.Event()
    seen: dict[str, Any] = {"briefings": 0}

    def held(*args: Any, **kwargs: Any) -> Any:
        seen["briefings"] += 1
        if seen["briefings"] == 1:
            reached.set()
            assert release.wait(30)
        return original(*args, **kwargs)

    monkeypatch.setattr(briefing, "generate_briefing", held)
    with ThreadPoolExecutor(1) as pool:
        seen["first"] = pool.submit(
            apply_packages.generate_package, ids["seeker"], ids["opportunity"]
        )
        assert reached.wait(30)
        try:
            yield seen
        finally:
            release.set()


def _row(ids: dict[str, str]) -> dict[str, Any]:
    from dreamjob.api.routers import apply as router
    from dreamjob.db.repositories import apply as apply_repo

    row = apply_repo.job(ids["seeker"], ids["opportunity"])
    return {**row, "state": router._state(row, {})}


def test_a_package_being_written_is_not_a_draft(monkeypatch: pytest.MonkeyPatch) -> None:
    ids = seed()
    with _held_generation(monkeypatch, ids) as run:
        assert _row(ids)["package_id"]
        assert _row(ids)["state"] == "generating"
    assert run["first"].result().ready
    assert _row(ids)["state"] == "draft"


def test_a_second_batch_does_not_write_the_same_package_twice(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from dreamjob.db.repositories import apply as apply_repo
    from dreamjob.pipeline import apply_packages

    ids = seed()
    apply_repo.select_opportunity(ids["seeker"], ids["opportunity"])
    with _held_generation(monkeypatch, ids) as run:
        second = apply_packages._generate_one(
            ids["seeker"], ids["opportunity"], False, apply_packages.Options(), None
        )
        # Not a failure: the first run is still doing the work.
        assert second["status"] == "in_progress"
        assert second["error"] is None
        assert _row(ids)["selection_status"] == "generating"
    assert run["first"].result().ready
    assert run["briefings"] == 1


def test_a_direct_regeneration_is_refused_meanwhile(monkeypatch: pytest.MonkeyPatch) -> None:
    from dreamjob.documents import package as package_module

    ids = seed()
    with _held_generation(monkeypatch, ids) as run:
        with pytest.raises(package_module.GenerationError, match="already being"):
            package_module.generate(ids["seeker"], ids["opportunity"])
    assert run["first"].result().ready


def test_nothing_else_changes_a_package_being_written() -> None:
    """The run ends by writing over the row, so a change made meanwhile is lost."""
    from dreamjob.db.repositories import applications as repo
    from dreamjob.documents import package as package_module
    from dreamjob.mail.dispatcher import SendRefused, send_package
    from dreamjob.pipeline import apply_packages

    ids = seed()
    seeker = ids["seeker"]
    package_id = apply_packages.generate_package(seeker, ids["opportunity"]).package_id
    busy = pytest.raises(package_module.GenerationInProgress)
    with package_module.generating(ids["opportunity"]):
        with busy:
            package_module.edit(seeker, package_id, {"email_body": "x"})
        with busy:
            package_module.discard(seeker, package_id, actor="a")
        with busy:
            package_module.regenerate_cv_only(seeker, package_id, template="modern")
        assert package_module.approve(seeker, [package_id], actor="a")["refused"]
        repo.approve_packages(seeker, [package_id], "a")
        with pytest.raises(SendRefused, match="being written"):
            send_package(package_id, seeker, approved_by=seeker, ignore_window=True)
    assert repo.get_package(package_id, seeker)["status"] == "approved"


def test_a_failed_first_generation_leaves_no_empty_draft(monkeypatch: pytest.MonkeyPatch) -> None:
    from dreamjob.config import get_settings
    from dreamjob.documents import briefing
    from dreamjob.pipeline import apply_packages

    ids = seed()
    original = briefing.generate_briefing

    def broken(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("no font")

    monkeypatch.setattr(briefing, "generate_briefing", broken)
    failed = apply_packages._generate_one(
        ids["seeker"], ids["opportunity"], False, apply_packages.Options(), None
    )
    assert failed["status"] == "failed"
    assert _row(ids)["state"] == "not_generated"
    # The CV was already on disk; nothing would ever delete it without a row.
    assert not list(get_settings().generated_dir.rglob("*.pdf"))

    # The failure released the opportunity, so trying again works.
    monkeypatch.setattr(briefing, "generate_briefing", original)
    assert apply_packages.generate_package(ids["seeker"], ids["opportunity"]).ready


def test_a_failed_regeneration_keeps_the_package(monkeypatch: pytest.MonkeyPatch) -> None:
    from dreamjob.documents import briefing
    from dreamjob.pipeline import apply_packages

    ids = seed()
    first = apply_packages.generate_package(ids["seeker"], ids["opportunity"])

    def broken(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("no font")

    monkeypatch.setattr(briefing, "generate_briefing", broken)
    with pytest.raises(RuntimeError):
        apply_packages.generate_package(ids["seeker"], ids["opportunity"], regenerate=True)
    row = _row(ids)
    assert (row["package_id"], row["state"]) == (first.package_id, "draft")
