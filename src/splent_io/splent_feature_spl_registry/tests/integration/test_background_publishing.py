"""Publishing in the background, and finding what never reported back.

Against the real database, with UVLHub replaced. Two things are proved here
that a mock cannot show: that the reservation is answered before UVLHub is
called, and that a settlement written second never erases what the first one
learned, which only a real conditional UPDATE can be held to.
"""

import hashlib
import io
from datetime import timedelta

import pytest
from werkzeug.datastructures import FileStorage, MultiDict

from splent_io.splent_feature_spl_registry import uvlhub

# Bound at import, before the suite swaps jobs.start for a recorder, so one
# test can still run a publication in a real thread.
from splent_io.splent_feature_spl_registry.jobs import start as start_in_a_thread
from splent_io.splent_feature_spl_registry.models import (
    RELEASE_FAILED,
    RELEASE_PUBLISHED,
    RELEASE_RESERVED,
    RELEASE_UNKNOWN,
    VERIFICATION_MATCH,
    SplRelease,
    utcnow,
)
from splent_io.splent_feature_spl_registry.services import (
    RegistryError,
    SplRegistryService,
)
from splent_framework.db import db

FIRST_DOI = "10.5072/zenodo.1"
FOUND_DOI = "10.5072/zenodo.9"

SECOND_UVL = (
    "features\n"
    "\tdemo_spl\n"
    "\t\tmandatory\n"
    "\t\t\tauth {org 'splent-io', package 'splent_feature_auth'}\n"
)


def upload(content, filename="demo_spl.uvl"):
    data = MultiDict()
    if isinstance(content, str):
        content = content.encode("utf-8")
    data.add("file", FileStorage(stream=io.BytesIO(content), filename=filename))
    return data


def sha(content: str) -> str:
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


@pytest.fixture
def registry(test_client):
    with test_client.application.app_context():
        yield SplRegistryService()


@pytest.fixture
def developer(registry, owner):
    from splent_io.splent_feature_auth.models import User

    return db.session.get(User, owner.id)


@pytest.fixture
def lost_second_version(registry, developer, valid_uvl, uvlhub_accepts):
    """Version 1 published, version 2 sent and never heard back from."""
    registry.publish_release("demo_spl", upload(valid_uvl), developer)
    uvlhub_accepts["fail"] = uvlhub.UvlhubUnavailable("read timed out")
    with pytest.raises(RegistryError):
        registry.publish_release("demo_spl", upload(SECOND_UVL), developer)
    uvlhub_accepts["fail"] = None
    spl = registry.get_by_name("demo_spl")
    release = registry.releases.get_by_version(spl.id, 2)
    assert release.state == RELEASE_UNKNOWN
    return release


def asked_twice(registry, developer, background_jobs, version=2):
    """Ask about a release, let the look it started run, and ask again."""
    registry.release_status("demo_spl", version, developer)
    background_jobs.run_all()
    return registry.release_status("demo_spl", version, developer)


def reserved_row(registry, spl, version, content, age=timedelta(0), **fields):
    release = SplRelease(
        spl_id=spl.id,
        version=version,
        content_sha256=sha(content),
        filename="demo_spl.uvl",
        state=RELEASE_RESERVED,
        created_at=(utcnow() - age).replace(tzinfo=None),
        **fields,
    )
    db.session.add(release)
    db.session.commit()
    return release


# ── Answered before UVLHub is called ─────────────────────────────────


def test_a_background_publication_answers_before_uvlhub_is_called(
    registry, developer, valid_uvl, uvlhub_accepts, background_jobs
):
    result = registry.publish_release(
        "demo_spl", upload(valid_uvl), developer, background=True
    )

    assert result["accepted"] is True
    assert result["state"] == RELEASE_RESERVED
    assert result["version"] == 1
    assert result["doi"] == ""
    assert uvlhub_accepts["uploads"] == []
    assert len(background_jobs.pending) == 1


