"""Publishing against the real database, with only UVLHub replaced.

The unit level proves the service decides in the right order by watching mocks.
This level proves the rows that end up on disk afterwards are the right rows,
which is what an administrator answering "did this publish" actually reads.
"""

import hashlib
import io

import pytest
from werkzeug.datastructures import FileStorage, MultiDict

from splent_io.splent_feature_spl_registry import uvlhub
from splent_io.splent_feature_spl_registry.models import (
    RELEASE_FAILED,
    RELEASE_PUBLISHED,
    RELEASE_UNKNOWN,
    SPL_PUBLISHED,
    VERIFICATION_MATCH,
    VERIFICATION_MISMATCH,
    Spl,
    SplRelease,
)
from splent_io.splent_feature_spl_registry.services import (
    RegistryError,
    SplRegistryService,
)
from splent_framework.db import db

DOI = "10.5072/zenodo.1"
NEXT_DOI = "10.5072/zenodo.2"


def upload(content, filename="demo_spl.uvl"):
    data = MultiDict()
    if isinstance(content, str):
        content = content.encode("utf-8")
    data.add("file", FileStorage(stream=io.BytesIO(content), filename=filename))
    return data


@pytest.fixture
def registry(test_client):
    """The real service, on the real test database, inside an app context."""
    with test_client.application.app_context():
        yield SplRegistryService()


@pytest.fixture
def developer(registry, owner):
    """The owner, re-read inside this app context so it is attached."""
    from splent_io.splent_feature_auth.models import User

    return db.session.get(User, owner.id)


# ── A first publication ──────────────────────────────────────────────


def test_a_first_publication_registers_the_line_and_records_the_doi(
    registry, developer, valid_uvl, uvlhub_accepts
):
    result = registry.publish_release("demo_spl", upload(valid_uvl), developer)

    spl = registry.get_by_name("demo_spl")
    assert result["doi"] == DOI
    assert result["idempotent"] is False
    assert spl.owner_id == developer.id
    assert spl.state == SPL_PUBLISHED
    assert spl.latest_doi == DOI
    assert spl.latest_version == 1
    assert spl.uvlhub_dataset_id == 42


def test_the_release_row_records_the_bytes_that_were_sent(
    registry, developer, valid_uvl, uvlhub_accepts
):
    registry.publish_release("demo_spl", upload(valid_uvl), developer)

    spl = registry.get_by_name("demo_spl")
    release = registry.releases.get_by_version(spl.id, 1)
    assert release.content_sha256 == hashlib.sha256(valid_uvl.encode()).hexdigest()
    assert release.size_bytes == len(valid_uvl.encode())
    assert release.state == RELEASE_PUBLISHED
    assert release.verification == VERIFICATION_MATCH
    assert release.published_by_id == developer.id


def test_the_uvl_content_itself_is_never_stored(
    registry, developer, valid_uvl, uvlhub_accepts
):
    """The marketplace keeps the pointer. UVLHub keeps the model.

    A digest is metadata about the bytes, not the bytes, which is why it can be
    stored without breaking the rule it looks like it breaks.
    """
    registry.publish_release("demo_spl", upload(valid_uvl), developer)

    spl = registry.get_by_name("demo_spl")
    release = registry.releases.get_by_version(spl.id, 1)
    stored = " ".join(
        str(value) for value in (release.detail, release.filename, spl.description)
    )
    assert "features" not in stored
    assert valid_uvl not in stored


# ── The ordering, read back off the database ─────────────────────────


