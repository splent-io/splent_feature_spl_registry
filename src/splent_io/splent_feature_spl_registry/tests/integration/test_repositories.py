"""The registry against a real database.

The unit level runs the service with mocked repositories, which proves the
decisions are made in the right order but proves nothing about the queries. The
things below only exist in the database and cannot be mocked into being true:

* the unique constraints, which are what actually make republication idempotent
  and version numbers unique when two workers race;
* the quota counts, which are SQL COUNTs over a rolling window rather than a
  number held in a process;
* the withdrawn-line filter, which is one flag read by three different callers.
"""

from datetime import timedelta

import pytest
from sqlalchemy.exc import IntegrityError

from splent_io.splent_feature_spl_registry.models import (
    RELEASE_FAILED,
    RELEASE_PUBLISHED,
    RELEASE_RESERVED,
    RELEASE_UNKNOWN,
    Spl,
    SplKeyCall,
    SplRelease,
    utcnow,
)
from splent_io.splent_feature_spl_registry.repositories import (
    SplKeyCallRepository,
    SplReleaseRepository,
    SplRepository,
)
from splent_framework.db import db


@pytest.fixture
def repos(test_client):
    """Both repositories, inside an app context, on the real test database."""
    with test_client.application.app_context():
        yield SplRepository(), SplReleaseRepository()


@pytest.fixture
def key_calls(test_client):
    """The ledger the quotas are counted over."""
    with test_client.application.app_context():
        yield SplKeyCallRepository()


def _add_key_call(spl_id, user_id=None, release_id=None):
    call = SplKeyCall(spl_id=spl_id, user_id=user_id, release_id=release_id)
    db.session.add(call)
    db.session.commit()
    return call


def _add_release(spl_id, version, digest, **fields):
    release = SplRelease(
        spl_id=spl_id, version=version, content_sha256=digest, **fields
    )
    db.session.add(release)
    db.session.commit()
    return release


def _add_spl(name, **fields):
    spl = Spl(name=name, **fields)
    db.session.add(spl)
    db.session.commit()
    return spl


# ── Finding a line ───────────────────────────────────────────────────


def test_a_line_is_found_by_its_name(repos):
    spls, _releases = repos
    _add_spl("demo_spl")

    assert spls.get_by_name("demo_spl").name == "demo_spl"
    assert spls.get_by_name("no_such_spl") is None
    assert spls.get_by_name("") is None
    assert spls.get_by_name(None) is None


def test_two_lines_cannot_share_a_name(repos):
    """The constraint that makes /api/v1/spls/<name> unambiguous."""
    spls, _releases = repos
    _add_spl("demo_spl")

    with pytest.raises(IntegrityError):
        _add_spl("demo_spl")
    db.session.rollback()


def test_the_public_listing_leaves_out_withdrawn_lines(repos):
    spls, _releases = repos
    _add_spl("public_spl", listed=True)
    _add_spl("withdrawn_spl", listed=False)

    assert [spl.name for spl in spls.list_listed()] == ["public_spl"]
    assert [spl.name for spl in spls.list_all()] == ["public_spl", "withdrawn_spl"]


def test_a_line_is_listed_unless_somebody_says_otherwise(repos):
    """The default has to be public, or a registry indexes nothing."""
    spls, _releases = repos
    _add_spl("demo_spl")

    assert spls.get_by_name("demo_spl").is_listed is True


def test_lines_are_counted_per_owner(repos):
    spls, _releases = repos
    _add_spl("one_spl", owner_id=None)
    _add_spl("two_spl", owner_id=None)

    assert spls.count_for_owner(1) == 0


def test_the_lines_of_one_owner_are_listed_apart(repos, owner, stranger):
    spls, _releases = repos
    _add_spl("mine_spl", owner_id=owner.id)
    _add_spl("theirs_spl", owner_id=stranger.id)

    assert [spl.name for spl in spls.list_for_owner(owner.id)] == ["mine_spl"]
    assert spls.count_for_owner(owner.id) == 1


# ── Idempotency, enforced by the database ────────────────────────────


def test_the_same_bytes_cannot_be_recorded_twice_for_one_line(repos):
    """The constraint republication rests on.

    Without it two racing workers could each mint a permanent DOI for the same
    model, and the second one would be impossible to take back.
    """
    spls, _releases = repos
    spl = _add_spl("demo_spl")
    _add_release(spl.id, 1, "a" * 64)

    with pytest.raises(IntegrityError):
        _add_release(spl.id, 2, "a" * 64)
    db.session.rollback()


def test_the_same_bytes_may_be_recorded_for_different_lines(repos):
    """Two product lines sharing a model is odd but not a conflict."""
    spls, _releases = repos
    first = _add_spl("first_spl")
    second = _add_spl("second_spl")

    _add_release(first.id, 1, "a" * 64)
    _add_release(second.id, 1, "a" * 64)

    assert _releases.get_by_content(first.id, "a" * 64).spl_id == first.id
    assert _releases.get_by_content(second.id, "a" * 64).spl_id == second.id


def test_two_releases_cannot_share_a_version(repos):
    spls, _releases = repos
    spl = _add_spl("demo_spl")
    _add_release(spl.id, 1, "a" * 64)

    with pytest.raises(IntegrityError):
        _add_release(spl.id, 1, "b" * 64)
    db.session.rollback()