def test_the_job_settles_the_release_and_moves_the_pointer(
    registry, developer, valid_uvl, uvlhub_accepts, background_jobs
):
    registry.publish_release("demo_spl", upload(valid_uvl), developer, background=True)

    background_jobs.run_all()

    spl = registry.get_by_name("demo_spl")
    release = registry.releases.get_by_version(spl.id, 1)
    assert release.state == RELEASE_PUBLISHED
    assert release.doi == FIRST_DOI
    assert release.verification == VERIFICATION_MATCH
    assert spl.latest_doi == FIRST_DOI


def test_a_real_thread_settles_the_release_through_a_session_of_its_own(
    registry, developer, valid_uvl, uvlhub_accepts, background_jobs
):
    registry.publish_release("demo_spl", upload(valid_uvl), developer, background=True)
    target, args = background_jobs.pending.pop()

    start_in_a_thread(target, *args).join(timeout=60)

    # End this session's snapshot, so the thread's commit is visible here.
    db.session.rollback()
    spl = registry.get_by_name("demo_spl")
    release = registry.releases.get_by_version(spl.id, 1)
    assert release.state == RELEASE_PUBLISHED
    assert release.doi == FIRST_DOI


def test_a_job_that_never_hears_back_leaves_the_release_unknown(
    registry, developer, valid_uvl, uvlhub_accepts, background_jobs
):
    registry.publish_release("demo_spl", upload(valid_uvl), developer, background=True)
    uvlhub_accepts["fail"] = uvlhub.UvlhubUnavailable("read timed out")

    background_jobs.run_all()

    spl = registry.get_by_name("demo_spl")
    assert registry.releases.get_by_version(spl.id, 1).state == RELEASE_UNKNOWN


def test_a_job_that_breaks_leaves_the_release_unknown_rather_than_reserved(
    registry, developer, valid_uvl, uvlhub_accepts, background_jobs
):
    registry.publish_release("demo_spl", upload(valid_uvl), developer, background=True)
    uvlhub_accepts["fail"] = RuntimeError("a bug, not an answer")

    background_jobs.run_all()

    spl = registry.get_by_name("demo_spl")
    release = registry.releases.get_by_version(spl.id, 1)
    assert release.state == RELEASE_UNKNOWN
    assert "a bug, not an answer" in release.detail


def test_a_second_model_waits_for_the_first_to_finish(
    registry, developer, valid_uvl, uvlhub_accepts, background_jobs
):
    registry.publish_release("demo_spl", upload(valid_uvl), developer, background=True)

    with pytest.raises(RegistryError) as caught:
        registry.publish_release("demo_spl", upload(SECOND_UVL), developer)

    assert caught.value.code == "release_in_flight"
    assert caught.value.status == 409


# ── Finding a release by its bytes ───────────────────────────────────


def test_an_unknown_release_is_found_by_its_bytes(
    registry, developer, lost_second_version, uvlhub_lineage, background_jobs
):
    uvlhub_lineage["mint"](FIRST_DOI, 42, "anything")
    uvlhub_lineage["mint"](FOUND_DOI, 43, SECOND_UVL)

    status = asked_twice(registry, developer, background_jobs)

    spl = registry.get_by_name("demo_spl")
    assert status["state"] == RELEASE_PUBLISHED
    assert status["doi"] == FOUND_DOI
    assert status["verification"] == VERIFICATION_MATCH
    assert spl.latest_doi == FOUND_DOI
    assert spl.latest_version == 2
    assert spl.uvlhub_dataset_id == 43


def test_different_bytes_under_a_new_doi_settle_nothing(
    registry, developer, lost_second_version, uvlhub_lineage, background_jobs
):
    uvlhub_lineage["mint"](FOUND_DOI, 43, "somebody else's model")

    status = asked_twice(registry, developer, background_jobs)

    assert status["state"] == RELEASE_UNKNOWN
    assert registry.get_by_name("demo_spl").latest_doi == FIRST_DOI