def test_a_publish_that_never_answers_leaves_the_row_behind_to_be_found(
    registry, developer, valid_uvl, uvlhub_accepts, monkeypatch
):
    """The whole point of reserving first, checked where it matters.

    The process is told nothing. What is left on disk is the only thing that
    can answer whether a DOI exists, so it has to be there, it has to say
    unknown, and it has to carry the dataset to go and look at.
    """
    monkeypatch.setattr(uvlhub, "upload", lambda *_a, **_kw: {"dataset_id": 77})
    uvlhub_accepts["fail"] = uvlhub.UvlhubUnavailable("read timed out")

    with pytest.raises(RegistryError) as caught:
        registry.publish_release("demo_spl", upload(valid_uvl), developer)

    assert caught.value.code == "release_undetermined"
    spl = registry.get_by_name("demo_spl")
    release = registry.releases.get_by_version(spl.id, 1)
    assert release.state == RELEASE_UNKNOWN
    assert release.uvlhub_dataset_id == 77
    assert release.doi == ""
    # The line's pointer never moved, because nothing is known to have been
    # published.
    assert spl.latest_doi == ""


def test_a_new_version_that_never_answers_still_names_its_dataset(
    registry, developer, valid_uvl, make_spl, uvlhub_accepts
):
    """On this path the id is known before the call, so it is written before it."""
    make_spl(name="demo_spl", owner_id=developer.id, uvlhub_dataset_id=55)
    uvlhub_accepts["fail"] = uvlhub.UvlhubUnavailable("read timed out")

    with pytest.raises(RegistryError):
        registry.publish_release("demo_spl", upload(valid_uvl), developer)

    spl = registry.get_by_name("demo_spl")
    release = registry.releases.get_by_version(spl.id, 1)
    assert release.state == RELEASE_UNKNOWN
    assert release.uvlhub_dataset_id == 55


def test_a_refusal_leaves_a_row_that_says_nothing_was_minted(
    registry, developer, valid_uvl, uvlhub_accepts
):
    uvlhub_accepts["fail"] = uvlhub.UvlhubRejected("UVLHub refused the model", 400)

    with pytest.raises(RegistryError) as caught:
        registry.publish_release("demo_spl", upload(valid_uvl), developer)

    assert caught.value.code == "uvlhub_rejected"
    spl = registry.get_by_name("demo_spl")
    release = registry.releases.get_by_version(spl.id, 1)
    assert release.state == RELEASE_FAILED
    assert release.completed_at is not None


# ── Idempotency, end to end ──────────────────────────────────────────


def test_republishing_the_same_model_mints_no_second_doi(
    registry, developer, valid_uvl, uvlhub_accepts
):
    """A permanent identifier for a model that already has one is waste.

    Worse, it is waste that cannot be taken back, which is why the digest
    decides this before anything reaches the network.
    """
    first = registry.publish_release("demo_spl", upload(valid_uvl), developer)
    again = registry.publish_release("demo_spl", upload(valid_uvl), developer)

    assert again["idempotent"] is True
    assert again["doi"] == first["doi"]
    assert len(uvlhub_accepts["publishes"]) == 1
    spl = registry.get_by_name("demo_spl")
    assert db.session.query(SplRelease).filter_by(spl_id=spl.id).count() == 1


def test_a_different_model_is_a_new_version_of_the_same_line(
    registry, developer, valid_uvl, uvlhub_accepts
):
    registry.publish_release("demo_spl", upload(valid_uvl), developer)
    changed = (
        valid_uvl + "\t\t\ttheme {org 'splent-io', package 'splent_feature_theme'}\n"
    )

    second = registry.publish_release("demo_spl", upload(changed), developer)

    spl = registry.get_by_name("demo_spl")
    assert second["version"] == 2
    assert second["doi"] == NEXT_DOI
    assert spl.latest_version == 2
    assert spl.latest_doi == NEXT_DOI
    # Versioned onto the dataset the registry recorded, never a fresh upload.
    assert uvlhub_accepts["new_versions"][0]["dataset_id"] == 42