def test_the_imported_empty_digest_never_matches_a_real_payload(repos):
    """A seeded line carries no digest, so it claims nothing about any bytes.

    A sha256 is 64 characters. The empty string is 0, so the idempotency lookup
    can never resolve a real upload onto an imported release and hand back a
    DOI whose content nobody ever compared.
    """
    spls, _releases = repos
    spl = _add_spl("demo_spl")
    _add_release(spl.id, 1, "", doi="10.5281/zenodo.1", state=RELEASE_PUBLISHED)

    assert _releases.get_by_content(spl.id, "a" * 64) is None
    assert _releases.get_by_content(spl.id, "") is not None


# ── Versions ─────────────────────────────────────────────────────────


def test_the_first_version_of_a_line_is_one(repos):
    spls, _releases = repos
    spl = _add_spl("demo_spl")

    assert _releases.next_version(spl.id) == 1


def test_a_failed_release_still_burns_its_version_number(repos):
    """Versions follow publication order, not success."""
    spls, _releases = repos
    spl = _add_spl("demo_spl")
    _add_release(spl.id, 1, "a" * 64, state=RELEASE_FAILED)
    _add_release(spl.id, 2, "b" * 64, state=RELEASE_PUBLISHED)

    assert _releases.next_version(spl.id) == 3


def test_the_latest_published_release_ignores_the_unfinished_ones(repos):
    spls, _releases = repos
    spl = _add_spl("demo_spl")
    _add_release(spl.id, 1, "a" * 64, state=RELEASE_PUBLISHED, doi="10.5072/1")
    _add_release(spl.id, 2, "b" * 64, state=RELEASE_UNKNOWN)
    _add_release(spl.id, 3, "c" * 64, state=RELEASE_RESERVED)

    latest = _releases.latest_published(spl.id)

    assert latest.version == 1
    assert latest.doi == "10.5072/1"


def test_releases_are_listed_newest_first(repos):
    spls, _releases = repos
    spl = _add_spl("demo_spl")
    for version in (1, 2, 3):
        _add_release(spl.id, version, str(version) * 64)

    assert [r.version for r in _releases.list_for_spl(spl.id)] == [3, 2, 1]


# ── Quotas, counted in SQL over a rolling window ─────────────────────
#
# Counted over the KEY CALL ledger, not over the releases. A release row is
# re-armed rather than duplicated when refused bytes are sent again, so a COUNT
# of releases says "one call" however many times the relay actually ran, and
# every ceiling that bounds the single shared key stays frozen at 1.


def test_every_call_counts_whatever_came_of_it(repos, key_calls, owner):
    """A refused release still spent a call on the one shared key."""
    spls, _releases = repos
    spl = _add_spl("demo_spl", owner_id=owner.id)
    _add_release(spl.id, 1, "a" * 64, state=RELEASE_PUBLISHED, published_by_id=owner.id)
    _add_release(spl.id, 2, "b" * 64, state=RELEASE_FAILED, published_by_id=owner.id)
    _add_release(spl.id, 3, "c" * 64, state=RELEASE_UNKNOWN, published_by_id=owner.id)
    for _ in range(3):
        _add_key_call(spl.id, user_id=owner.id)

    assert key_calls.count_recent(24) == 3
    assert key_calls.count_recent_for_user(owner.id, 24) == 3
    assert key_calls.count_recent_for_spl(spl.id, 24) == 3


def test_retries_that_share_one_release_row_still_count_separately(
    repos, key_calls, owner
):
    """The whole reason this ledger exists.

    One release row, three calls on the key. Counting rows would have answered
    1 and let the fourth, the fortieth and the four hundredth through.
    """
    spls, _releases = repos
    spl = _add_spl("demo_spl", owner_id=owner.id)
    release = _add_release(
        spl.id, 1, "a" * 64, state=RELEASE_FAILED, published_by_id=owner.id, attempts=3
    )
    for _ in range(3):
        _add_key_call(spl.id, user_id=owner.id, release_id=release.id)

    assert db.session.query(SplRelease).filter_by(spl_id=spl.id).count() == 1
    assert key_calls.count_recent_for_user(owner.id, 24) == 3


def test_a_call_older_than_the_window_stops_counting(repos, key_calls, owner):
    """The allowance is rolling, so it has to expire out of the window."""
    spls, _releases = repos
    spl = _add_spl("demo_spl", owner_id=owner.id)
    old = _add_key_call(spl.id, user_id=owner.id)
    old.created_at = (utcnow() - timedelta(hours=48)).replace(tzinfo=None)
    db.session.commit()

    assert key_calls.count_recent(24) == 0
    assert key_calls.count_recent(72) == 1


def test_one_developers_calls_do_not_count_against_another(
    repos, key_calls, owner, stranger
):
    spls, _releases = repos
    spl = _add_spl("demo_spl", owner_id=owner.id)
    _add_key_call(spl.id, user_id=owner.id)

    assert key_calls.count_recent_for_user(owner.id, 24) == 1
    assert key_calls.count_recent_for_user(stranger.id, 24) == 0


def test_one_lines_calls_do_not_count_against_another(repos, key_calls):
    spls, _releases = repos
    first = _add_spl("first_spl")
    second = _add_spl("second_spl")
    _add_key_call(first.id)

    assert key_calls.count_recent_for_spl(first.id, 24) == 1
    assert key_calls.count_recent_for_spl(second.id, 24) == 0


def test_the_global_count_spans_every_line_and_every_developer(
    repos, key_calls, owner, stranger
):
    """The ceiling that bounds the single marketplace key."""
    spls, _releases = repos
    first = _add_spl("first_spl", owner_id=owner.id)
    second = _add_spl("second_spl", owner_id=stranger.id)
    _add_key_call(first.id, user_id=owner.id)
    _add_key_call(second.id, user_id=stranger.id)

    assert key_calls.count_recent(24) == 2