def test_a_doi_the_line_already_holds_is_never_downloaded(
    registry, developer, lost_second_version, uvlhub_lineage, background_jobs
):
    uvlhub_lineage["mint"](FIRST_DOI, 42, SECOND_UVL)

    status = asked_twice(registry, developer, background_jobs)

    assert status["state"] == RELEASE_UNKNOWN
    assert uvlhub_lineage["read"] == []


def test_uvlhub_is_asked_at_most_once_a_minute(
    registry, developer, lost_second_version, uvlhub_lineage, background_jobs
):
    registry.release_status("demo_spl", 2, developer)
    registry.release_status("demo_spl", 2, developer)
    background_jobs.run_all()
    registry.release_status("demo_spl", 2, developer)
    background_jobs.run_all()

    assert len(uvlhub_lineage["asked"]) == 1

    registry.reconcile(lost_second_version, force=True)

    assert len(uvlhub_lineage["asked"]) == 2


def test_asking_answers_at_once_and_leaves_the_look_to_the_background(
    registry, developer, lost_second_version, uvlhub_lineage, background_jobs
):
    uvlhub_lineage["mint"](FOUND_DOI, 43, SECOND_UVL)

    status = registry.release_status("demo_spl", 2, developer)

    assert status["state"] == RELEASE_UNKNOWN
    assert uvlhub_lineage["asked"] == []
    assert len(background_jobs.pending) == 1


def test_a_reservation_still_in_its_time_is_not_looked_for(
    registry, developer, make_spl, uvlhub_lineage, background_jobs
):
    spl = make_spl(owner_id=developer.id, uvlhub_dataset_id=42)
    reserved_row(registry, spl, 1, SECOND_UVL)

    status = asked_twice(registry, developer, background_jobs, version=1)

    assert status["state"] == RELEASE_RESERVED
    assert uvlhub_lineage["asked"] == []


def test_an_abandoned_reservation_that_is_not_found_becomes_unknown(
    registry, developer, make_spl, uvlhub_lineage, background_jobs
):
    spl = make_spl(owner_id=developer.id, uvlhub_dataset_id=42)
    reserved_row(registry, spl, 1, SECOND_UVL, age=timedelta(days=1))

    status = asked_twice(registry, developer, background_jobs, version=1)

    assert status["state"] == RELEASE_UNKNOWN


def test_an_abandoned_reservation_is_found_by_its_bytes(
    registry, developer, make_spl, uvlhub_lineage, background_jobs
):
    spl = make_spl(owner_id=developer.id, uvlhub_dataset_id=42)
    reserved_row(registry, spl, 1, SECOND_UVL, age=timedelta(days=1))
    uvlhub_lineage["mint"](FOUND_DOI, 42, SECOND_UVL)

    status = asked_twice(registry, developer, background_jobs, version=1)

    assert status["state"] == RELEASE_PUBLISHED
    assert status["doi"] == FOUND_DOI


def test_with_no_dataset_to_look_in_nothing_is_asked(
    registry, developer, make_spl, uvlhub_lineage, background_jobs
):
    """An upload that never reported back left no dataset id behind."""
    spl = make_spl(owner_id=developer.id)
    reserved_row(registry, spl, 1, SECOND_UVL, age=timedelta(days=1))

    status = asked_twice(registry, developer, background_jobs, version=1)

    assert status["state"] == RELEASE_UNKNOWN
    assert uvlhub_lineage["asked"] == []


def test_sending_the_same_model_again_picks_up_the_doi_that_was_found(
    registry, developer, lost_second_version, uvlhub_lineage, uvlhub_accepts
):
    uvlhub_lineage["mint"](FOUND_DOI, 43, SECOND_UVL)
    sent_before = len(uvlhub_accepts["new_versions"])

    result = registry.publish_release("demo_spl", upload(SECOND_UVL), developer)

    assert result["idempotent"] is True
    assert result["doi"] == FOUND_DOI
    assert len(uvlhub_accepts["new_versions"]) == sent_before