def test_bytes_that_failed_are_re_armed_rather_than_duplicated(
    registry, developer, valid_uvl, uvlhub_accepts
):
    """A refusal minted nothing, so the same model may go again.

    It reuses its row, because the constraint on (line, digest) is what makes
    republication idempotent in the first place, and takes a fresh version so
    releases stay in publication order.
    """
    uvlhub_accepts["fail"] = uvlhub.UvlhubRejected("UVLHub is busy", 503)
    with pytest.raises(RegistryError):
        registry.publish_release("demo_spl", upload(valid_uvl), developer)

    uvlhub_accepts["fail"] = None
    result = registry.publish_release("demo_spl", upload(valid_uvl), developer)

    spl = registry.get_by_name("demo_spl")
    rows = db.session.query(SplRelease).filter_by(spl_id=spl.id).all()
    assert len(rows) == 1
    assert rows[0].attempts == 2
    assert rows[0].state == RELEASE_PUBLISHED
    assert result["version"] == 2


def test_bytes_whose_outcome_is_unknown_are_never_sent_again(
    registry, developer, valid_uvl, uvlhub_accepts
):
    """The refusal that keeps a second permanent DOI from existing."""
    uvlhub_accepts["fail"] = uvlhub.UvlhubUnavailable("gone")
    with pytest.raises(RegistryError):
        registry.publish_release("demo_spl", upload(valid_uvl), developer)

    uvlhub_accepts["fail"] = None
    with pytest.raises(RegistryError) as caught:
        registry.publish_release("demo_spl", upload(valid_uvl), developer)

    assert caught.value.code == "release_undetermined"
    assert caught.value.status == 409
    # Nothing reached UVLHub the second time, which is the point.
    assert uvlhub_accepts["publishes"] == []


def test_a_model_the_hub_sent_to_review_is_not_sent_again(
    registry, developer, valid_uvl, uvlhub_accepts
):
    """UVLHub mints its DOI when a curator approves it, days later. Freeing
    the bytes meanwhile would end with a second DOI for the same model."""
    uvlhub_accepts["fail"] = uvlhub.UvlhubPending("It waits for a reviewer.")
    with pytest.raises(RegistryError) as sent:
        registry.publish_release("demo_spl", upload(valid_uvl), developer)
    assert sent.value.code == "release_pending"
    assert "It waits for a reviewer." in str(sent.value)

    uvlhub_accepts["fail"] = None
    with pytest.raises(RegistryError) as again:
        registry.publish_release("demo_spl", upload(valid_uvl), developer)

    assert again.value.code == "release_undetermined"
    assert uvlhub_accepts["publishes"] == []


def test_an_administrator_settles_an_unknown_release_and_frees_the_bytes(
    registry, developer, valid_uvl, uvlhub_accepts, monkeypatch
):
    """What `splent feature:spl_registry settle` does, at the service level."""
    monkeypatch.setattr(uvlhub, "upload", lambda *_a, **_kw: {"dataset_id": 77})
    uvlhub_accepts["fail"] = uvlhub.UvlhubUnavailable("gone")
    with pytest.raises(RegistryError):
        registry.publish_release("demo_spl", upload(valid_uvl), developer)

    spl = registry.get_by_name("demo_spl")
    stuck = registry.releases.get_by_version(spl.id, 1)
    registry.settle_manually(stuck, note="UVLHub minted nothing, checked by hand")

    uvlhub_accepts["fail"] = None
    result = registry.publish_release("demo_spl", upload(valid_uvl), developer)

    assert result["doi"] == DOI
    assert db.session.query(SplRelease).filter_by(spl_id=spl.id).count() == 1


def test_settling_with_the_doi_that_was_found_moves_the_pointer(
    registry, developer, valid_uvl, uvlhub_accepts
):
    uvlhub_accepts["fail"] = uvlhub.UvlhubUnavailable("gone")
    with pytest.raises(RegistryError):
        registry.publish_release("demo_spl", upload(valid_uvl), developer)

    spl = registry.get_by_name("demo_spl")
    registry.settle_manually(
        registry.releases.get_by_version(spl.id, 1), doi="10.5281/zenodo.999"
    )

    refreshed = registry.get_by_name("demo_spl")
    assert refreshed.latest_doi == "10.5281/zenodo.999"
    assert refreshed.state == SPL_PUBLISHED


# ── Verification ─────────────────────────────────────────────────────


def test_content_that_comes_back_different_is_recorded_as_a_mismatch(
    registry, developer, valid_uvl, uvlhub_accepts, monkeypatch
):
    """The DOI still stands. The record just says what it actually holds."""
    monkeypatch.setattr(
        uvlhub, "fetch_published", lambda *_a, **_kw: b"features\n\tsomething_else\n"
    )

    result = registry.publish_release("demo_spl", upload(valid_uvl), developer)

    spl = registry.get_by_name("demo_spl")
    release = registry.releases.get_by_version(spl.id, 1)
    assert result["doi"] == DOI
    assert release.state == RELEASE_PUBLISHED
    assert release.verification == VERIFICATION_MISMATCH


# ── Ownership across two real developers ─────────────────────────────


def test_a_stranger_cannot_version_a_line_they_do_not_own(
    registry, developer, stranger, valid_uvl, uvlhub_accepts
):
    from splent_io.splent_feature_auth.models import User

    registry.publish_release("demo_spl", upload(valid_uvl), developer)
    intruder = db.session.get(User, stranger.id)

    with pytest.raises(RegistryError) as caught:
        registry.publish_release("demo_spl", upload(valid_uvl + "\n"), intruder)

    assert caught.value.status == 403
    assert caught.value.code == "not_owner"
    assert len(uvlhub_accepts["new_versions"]) == 0


def test_a_stranger_cannot_reach_another_lines_dataset(
    registry, developer, stranger, valid_uvl, make_spl, uvlhub_accepts
):
    """The dataset id is the thing that must never come from a caller.

    UVLHub's own ownership check passes for every dataset the marketplace key
    owns, so if the id were read from the request, one developer's upload would
    land on another developer's model with UVLHub's blessing.
    """
    from splent_io.splent_feature_auth.models import User

    make_spl(name="victim_spl", owner_id=developer.id, uvlhub_dataset_id=999)
    intruder = db.session.get(User, stranger.id)
    files = upload(valid_uvl.replace("demo_spl", "attacker_spl"), "attacker_spl.uvl")
    files.add("dataset_id", "999")
    files.add("uvlhub_dataset_id", "999")

    registry.publish_release("attacker_spl", files, intruder)

    # Their own line got a fresh dataset from UVLHub, not the one they named.
    assert uvlhub_accepts["new_versions"] == []
    assert registry.get_by_name("victim_spl").uvlhub_dataset_id == 999
    assert registry.get_by_name("attacker_spl").uvlhub_dataset_id == 42


def test_a_line_with_no_owner_refuses_everybody(
    registry, developer, valid_uvl, make_spl
):
    """The seeded lines arrive unowned, and stay unpublishable until handed over."""
    make_spl(name="demo_spl", owner_id=None)

    with pytest.raises(RegistryError) as caught:
        registry.publish_release("demo_spl", upload(valid_uvl), developer)

    assert caught.value.code == "no_owner"


def test_the_owning_developer_can_publish_once_the_line_is_handed_over(
    registry, developer, valid_uvl, make_spl, uvlhub_accepts
):
    make_spl(name="demo_spl", owner_id=None)
    spl = registry.get_by_name("demo_spl")
    registry.repository.update(spl.id, owner_id=developer.id)

    result = registry.publish_release("demo_spl", upload(valid_uvl), developer)

    assert result["doi"] == DOI


# ── Quotas, counted for real ─────────────────────────────────────────