def test_a_found_release_older_than_the_latest_leaves_the_pointer_alone(
    registry, developer, make_spl, uvlhub_lineage
):
    spl = make_spl(
        owner_id=developer.id,
        uvlhub_dataset_id=44,
        latest_doi="10.5072/zenodo.3",
        latest_version=3,
    )
    lost = reserved_row(registry, spl, 2, SECOND_UVL, uvlhub_dataset_id=43)
    lost.state = RELEASE_UNKNOWN
    db.session.commit()
    uvlhub_lineage["mint"](FOUND_DOI, 43, SECOND_UVL)

    assert registry.reconcile(lost, force=True) is True

    spl = registry.get_by_name("demo_spl")
    assert spl.latest_version == 3
    assert spl.latest_doi == "10.5072/zenodo.3"


def test_reconcile_all_settles_what_it_finds_and_reports_the_rest(
    registry, developer, lost_second_version, uvlhub_lineage
):
    uvlhub_lineage["mint"](FOUND_DOI, 43, SECOND_UVL)

    outcomes = registry.reconcile_all()

    assert [(row.version, settled) for row, settled in outcomes] == [(2, True)]


# ── Who may ask ──────────────────────────────────────────────────────


def test_only_the_owner_follows_a_release(
    registry, lost_second_version, stranger, uvlhub_lineage, background_jobs
):
    from splent_io.splent_feature_auth.models import User

    other = db.session.get(User, stranger.id)
    with pytest.raises(RegistryError) as caught:
        registry.release_status("demo_spl", 2, other)

    assert caught.value.status == 403
    assert uvlhub_lineage["asked"] == []
    assert background_jobs.pending == []


def test_a_release_that_does_not_exist_is_a_404(registry, developer, make_spl):
    make_spl(owner_id=developer.id)

    with pytest.raises(RegistryError) as caught:
        registry.release_status("demo_spl", 7, developer)

    assert caught.value.code == "unknown_release"
    assert caught.value.status == 404


# ── A settlement written second never erases the first ───────────────


def test_a_late_unknown_never_overwrites_a_doi(
    registry, developer, valid_uvl, uvlhub_accepts
):
    registry.publish_release("demo_spl", upload(valid_uvl), developer)
    spl = registry.get_by_name("demo_spl")
    release = registry.releases.get_by_version(spl.id, 1)

    registry._settle(release, RELEASE_UNKNOWN, detail="timed out")

    release = registry.releases.get_by_version(spl.id, 1)
    assert release.state == RELEASE_PUBLISHED
    assert release.doi == FIRST_DOI


def test_a_late_refusal_never_overwrites_a_doi(
    registry, developer, valid_uvl, uvlhub_accepts
):
    registry.publish_release("demo_spl", upload(valid_uvl), developer)
    spl = registry.get_by_name("demo_spl")
    release = registry.releases.get_by_version(spl.id, 1)

    registry._settle(release, RELEASE_FAILED, detail="refused")

    assert registry.releases.get_by_version(spl.id, 1).state == RELEASE_PUBLISHED


def test_a_doi_from_uvlhub_lands_over_a_guess(registry, lost_second_version):
    registry._settle(lost_second_version, RELEASE_PUBLISHED, doi=FOUND_DOI)

    release = db.session.get(SplRelease, lost_second_version.id)
    assert release.state == RELEASE_PUBLISHED
    assert release.doi == FOUND_DOI


# ── The administrator's command ──────────────────────────────────────


def test_the_reconcile_command_reports_what_it_found(
    registry, lost_second_version, uvlhub_lineage
):
    from click.testing import CliRunner

    from splent_io.splent_feature_spl_registry.commands import reconcile

    uvlhub_lineage["mint"](FOUND_DOI, 43, SECOND_UVL)

    output = CliRunner().invoke(reconcile, ["demo_spl"]).output

    assert f"demo_spl v2 found on UVLHub as {FOUND_DOI}." in output


def test_the_reconcile_command_with_nothing_to_find(registry, make_spl, developer):
    from click.testing import CliRunner

    from splent_io.splent_feature_spl_registry.commands import reconcile

    make_spl(owner_id=developer.id)

    output = CliRunner().invoke(reconcile, []).output

    assert "Nothing is undetermined." in output