def test_the_per_line_ceiling_stops_the_next_release(
    registry, developer, valid_uvl, uvlhub_accepts, test_client
):
    test_client.application.config["SPL_REGISTRY_MAX_RELEASES_PER_SPL"] = 2
    try:
        registry.publish_release("demo_spl", upload(valid_uvl), developer)
        registry.publish_release("demo_spl", upload(valid_uvl + "\n"), developer)

        with pytest.raises(RegistryError) as caught:
            registry.publish_release("demo_spl", upload(valid_uvl + "\n\n"), developer)
    finally:
        test_client.application.config["SPL_REGISTRY_MAX_RELEASES_PER_SPL"] = 5

    assert caught.value.code == "quota_exceeded"
    assert caught.value.status == 429
    spl = registry.get_by_name("demo_spl")
    assert db.session.query(SplRelease).filter_by(spl_id=spl.id).count() == 2


def test_the_ceiling_on_how_many_lines_one_developer_owns(
    registry, developer, valid_uvl, uvlhub_accepts, test_client
):
    test_client.application.config["SPL_REGISTRY_MAX_SPLS_PER_USER"] = 1
    try:
        registry.publish_release("demo_spl", upload(valid_uvl), developer)
        second = valid_uvl.replace("demo_spl", "other_spl")

        with pytest.raises(RegistryError) as caught:
            registry.publish_release(
                "other_spl", upload(second, "other_spl.uvl"), developer
            )
    finally:
        test_client.application.config["SPL_REGISTRY_MAX_SPLS_PER_USER"] = 0

    assert caught.value.code == "quota_exceeded"
    assert db.session.query(Spl).count() == 1


def test_being_over_quota_registers_no_line(
    registry, developer, valid_uvl, test_client
):
    """A refused caller must not walk away holding the name they were refused."""
    test_client.application.config["SPL_REGISTRY_MAX_RELEASES_TOTAL"] = 0
    try:
        with pytest.raises(RegistryError):
            registry.publish_release("demo_spl", upload(valid_uvl), developer)
    finally:
        test_client.application.config["SPL_REGISTRY_MAX_RELEASES_TOTAL"] = 100

    assert db.session.query(Spl).count() == 0
    assert registry.get_by_name("demo_spl") is None


# ── The bound on the one shared key ──────────────────────────────────


def test_a_retry_of_refused_bytes_spends_the_allowance(
    registry, developer, valid_uvl, uvlhub_accepts, test_client
):
    """The fatal one: an unlimited relay behind a ceiling that never moved.

    Retrying bytes that settled as FAILED re-arms the EXISTING release row
    rather than inserting a new one, and every quota used to be a COUNT of
    release rows. So the per user, per line and global counters stayed frozen
    at 1 no matter how many times the relay was actually invoked, and one
    account could spend the single marketplace key without limit, for ever.

    Three refused attempts, one release row, three calls charged.
    """
    test_client.application.config["SPL_REGISTRY_MAX_RELEASES_PER_USER"] = 3
    uvlhub_accepts["fail"] = uvlhub.UvlhubRejected("UVLHub refused the model", 400)
    try:
        for _attempt in range(3):
            with pytest.raises(RegistryError):
                registry.publish_release("demo_spl", upload(valid_uvl), developer)

        with pytest.raises(RegistryError) as caught:
            registry.publish_release("demo_spl", upload(valid_uvl), developer)
    finally:
        test_client.application.config["SPL_REGISTRY_MAX_RELEASES_PER_USER"] = 10

    assert caught.value.code == "quota_exceeded"
    assert caught.value.status == 429
    spl = registry.get_by_name("demo_spl")
    # Still one release row, exactly as the append-only model says.
    rows = db.session.query(SplRelease).filter_by(spl_id=spl.id).all()
    assert len(rows) == 1
    assert rows[0].attempts == 3
    # And three charges against the key, which is what was actually spent.
    assert registry.key_calls.count_recent_for_user(developer.id, 24) == 3


def test_the_ledger_records_one_call_per_relay_invocation(
    registry, developer, valid_uvl, uvlhub_accepts
):
    spl_before = registry.key_calls.count_recent(24)
    registry.publish_release("demo_spl", upload(valid_uvl), developer)
    registry.publish_release("demo_spl", upload(valid_uvl + "\n"), developer)

    assert registry.key_calls.count_recent(24) == spl_before + 2


def test_an_idempotent_republication_charges_nothing(
    registry, developer, valid_uvl, uvlhub_accepts
):
    """It sends nothing, so it must spend nothing."""
    registry.publish_release("demo_spl", upload(valid_uvl), developer)
    charged = registry.key_calls.count_recent(24)

    registry.publish_release("demo_spl", upload(valid_uvl), developer)

    assert registry.key_calls.count_recent(24) == charged


# ── A settled release is never re-armed ──────────────────────────────


def test_reserving_over_a_published_row_never_erases_its_doi(
    registry, developer, valid_uvl, uvlhub_accepts
):
    """The other fatal one, at the level it happens.

    ``_reserve`` used to re-arm whatever ``get_by_content`` returned, without
    looking at its state, on the strength of a caller-side guarantee that
    ``_existing_outcome`` had already filtered it. Called on a PUBLISHED row it
    set state=reserved and doi="", erasing a permanent identifier from the
    registry, and then relayed the same bytes again and minted a second one.
    """
    first = registry.publish_release("demo_spl", upload(valid_uvl), developer)
    spl = registry.get_by_name("demo_spl")
    published = registry.releases.get_by_version(spl.id, 1)
    payload = registry.validate_upload(upload(valid_uvl))

    with pytest.raises(Exception) as caught:
        registry._reserve(spl, payload, developer, {"name": "Ada"})

    # It hands the finished answer back rather than re-arming the row.
    assert getattr(caught.value, "result", {}).get("doi") == first["doi"]
    refreshed = registry.releases.get_by_version(spl.id, 1)
    assert refreshed.id == published.id
    assert refreshed.state == RELEASE_PUBLISHED
    assert refreshed.doi == first["doi"]
    assert len(uvlhub_accepts["publishes"]) == 1


def test_reserving_over_an_undetermined_row_refuses_instead(
    registry, developer, valid_uvl, uvlhub_accepts
):
    uvlhub_accepts["fail"] = uvlhub.UvlhubUnavailable("gone")
    with pytest.raises(RegistryError):
        registry.publish_release("demo_spl", upload(valid_uvl), developer)
    uvlhub_accepts["fail"] = None

    spl = registry.get_by_name("demo_spl")
    payload = registry.validate_upload(upload(valid_uvl))

    with pytest.raises(RegistryError) as caught:
        registry._reserve(spl, payload, developer, {"name": "Ada"})

    assert caught.value.code == "release_undetermined"
    assert registry.releases.get_by_version(spl.id, 1).state == RELEASE_UNKNOWN


# ── A withdrawn line is not an existence oracle ───────────────────────


def test_a_withdrawn_name_and_a_free_name_answer_the_same_thing(
    registry, developer, valid_uvl, make_spl, test_client
):
    """The documented probe, which used to be free and unlimited.

    Own as many lines as you are allowed to, and from then on every FREE name
    answered 429 from the claim ceiling while every WITHDRAWN name answered 404
    from the ownership check, which ran before a single quota was counted. That
    is a distinguisher between "nobody holds this name" and "an administrator
    took this one down", available cost free and for ever to any write_spl
    token.
    """
    make_spl(name="withdrawn_spl", owner_id=None, listed=False)
    make_spl(name="owned_spl", owner_id=developer.id)
    test_client.application.config["SPL_REGISTRY_MAX_SPLS_PER_USER"] = 1
    try:
        with pytest.raises(RegistryError) as on_free:
            registry.publish_release(
                "free_spl",
                upload(valid_uvl.replace("demo_spl", "free_spl"), "free_spl.uvl"),
                developer,
            )
        with pytest.raises(RegistryError) as on_withdrawn:
            registry.publish_release(
                "withdrawn_spl",
                upload(
                    valid_uvl.replace("demo_spl", "withdrawn_spl"),
                    "withdrawn_spl.uvl",
                ),
                developer,
            )
    finally:
        test_client.application.config["SPL_REGISTRY_MAX_SPLS_PER_USER"] = 0

    assert on_free.value.to_payload() == on_withdrawn.value.to_payload()
    assert on_free.value.status == on_withdrawn.value.status == 429


def test_the_owner_of_a_withdrawn_line_still_publishes_to_it(
    registry, developer, valid_uvl, make_spl, uvlhub_accepts
):
    """Withdrawing hides a line from the world, not from the developer."""
    make_spl(name="demo_spl", owner_id=developer.id, listed=False)

    result = registry.publish_release("demo_spl", upload(valid_uvl), developer)

    assert result["doi"] == DOI


# ── A line imported with a DOI and no dataset ────────────────────────


def test_a_seeded_line_is_versioned_onto_the_dataset_its_doi_belongs_to(
    registry, developer, valid_uvl, make_spl, uvlhub_accepts, monkeypatch
):
    """A line that predates the registry, which used to orphan the old DOI.

    Every line that predates this registry carries a real published DOI and no
    dataset id, because a metadata.toml never held one. ``_forward_and_settle``
    chose between versioning and creating purely on that missing id, so the
    first real publication minted an unrelated DOI on a brand new dataset and
    ``_promote`` overwrote the pointer with it. The original stayed permanent
    on Zenodo with nothing pointing at it, and not as a predecessor of the new
    one, so the version chain was cut in two.
    """
    asked = []
    monkeypatch.setattr(
        uvlhub,
        "lookup_doi",
        lambda doi: asked.append(doi) or {"dataset_id": 4242},
    )
    make_spl(
        name="demo_spl",
        owner_id=developer.id,
        latest_doi="10.5281/zenodo.21610307",
        latest_file="demo_spl.uvl",
        latest_version=1,
        uvlhub_dataset_id=None,
    )

    result = registry.publish_release("demo_spl", upload(valid_uvl), developer)

    assert asked == ["10.5281/zenodo.21610307"]
    # Versioned onto the existing dataset, never uploaded as a new one.
    assert uvlhub_accepts["uploads"] == []
    assert uvlhub_accepts["new_versions"][0]["dataset_id"] == 4242
    assert result["doi"] == NEXT_DOI
    spl = registry.get_by_name("demo_spl")
    assert spl.uvlhub_dataset_id == 4242
    # Version 1 of the registry's own release history: the imported line has a
    # DOI but no release row of its own, so this is the first one recorded.
    assert registry.releases.get_by_version(spl.id, 1).uvlhub_dataset_id == 4242


def test_a_doi_uvlhub_cannot_resolve_refuses_rather_than_minting_a_second(
    registry, developer, valid_uvl, make_spl, uvlhub_accepts, monkeypatch
):
    def refuse(_doi):
        raise uvlhub.UvlhubRejected("No dataset for that DOI", 404)

    monkeypatch.setattr(uvlhub, "lookup_doi", refuse)
    make_spl(
        name="demo_spl",
        owner_id=developer.id,
        latest_doi="10.5281/zenodo.21610307",
        latest_version=1,
    )

    with pytest.raises(RegistryError) as caught:
        registry.publish_release("demo_spl", upload(valid_uvl), developer)

    assert caught.value.code == "dataset_unresolved"
    assert uvlhub_accepts["uploads"] == []
    assert uvlhub_accepts["new_versions"] == []
    spl = registry.get_by_name("demo_spl")
    # The pointer never moved, and the reservation says nothing was minted.
    assert spl.latest_doi == "10.5281/zenodo.21610307"
    assert registry.releases.get_by_version(spl.id, 1).state == RELEASE_FAILED
