"""The registry service, with the repositories and the relay mocked out.

The tests that matter most in this file are the ordering ones: that the release
row exists before UVLHub is called, and that a call which never reports back
settles as undetermined rather than as a failure the developer would be invited
to retry.
"""

import io
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from werkzeug.datastructures import FileStorage, MultiDict

from splent_io.splent_feature_spl_registry import uvlhub
from splent_io.splent_feature_spl_registry.models import (
    RELEASE_FAILED,
    RELEASE_PUBLISHED,
    RELEASE_RESERVED,
    RELEASE_UNKNOWN,
    SPL_BLOCKED,
    VERIFICATION_MATCH,
    VERIFICATION_MISMATCH,
    VERIFICATION_UNKNOWN,
)
from splent_io.splent_feature_spl_registry.services import (
    DEFAULT_AUTHOR,
    MAX_UVL_BYTES,
    RegistryError,
    SplRegistryService,
)

VALID_UVL = (
    "features\n"
    "\tdemo_spl\n"
    "\t\tmandatory\n"
    "\t\t\tauth {org 'splent-io', package 'splent_feature_auth'}\n"
)


def upload(content=VALID_UVL, filename="demo_spl.uvl", field="file", count=1):
    """A request.files lookalike carrying `count` parts."""
    data = MultiDict()
    if isinstance(content, str):
        content = content.encode("utf-8")
    for _index in range(count):
        data.add(field, FileStorage(stream=io.BytesIO(content), filename=filename))
    return data


def fake_spl(**overrides):
    spl = MagicMock()
    spl.id = 1
    spl.name = "demo_spl"
    spl.description = ""
    spl.owner_id = 7
    spl.uvlhub_dataset_id = None
    spl.uvl_mirror = "uvlhub.io"
    spl.state = "draft"
    spl.latest_version = 0
    # Set explicitly rather than left to the mock: is_listed decides between
    # 403 and 404, and a MagicMock attribute is truthy, so a test that meant to
    # exercise the withdrawn branch would silently exercise the other one.
    spl.listed = True
    spl.is_listed = True
    # Same trap, and this one reaches the network. A line with a DOI and no
    # dataset id is versioned onto whatever UVLHub says that DOI belongs to,
    # so a truthy mock here would send every test down the lookup path.
    spl.latest_doi = ""
    for key, value in overrides.items():
        setattr(spl, key, value)
    return spl


def fake_release(**overrides):
    release = MagicMock()
    release.id = 11
    release.version = 1
    release.doi = ""
    release.state = RELEASE_RESERVED
    release.verification = "pending"
    release.content_sha256 = "sha"
    release.filename = "demo_spl.uvl"
    release.author_name = "Ada Lovelace"
    release.attempts = 1
    release.uvlhub_dataset_id = None
    release.spl_id = 1
    for key, value in overrides.items():
        setattr(release, key, value)
    return release


def user(user_id=7, email="owner@example.com"):
    person = MagicMock()
    person.id = user_id
    person.email = email
    return person


@pytest.fixture
def service(test_app, monkeypatch):
    """A service whose three repositories are mocks, inside an app context.

    The app is there only so app.config and the service locator resolve. Not a
    single query or request leaves this test.

    The publishing gate is replaced by a plain pass through. It is the one
    piece of this service that does talk to the database, on its own
    connection, and what it serialises cannot be observed from a single
    threaded test anyway. What it does inside the gate is tested here; that the
    gate holds is tested at the integration level, where there is a real
    database to hold it against.
    """
    # The lineage of a line the registry has kept up with ends at the dataset
    # on its row. A test about a lagging row replaces this.
    monkeypatch.setattr(
        uvlhub,
        "versions",
        lambda dataset_id: {"latest": {"dataset_id": dataset_id}},
    )
    with test_app.app_context():
        instance = SplRegistryService()
        instance.repository = MagicMock()
        instance.releases = MagicMock()
        instance.key_calls = MagicMock()
        instance.releases.next_version.return_value = 1
        instance.releases.get_by_content.return_value = None
        # Nothing else of the line is being published, and nothing of it is
        # waiting to be found on UVLHub.
        instance.releases.in_flight_for_spl.return_value = None
        instance.releases.list_undetermined.return_value = []
        # A settlement is a conditional UPDATE in the real repository, which is
        # proved against the database at the integration level. Here it is
        # routed through update(), so every test reads what was written in one
        # place.
        # And it hands back a release with a real version number, which the
        # pointer is compared against.
        instance.releases.update.return_value = fake_release()
        instance.releases.settle.side_effect = (
            lambda release_id, _from_states, **fields: instance.releases.update(
                release_id, **fields
            )
        )
        # The ceilings count calls on the shared key, not release rows.
        instance.key_calls.count_recent.return_value = 0
        instance.key_calls.count_recent_for_user.return_value = 0
        instance.key_calls.count_recent_for_spl.return_value = 0
        instance.repository.count_for_owner.return_value = 0
        with patch(
            "splent_io.splent_feature_spl_registry.services.publishing_gate",
            _open_gate,
        ):
            yield instance


@contextmanager
def _open_gate(_timeout=0):
    """A gate that is always free. See the ``service`` fixture."""
    yield


# ── Validation, in cost order ────────────────────────────────────────


def test_a_valid_model_passes_every_check(service):
    payload = service.validate_upload(upload())

    assert payload.root == "demo_spl"
    assert payload.filename == "demo_spl.uvl"
    assert payload.size == len(VALID_UVL.encode("utf-8"))
    assert len(payload.sha256) == 64


def test_the_field_may_also_be_called_uvl_file(service):
    payload = service.validate_upload(upload(field="uvl_file"))

    assert payload.root == "demo_spl"


def test_no_file_part_is_refused(service):
    with pytest.raises(RegistryError) as caught:
        service.validate_upload(MultiDict())

    assert caught.value.code == "no_file"
    assert caught.value.status == 400


def test_several_file_parts_are_refused(service):
    with pytest.raises(RegistryError) as caught:
        service.validate_upload(upload(count=2))

    assert caught.value.code == "too_many_files"


def test_one_part_under_each_accepted_name_is_still_two_parts(service):
    """Counting only one field name would let the other be quietly ignored."""
    data = upload()
    data.add("uvl_file", FileStorage(io.BytesIO(b"features\n\tx\n"), "x.uvl"))

    with pytest.raises(RegistryError) as caught:
        service.validate_upload(data)

    assert caught.value.code == "too_many_files"


@pytest.mark.parametrize(
    "filename",
    ["../../etc/passwd.uvl", "a/b.uvl", "a\\b.uvl", "", "model.txt", "model"],
)
def test_unsafe_or_wrong_file_names_are_refused(service, filename):
    with pytest.raises(RegistryError) as caught:
        service.validate_upload(upload(filename=filename))

    assert caught.value.code == "bad_filename"


def test_a_model_below_the_floor_is_refused(service):
    with pytest.raises(RegistryError) as caught:
        service.validate_upload(upload(content=b"feat"))

    assert caught.value.code == "too_small"


def test_a_model_above_uvlhubs_own_cap_is_refused(service):
    with pytest.raises(RegistryError) as caught:
        service.validate_upload(upload(content=b"x" * (MAX_UVL_BYTES + 1)))

    assert caught.value.code == "too_large"
    assert caught.value.status == 413


def test_the_cap_is_exactly_uvlhubs():
    """Mirroring the remote cap is the point: 1 MB is 1 MB on both sides."""
    assert MAX_UVL_BYTES == uvlhub.UVL_MAX_BYTES == 1024 * 1024


def test_content_that_is_not_utf8_is_refused(service):
    with pytest.raises(RegistryError) as caught:
        service.validate_upload(upload(content=b"features\n\t\xff\xfe root\n"))

    assert caught.value.code == "not_utf8"


def test_content_that_does_not_parse_is_refused(service):
    with pytest.raises(RegistryError) as caught:
        service.validate_upload(upload(content=b"just some prose, honestly"))

    assert caught.value.code == "invalid_uvl"
    assert "does not parse" in caught.value.message


@pytest.mark.parametrize("name", ["", "Demo", "9lives", "demo-spl", "demo spl", "a"])
def test_a_malformed_line_name_is_refused(service, name):
    with pytest.raises(RegistryError) as caught:
        service.publish_release(name, upload(), user())

    assert caught.value.code == "invalid_name"


def test_the_root_feature_has_to_be_the_line_name(service):
    with pytest.raises(RegistryError) as caught:
        service.publish_release("other_spl", upload(), user())

    assert caught.value.code == "root_mismatch"
    assert "demo_spl" in caught.value.message
    service.releases.create.assert_not_called()


# ── Kill switch ──────────────────────────────────────────────────────


def test_the_kill_switch_closes_publishing(service):
    from flask import current_app

    current_app.config["SPL_REGISTRY_PUBLISHING_ENABLED"] = False
    try:
        with pytest.raises(RegistryError) as caught:
            service.publish_release("demo_spl", upload(), user())
    finally:
        current_app.config["SPL_REGISTRY_PUBLISHING_ENABLED"] = True

    assert caught.value.code == "publishing_disabled"
    assert caught.value.status == 503


def test_the_kill_switch_leaves_reading_alone(service):
    from flask import current_app

    service.repository.list_listed.return_value = []
    current_app.config["SPL_REGISTRY_PUBLISHING_ENABLED"] = False
    try:
        assert service.index_payload() == {"total": 0, "spls": []}
    finally:
        current_app.config["SPL_REGISTRY_PUBLISHING_ENABLED"] = True


def test_a_marketplace_with_no_key_cannot_publish(service, monkeypatch):
    from flask import current_app

    monkeypatch.setitem(current_app.config, "UVLHUB_API_KEY", "")

    with pytest.raises(RegistryError) as caught:
        service.publish_release("demo_spl", upload(), user())

    assert caught.value.status == 503


# ── Ownership ────────────────────────────────────────────────────────


def test_another_developers_line_is_refused(service):
    service.repository.get_by_name.return_value = fake_spl(owner_id=99)

    with pytest.raises(RegistryError) as caught:
        service.publish_release("demo_spl", upload(), user(user_id=7))

    assert caught.value.code == "not_owner"
    assert caught.value.status == 403
    service.releases.create.assert_not_called()


def test_an_unowned_line_is_refused(service):
    """The seeded founding lines arrive without an owner."""
    service.repository.get_by_name.return_value = fake_spl(owner_id=None)

    with pytest.raises(RegistryError) as caught:
        service.publish_release("demo_spl", upload(), user())

    assert caught.value.code == "no_owner"
    assert caught.value.status == 403


def test_a_blocked_line_is_refused(service):
    service.repository.get_by_name.return_value = fake_spl(state=SPL_BLOCKED)

    with pytest.raises(RegistryError) as caught:
        service.publish_release("demo_spl", upload(), user())

    assert caught.value.code == "spl_blocked"


# ── 403 or 404, never an oracle ──────────────────────────────────────
#
# A 403 admits the name is taken. That is free to admit about a line anybody
# can already read in GET /api/v1/spls, and is a disclosure about one the read
# path is hiding. So the two answers follow the listing, and nothing else.


@pytest.mark.parametrize(
    "overrides, code",
    [
        ({"owner_id": 99}, "not_owner"),
        ({"owner_id": None}, "no_owner"),
        ({"state": SPL_BLOCKED}, "spl_blocked"),
    ],
)
def test_a_listed_line_admits_it_is_taken(service, overrides, code):
    service.repository.get_by_name.return_value = fake_spl(**overrides)

    with pytest.raises(RegistryError) as caught:
        service.publish_release("demo_spl", upload(), user(user_id=7))

    assert caught.value.status == 403
    assert caught.value.code == code


@pytest.mark.parametrize(
    "overrides",
    [{"owner_id": 99}, {"owner_id": None}, {"state": SPL_BLOCKED}],
)
def test_a_withdrawn_line_answers_as_if_it_did_not_exist(service, overrides):
    """Every refusal about a withdrawn line collapses into the same 404."""
    service.repository.get_by_name.return_value = fake_spl(
        listed=False, is_listed=False, **overrides
    )

    with pytest.raises(RegistryError) as caught:
        service.publish_release("demo_spl", upload(), user(user_id=7))

    assert caught.value.status == 404
    assert caught.value.code == "unknown_spl"


def test_the_withdrawn_refusal_is_the_unknown_one_word_for_word(service):
    """Indistinguishable means indistinguishable, down to the payload.

    A different wording, a different code or an extra field would hand back
    exactly the bit the 404 exists to withhold.
    """
    service.repository.get_by_name.return_value = fake_spl(
        owner_id=99, listed=False, is_listed=False
    )

    with pytest.raises(RegistryError) as caught:
        service.publish_release("demo_spl", upload(), user(user_id=7))

    assert (
        caught.value.to_payload() == service.unknown_spl_error("demo_spl").to_payload()
    )


def test_the_owner_of_a_withdrawn_line_can_still_publish_to_it(service, monkeypatch):
    """Withdrawing hides a line from the world, it does not freeze its owner."""
    service.repository.get_by_name.return_value = fake_spl(
        owner_id=7, listed=False, is_listed=False
    )
    published = fake_release(doi="10.5072/zenodo.1", state=RELEASE_PUBLISHED)
    service.releases.create.return_value = published
    service.releases.update.return_value = published
    _stub_publish(monkeypatch, served=VALID_UVL.encode("utf-8"))

    result = service.publish_release("demo_spl", upload(), user(user_id=7))

    assert result["doi"] == "10.5072/zenodo.1"


def test_the_public_index_leaves_out_withdrawn_lines(service):
    """One flag, and the listing is the side that defines it."""
    service.repository.list_listed.return_value = [fake_spl()]

    service.index_payload()

    service.repository.list_listed.assert_called_once()
    service.repository.list_all.assert_not_called()


def test_a_withdrawn_line_is_not_readable_by_name(service):
    service.repository.get_by_name.return_value = fake_spl(
        listed=False, is_listed=False
    )

    assert service.get_public_by_name("demo_spl") is None
    with pytest.raises(RegistryError) as caught:
        service.require_public_by_name("demo_spl")
    assert caught.value.status == 404


def test_a_new_line_is_claimed_by_its_first_publisher(service, monkeypatch):
    service.repository.get_by_name.return_value = None
    service.repository.create.return_value = fake_spl(owner_id=7)
    service.releases.create.return_value = fake_release()
    _stub_publish(monkeypatch)

    service.publish_release("demo_spl", upload(), user(user_id=7))

    assert service.repository.create.call_args.kwargs["owner_id"] == 7


def test_owning_too_many_lines_stops_a_new_claim(service):
    from flask import current_app

    service.repository.get_by_name.return_value = None
    current_app.config["SPL_REGISTRY_MAX_SPLS_PER_USER"] = 2
    service.repository.count_for_owner.return_value = 2
    try:
        with pytest.raises(RegistryError) as caught:
            service.publish_release("demo_spl", upload(), user())
    finally:
        current_app.config["SPL_REGISTRY_MAX_SPLS_PER_USER"] = 0

    assert caught.value.code == "quota_exceeded"
    service.repository.create.assert_not_called()


def test_no_ceiling_on_lines_by_default(service):
    from flask import current_app

    service.repository.get_by_name.return_value = None
    current_app.config["SPL_REGISTRY_MAX_SPLS_PER_USER"] = 0
    service.repository.count_for_owner.return_value = 500

    service._check_claim_quota(user())

    service.repository.count_for_owner.assert_not_called()


# ── Quotas ───────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "counter, setting",
    [
        ("count_recent", "SPL_REGISTRY_MAX_RELEASES_TOTAL"),
        ("count_recent_for_user", "SPL_REGISTRY_MAX_RELEASES_PER_USER"),
        ("count_recent_for_spl", "SPL_REGISTRY_MAX_RELEASES_PER_SPL"),
    ],
)
def test_each_quota_stops_a_release_before_anything_is_reserved(
    service, counter, setting
):
    from flask import current_app

    service.repository.get_by_name.return_value = fake_spl()
    original = current_app.config.get(setting)
    current_app.config[setting] = 3
    getattr(service.key_calls, counter).return_value = 3
    try:
        with pytest.raises(RegistryError) as caught:
            service.publish_release("demo_spl", upload(), user())
    finally:
        current_app.config[setting] = original

    assert caught.value.code == "quota_exceeded"
    assert caught.value.status == 429
    assert caught.value.extra["retry_after"] > 0
    service.releases.create.assert_not_called()


def test_being_over_quota_leaves_no_product_line_behind(service):
    """A refused publication must not squat the name it was refused for.

    An earlier draft created the line before counting the quotas, so a caller
    who was over their allowance still walked away holding the name, and having
    spent one of the few product lines they are allowed to own on nothing.
    """
    from flask import current_app

    service.repository.get_by_name.return_value = None
    original = current_app.config.get("SPL_REGISTRY_MAX_RELEASES_TOTAL")
    current_app.config["SPL_REGISTRY_MAX_RELEASES_TOTAL"] = 3
    service.key_calls.count_recent.return_value = 3
    try:
        with pytest.raises(RegistryError) as caught:
            service.publish_release("demo_spl", upload(), user())
    finally:
        current_app.config["SPL_REGISTRY_MAX_RELEASES_TOTAL"] = original

    assert caught.value.code == "quota_exceeded"
    service.repository.create.assert_not_called()


def test_republishing_published_bytes_is_free_of_quota(service):
    """Re-sending what is already published does no work, so it costs nothing.

    It sends nothing to UVLHub and mints nothing, so refusing it for being over
    a ceiling would be charging a caller for a call nobody makes. An earlier
    draft counted the quotas first and did exactly that.
    """
    from flask import current_app

    service.repository.get_by_name.return_value = fake_spl()
    service.releases.get_by_content.return_value = fake_release(
        state=RELEASE_PUBLISHED, doi="10.5072/zenodo.1"
    )
    original = current_app.config.get("SPL_REGISTRY_MAX_RELEASES_TOTAL")
    current_app.config["SPL_REGISTRY_MAX_RELEASES_TOTAL"] = 0
    try:
        result = service.publish_release("demo_spl", upload(), user())
    finally:
        current_app.config["SPL_REGISTRY_MAX_RELEASES_TOTAL"] = original

    assert result["idempotent"] is True
    assert result["doi"] == "10.5072/zenodo.1"


def test_quotas_are_counted_in_sql_not_in_memory(service, monkeypatch):
    """Two releases in a row must ask the database twice.

    A counter held in the process would answer from memory, and with several
    workers each would keep its own, multiplying every allowance below by the
    number of workers.
    """
    service.repository.get_by_name.return_value = fake_spl()
    service.releases.create.return_value = fake_release()
    _stub_publish(monkeypatch)

    service.publish_release("demo_spl", upload(), user())
    service.publish_release("demo_spl", upload(), user())

    assert service.key_calls.count_recent.call_count == 2
    assert service.key_calls.count_recent_for_user.call_count == 2
    assert service.key_calls.count_recent_for_spl.call_count == 2


# ── The ordering: reserve before the irreversible call ───────────────


def test_the_release_row_is_written_before_uvlhub_is_called(service, monkeypatch):
    """The whole design, in one assertion."""
    order = []
    service.repository.get_by_name.return_value = fake_spl()
    service.releases.create.side_effect = lambda **_kw: (
        order.append("reserve"),
        fake_release(),
    )[1]

    def record_upload(*_a, **_kw):
        order.append("uvlhub.upload")
        return {"dataset_id": 42}

    def record_publish(*_a, **_kw):
        order.append("uvlhub.publish")
        return {"doi": "10.5072/zenodo.1", "files": [{"name": "demo_spl.uvl"}]}

    monkeypatch.setattr(uvlhub, "upload", record_upload)
    monkeypatch.setattr(uvlhub, "publish", record_publish)
    monkeypatch.setattr(uvlhub, "fetch_published", lambda *_a, **_kw: b"")

    service.publish_release("demo_spl", upload(), user())

    assert order == ["reserve", "uvlhub.upload", "uvlhub.publish"]


def test_the_dataset_id_is_recorded_before_the_doi_is_minted(service, monkeypatch):
    """A publish that never answers still leaves a thread to pull on."""
    service.repository.get_by_name.return_value = fake_spl()
    service.releases.create.return_value = fake_release()
    seen = []
    monkeypatch.setattr(uvlhub, "upload", lambda *_a, **_kw: {"dataset_id": 42})
    monkeypatch.setattr(
        uvlhub,
        "publish",
        lambda *_a, **_kw: (
            seen.append(_dataset_updates(service)),
            {"doi": "10.5072/zenodo.1", "files": [{"name": "demo_spl.uvl"}]},
        )[1],
    )
    monkeypatch.setattr(uvlhub, "fetch_published", lambda *_a, **_kw: b"")

    service.publish_release("demo_spl", upload(), user())

    assert seen == [[42]]


def test_a_new_version_reserves_the_dataset_id_before_calling(service, monkeypatch):
    """The versioning path has no later moment at which the id is learnt.

    On a first release the id arrives from UVLHub's own upload response and is
    written before the publish call. On a new version there is no such moment:
    the id is already known, from the Spl row. An earlier draft wrote it only on
    the first path, so a new-version call that never reported back left a
    reserved row with nothing in it to look the publication up by, which is the
    exact situation the reserve-first ordering exists to prevent.
    """
    service.repository.get_by_name.return_value = fake_spl(uvlhub_dataset_id=99)
    service.releases.create.return_value = fake_release(version=2)
    monkeypatch.setattr(
        uvlhub, "new_version", _raiser(uvlhub.UvlhubUnavailable("timed out"))
    )

    with pytest.raises(RegistryError) as caught:
        service.publish_release("demo_spl", upload(), user())

    assert caught.value.code == "release_undetermined"
    assert service.releases.create.call_args.kwargs["uvlhub_dataset_id"] == 99


def test_a_first_release_reserves_with_no_dataset_id_because_there_is_none(
    service, monkeypatch
):
    service.repository.get_by_name.return_value = fake_spl(uvlhub_dataset_id=None)
    service.releases.create.return_value = fake_release()
    _stub_publish(monkeypatch)

    service.publish_release("demo_spl", upload(), user())

    assert service.releases.create.call_args.kwargs["uvlhub_dataset_id"] is None


def test_a_refusal_from_uvlhub_settles_the_row_as_failed(service, monkeypatch):
    service.repository.get_by_name.return_value = fake_spl()
    service.releases.create.return_value = fake_release()
    monkeypatch.setattr(
        uvlhub,
        "upload",
        _raiser(uvlhub.UvlhubRejected("UVLHub rejected the upload: broken", 400)),
    )

    with pytest.raises(RegistryError) as caught:
        service.publish_release("demo_spl", upload(), user())

    assert caught.value.code == "uvlhub_rejected"
    assert _settled_state(service) == RELEASE_FAILED


def test_a_publish_that_never_answers_settles_as_undetermined(service, monkeypatch):
    """The case the ordering exists for. Never presented as safe to retry."""
    service.repository.get_by_name.return_value = fake_spl()
    service.releases.create.return_value = fake_release()
    monkeypatch.setattr(uvlhub, "upload", lambda *_a, **_kw: {"dataset_id": 42})
    monkeypatch.setattr(
        uvlhub, "publish", _raiser(uvlhub.UvlhubUnavailable("Could not reach UVLHub"))
    )

    with pytest.raises(RegistryError) as caught:
        service.publish_release("demo_spl", upload(), user())

    assert caught.value.code == "release_undetermined"
    assert caught.value.status == 502
    assert "Do not send it again" in caught.value.message
    assert _settled_state(service) == RELEASE_UNKNOWN


def test_a_success_with_no_doi_in_it_is_undetermined_not_a_success(
    service, monkeypatch
):
    service.repository.get_by_name.return_value = fake_spl()
    service.releases.create.return_value = fake_release()
    monkeypatch.setattr(uvlhub, "upload", lambda *_a, **_kw: {"dataset_id": 42})
    monkeypatch.setattr(uvlhub, "publish", lambda *_a, **_kw: {"files": []})

    with pytest.raises(RegistryError) as caught:
        service.publish_release("demo_spl", upload(), user())

    assert caught.value.code == "release_undetermined"
    assert _settled_state(service) == RELEASE_UNKNOWN


def test_a_missing_key_settles_the_reserved_row_rather_than_leaving_it(
    service, monkeypatch
):
    service.repository.get_by_name.return_value = fake_spl()
    service.releases.create.return_value = fake_release()
    monkeypatch.setattr(
        uvlhub, "upload", _raiser(uvlhub.UvlhubNotConfigured("no credentials"))
    )

    with pytest.raises(RegistryError):
        service.publish_release("demo_spl", upload(), user())

    assert _settled_state(service) == RELEASE_FAILED


# ── Versioning an existing line ──────────────────────────────────────


def test_a_line_with_a_dataset_is_versioned_not_recreated(service, monkeypatch):
    service.repository.get_by_name.return_value = fake_spl(uvlhub_dataset_id=99)
    service.releases.create.return_value = fake_release(version=2)
    seen = {}

    def record(dataset_id, _content, _filename):
        seen["dataset_id"] = dataset_id
        return {"doi": "10.5072/zenodo.2", "files": [{"name": "demo_spl.uvl"}]}

    monkeypatch.setattr(uvlhub, "new_version", record)
    monkeypatch.setattr(uvlhub, "upload", _raiser(AssertionError("must not upload")))
    monkeypatch.setattr(uvlhub, "fetch_published", lambda *_a, **_kw: b"")

    service.publish_release("demo_spl", upload(), user())

    assert seen["dataset_id"] == 99


def test_a_lagging_dataset_id_is_moved_onto_the_newest_version(service, monkeypatch):
    """UVLHub only versions the newest dataset of a lineage.

    A release settled by reconciliation kept the id it was sent with, so the
    row still named a superseded dataset and the next publication was refused.
    """
    service.repository.get_by_name.return_value = fake_spl(
        uvlhub_dataset_id=101, latest_doi="10.5072/zenodo.2"
    )
    service.releases.create.return_value = fake_release(version=3)
    service.releases.list_for_spl.return_value = [
        fake_release(version=2, doi="10.5072/zenodo.2")
    ]
    monkeypatch.setattr(
        uvlhub,
        "versions",
        lambda _id: {"latest": {"dataset_id": 102, "doi": "10.5072/zenodo.2"}},
    )
    seen = {}

    def record(dataset_id, _content, _filename):
        seen["dataset_id"] = dataset_id
        return {"doi": "10.5072/zenodo.3", "files": [{"name": "demo_spl.uvl"}]}

    monkeypatch.setattr(uvlhub, "new_version", record)
    monkeypatch.setattr(uvlhub, "fetch_published", lambda *_a, **_kw: b"")

    service.publish_release("demo_spl", upload(), user())

    assert seen["dataset_id"] == 102
    service.repository.update.assert_any_call(
        service.repository.get_by_name.return_value.id, uvlhub_dataset_id=102
    )


def test_a_newest_version_no_release_holds_is_refused(service, monkeypatch):
    service.repository.get_by_name.return_value = fake_spl(
        uvlhub_dataset_id=101, latest_doi="10.5072/zenodo.2"
    )
    service.releases.create.return_value = fake_release(version=3)
    service.releases.list_for_spl.return_value = []
    monkeypatch.setattr(
        uvlhub,
        "versions",
        lambda _id: {"latest": {"dataset_id": 103, "doi": "10.5072/zenodo.9"}},
    )
    monkeypatch.setattr(
        uvlhub, "new_version", _raiser(AssertionError("must not version"))
    )

    with pytest.raises(RegistryError) as caught:
        service.publish_release("demo_spl", upload(), user())

    assert caught.value.code == "dataset_unresolved"


def test_a_lineage_that_cannot_be_read_mints_nothing(service, monkeypatch):
    service.repository.get_by_name.return_value = fake_spl(uvlhub_dataset_id=101)
    service.releases.create.return_value = fake_release(version=3)
    monkeypatch.setattr(
        uvlhub, "versions", _raiser(uvlhub.UvlhubUnavailable("timed out"))
    )
    monkeypatch.setattr(
        uvlhub, "new_version", _raiser(AssertionError("must not version"))
    )

    with pytest.raises(RegistryError) as caught:
        service.publish_release("demo_spl", upload(), user())

    assert caught.value.code == "uvlhub_unavailable"


def test_the_dataset_id_comes_from_the_row_never_from_the_request(service, monkeypatch):
    """A client supplied dataset id would be a way onto somebody else's model.

    UVLHub's ownership check passes for every dataset the marketplace key owns,
    so the only thing between one developer and another's dataset is that this
    side never reads an id out of the request.
    """
    service.repository.get_by_name.return_value = fake_spl(uvlhub_dataset_id=99)
    service.releases.create.return_value = fake_release(version=2)
    seen = {}
    monkeypatch.setattr(
        uvlhub,
        "new_version",
        lambda dataset_id, *_a: (
            seen.setdefault("id", dataset_id),
            {"doi": "10.5072/zenodo.2", "files": [{"name": "demo_spl.uvl"}]},
        )[1],
    )
    monkeypatch.setattr(uvlhub, "fetch_published", lambda *_a, **_kw: b"")

    files = upload()
    files.add("dataset_id", "1234")
    service.publish_release("demo_spl", files, user())

    assert seen["id"] == 99


# ── Idempotency ──────────────────────────────────────────────────────


def test_republishing_identical_bytes_returns_the_first_doi(service):
    service.repository.get_by_name.return_value = fake_spl()
    service.releases.get_by_content.return_value = fake_release(
        state=RELEASE_PUBLISHED, doi="10.5072/zenodo.1"
    )

    result = service.publish_release("demo_spl", upload(), user())

    assert result["idempotent"] is True
    assert result["doi"] == "10.5072/zenodo.1"
    service.releases.create.assert_not_called()


def test_a_line_is_described_again_without_another_doi(service):
    """The text only changed along with the model, so correcting it cost a
    DOI."""
    spl = fake_spl()
    service.repository.get_by_name.return_value = spl
    service.releases.get_by_content.return_value = fake_release(
        state=RELEASE_PUBLISHED, doi="10.5072/zenodo.1"
    )

    result = service.publish_release(
        "demo_spl", upload(), user(), description="A better text"
    )

    assert result["doi"] == "10.5072/zenodo.1"
    service.repository.update.assert_called_once_with(
        spl.id, description="A better text"
    )
    service.releases.create.assert_not_called()


def test_identical_bytes_already_in_flight_are_refused(service):
    service.repository.get_by_name.return_value = fake_spl()
    service.releases.get_by_content.return_value = fake_release(state=RELEASE_RESERVED)

    with pytest.raises(RegistryError) as caught:
        service.publish_release("demo_spl", upload(), user())

    assert caught.value.code == "release_in_flight"
    assert caught.value.status == 409


def test_identical_bytes_whose_outcome_is_unknown_are_refused(service):
    service.repository.get_by_name.return_value = fake_spl()
    service.releases.get_by_content.return_value = fake_release(
        state=RELEASE_UNKNOWN, version=4
    )

    with pytest.raises(RegistryError) as caught:
        service.publish_release("demo_spl", upload(), user())

    assert caught.value.code == "release_undetermined"
    assert "second permanent DOI" in caught.value.message
    assert caught.value.extra["version"] == 4


def test_identical_bytes_that_failed_may_be_sent_again(service, monkeypatch):
    """A refusal minted nothing, so the same model is free to go again."""
    service.repository.get_by_name.return_value = fake_spl()
    failed = fake_release(state=RELEASE_FAILED, version=2, attempts=1)
    service.releases.get_by_content.return_value = failed
    service.releases.next_version.return_value = 5
    service.releases.update.return_value = failed
    _stub_publish(monkeypatch)

    service.publish_release("demo_spl", upload(), user())

    rearm = service.releases.update.call_args_list[0].kwargs
    assert rearm["state"] == RELEASE_RESERVED
    assert rearm["attempts"] == 2
    # A fresh version, so releases stay in publication order.
    assert rearm["version"] == 5
    service.releases.create.assert_not_called()


# ── Verification ─────────────────────────────────────────────────────


def test_matching_published_bytes_are_recorded_as_verified(service, monkeypatch):
    service.repository.get_by_name.return_value = fake_spl()
    published = fake_release(doi="10.5072/zenodo.1", state=RELEASE_PUBLISHED)
    service.releases.create.return_value = published
    service.releases.update.return_value = published
    _stub_publish(monkeypatch, served=VALID_UVL.encode("utf-8"))

    service.publish_release("demo_spl", upload(), user())

    assert _verifications(service) == [VERIFICATION_MATCH]


def test_different_published_bytes_are_recorded_as_a_mismatch(service, monkeypatch):
    service.repository.get_by_name.return_value = fake_spl()
    published = fake_release(doi="10.5072/zenodo.1", state=RELEASE_PUBLISHED)
    service.releases.create.return_value = published
    service.releases.update.return_value = published
    _stub_publish(monkeypatch, served=b"something else entirely")

    result = service.publish_release("demo_spl", upload(), user())

    assert _verifications(service) == [VERIFICATION_MISMATCH]
    # The DOI is real and stays recorded: a mismatch does not undo it.
    assert result["doi"] == "10.5072/zenodo.1"


def test_a_failed_verification_download_says_unknown_not_mismatch(service, monkeypatch):
    service.repository.get_by_name.return_value = fake_spl()
    published = fake_release(doi="10.5072/zenodo.1", state=RELEASE_PUBLISHED)
    service.releases.create.return_value = published
    service.releases.update.return_value = published
    _stub_publish(monkeypatch)
    monkeypatch.setattr(
        uvlhub, "fetch_published", _raiser(uvlhub.UvlhubUnavailable("404"))
    )

    service.publish_release("demo_spl", upload(), user())

    assert _verifications(service) == [VERIFICATION_UNKNOWN]


def test_verification_switched_off_says_not_checked_rather_than_unknown(
    service, monkeypatch
):
    """Two different things, and only one of them happened.

    'Unknown' means a check ran and came back inconclusive. With verification
    switched off no check ran at all, and the state that reads 'Not checked' is
    pending. An earlier draft wrote unknown, which claimed a download that
    never happened.
    """
    from flask import current_app

    service.repository.get_by_name.return_value = fake_spl()
    published = fake_release(doi="10.5072/zenodo.1", state=RELEASE_PUBLISHED)
    service.releases.create.return_value = published
    service.releases.update.return_value = published
    _stub_publish(monkeypatch)
    monkeypatch.setattr(
        uvlhub, "fetch_published", _raiser(AssertionError("must not download"))
    )

    current_app.config["SPL_REGISTRY_VERIFY_PUBLISHED"] = False
    try:
        service.publish_release("demo_spl", upload(), user())
    finally:
        current_app.config["SPL_REGISTRY_VERIFY_PUBLISHED"] = True

    assert _verifications(service) == []


# ── Settling an undetermined release by hand ─────────────────────────


def test_a_published_release_cannot_be_resettled(service):
    """The one destructive operation, refused.

    Settling writes a DOI onto a release. Pointed at a release that already
    carries one, it would overwrite a permanent public record from a typed
    argument, in a feature whose every other write is an append.
    """
    with pytest.raises(RegistryError) as caught:
        service.settle_manually(
            fake_release(state=RELEASE_PUBLISHED, doi="10.5072/zenodo.1"),
            doi="10.5072/zenodo.9",
        )

    assert caught.value.code == "already_settled"
    assert caught.value.status == 409
    service.releases.update.assert_not_called()


def test_an_undetermined_release_settles_with_the_doi_that_was_found(service):
    service.repository.get_by_id.return_value = fake_spl()

    service.settle_manually(
        fake_release(state=RELEASE_UNKNOWN, version=3), doi="10.5072/zenodo.7"
    )

    settled = service.releases.update.call_args.kwargs
    assert settled["state"] == RELEASE_PUBLISHED
    assert settled["doi"] == "10.5072/zenodo.7"


def test_settling_with_no_doi_frees_the_bytes_to_be_sent_again(service):
    """Nothing was minted, so the release becomes the one retryable state."""
    service.settle_manually(fake_release(state=RELEASE_UNKNOWN, version=3))

    assert service.releases.update.call_args.kwargs["state"] == RELEASE_FAILED


# ── Authorship ───────────────────────────────────────────────────────


def test_the_author_comes_from_the_publishers_profile(service, monkeypatch):
    """The real profile API, not an invented one.

    splent-io/splent_feature_profile v1.5.7 registers UserProfileService and
    exposes get_by_user_id(user_id), over a UserProfile carrying user_id, name
    and surname. An earlier draft of this feature called display_name() and
    to_author(), neither of which exists, so every call threw, every throw was
    swallowed by the surrounding except, and the author silently came out as
    the marketplace no matter whose profile it was.
    """
    _stub_profile(monkeypatch, _profile("Ada", "Lovelace"))

    assert service.author_for(user()) == {"name": "Ada Lovelace"}


def test_the_author_carries_a_name_and_nothing_else(service, monkeypatch):
    """A SPLENT profile holds a name and a surname. There is no more to send.

    Affiliation and ORCID were in the draft's author dictionary and are in no
    SPLENT profile. Sending empty ones is noise; filling them in from anywhere
    would be inventing facts onto a permanent record.
    """
    _stub_profile(monkeypatch, _profile("Ada", "Lovelace"))

    assert set(service.author_for(user())) == {"name"}


def test_half_a_profile_still_credits_the_person(service, monkeypatch):
    """A surname nobody filled in is not a reason to drop the name."""
    _stub_profile(monkeypatch, _profile("Ada", ""))

    assert service.author_for(user()) == {"name": "Ada"}


def test_an_empty_profile_credits_the_marketplace(service, monkeypatch):
    _stub_profile(monkeypatch, _profile("", ""))

    assert service.author_for(user()) == {"name": DEFAULT_AUTHOR}


def test_a_user_with_no_profile_row_credits_the_marketplace(service, monkeypatch):
    """Profiles are installed but this developer never filled the form in."""
    _stub_profile(monkeypatch, None)

    assert service.author_for(user())["name"] == DEFAULT_AUTHOR


def test_a_product_without_the_profile_feature_still_publishes(service, monkeypatch):
    """spl_registry does not require profile, so an absent one is not an error."""
    monkeypatch.setattr(
        SplRegistryService, "_profile_service", staticmethod(lambda: None)
    )

    assert service.author_for(user())["name"] == DEFAULT_AUTHOR


def test_the_author_is_never_the_email_address(service, monkeypatch):
    """An address on a permanent public record is a leak, not attribution."""
    _stub_profile(monkeypatch, None)

    author = service.author_for(user(email="secret.person@example.com"))

    assert "@" not in author["name"]
    assert author["name"] == DEFAULT_AUTHOR


def test_the_author_sent_to_uvlhub_is_the_resolved_one(service, monkeypatch):
    _stub_profile(monkeypatch, _profile("Grace", "Hopper"))
    service.repository.get_by_name.return_value = fake_spl()
    service.releases.create.return_value = fake_release()
    seen = {}

    def record(_content, _filename, _title, _description, authors):
        seen["authors"] = authors
        return {"dataset_id": 42}

    monkeypatch.setattr(uvlhub, "upload", record)
    monkeypatch.setattr(
        uvlhub,
        "publish",
        lambda *_a: {"doi": "10.5072/zenodo.1", "files": [{"name": "demo_spl.uvl"}]},
    )
    monkeypatch.setattr(uvlhub, "fetch_published", lambda *_a, **_kw: b"")

    service.publish_release("demo_spl", upload(), user())

    assert seen["authors"] == [{"name": "Grace Hopper"}]


def test_a_broken_profile_service_does_not_stop_a_release(service, monkeypatch):
    broken = MagicMock()
    broken.get_by_user_id.side_effect = RuntimeError(
        "the profile feature is having a day"
    )
    monkeypatch.setattr(
        SplRegistryService, "_profile_service", staticmethod(lambda: broken)
    )

    assert service.author_for(user())["name"] == DEFAULT_AUTHOR


# ── The public label of a person ─────────────────────────────────────


def test_a_publisher_is_named_by_their_profile(service, monkeypatch):
    _stub_profile(monkeypatch, _profile("Ada", "Lovelace"))

    assert service.publisher_label(user()) == "Ada Lovelace"


def test_a_publisher_without_a_profile_is_named_by_their_local_part(
    service, monkeypatch
):
    """The listing of a published line is public, so the address never is."""
    _stub_profile(monkeypatch, None)

    label = service.publisher_label(user(email="secret.person@example.com"))

    assert label == "secret.person"
    assert "@" not in label


def test_nobody_is_labelled_as_nothing(service):
    assert service.publisher_label(None) == ""


# ── Helpers ──────────────────────────────────────────────────────────


def _raiser(exc):
    def raise_it(*_args, **_kwargs):
        raise exc

    return raise_it


def _stub_publish(monkeypatch, served=b""):
    monkeypatch.setattr(uvlhub, "upload", lambda *_a, **_kw: {"dataset_id": 42})
    monkeypatch.setattr(
        uvlhub,
        "publish",
        lambda *_a, **_kw: {
            "doi": "10.5072/zenodo.1",
            "dataset_id": 42,
            "files": [{"name": "demo_spl.uvl", "raw_url": "https://x/raw"}],
        },
    )
    monkeypatch.setattr(
        uvlhub,
        "new_version",
        lambda *_a, **_kw: {
            "doi": "10.5072/zenodo.2",
            "dataset_id": 42,
            "files": [{"name": "demo_spl.uvl", "raw_url": "https://x/raw"}],
        },
    )
    monkeypatch.setattr(uvlhub, "fetch_published", lambda *_a, **_kw: served)


def _profile(name, surname):
    """A stand in for splent_feature_profile's UserProfile.

    That model carries user_id, name and surname, and nothing else about a
    person. SimpleNamespace rather than MagicMock on purpose: a MagicMock
    answers every attribute, so it would pass whatever the code asked it for
    and hide exactly the kind of mistake this file exists to catch.
    """
    return SimpleNamespace(user_id=7, name=name, surname=surname)


def _stub_profile(monkeypatch, profile):
    """Stand in for UserProfileService, whose reader is get_by_user_id."""
    resolved = MagicMock()
    resolved.get_by_user_id.return_value = profile
    monkeypatch.setattr(
        SplRegistryService, "_profile_service", staticmethod(lambda: resolved)
    )


def _dataset_updates(service):
    return [
        call.kwargs["uvlhub_dataset_id"]
        for call in service.releases.update.call_args_list
        if call.kwargs.get("uvlhub_dataset_id") is not None
    ]


def _settled_state(service):
    states = [
        call.kwargs.get("state")
        for call in service.releases.update.call_args_list
        if call.kwargs.get("state")
    ]
    return states[-1] if states else None


def _verifications(service):
    """Verification values written by the verify step, not by a settle."""
    return [
        call.kwargs["verification"]
        for call in service.releases.update.call_args_list
        if "verification" in call.kwargs and "state" not in call.kwargs
    ]


# ── The arming switch ────────────────────────────────────────────────


def _resolved():
    """This feature's settings as the framework resolves them at boot, from
    the defaults and the environment."""
    import tomllib
    from pathlib import Path

    from flask import Flask
    from splent_framework.params import runtime
    from splent_framework.params.schema import read_pyproject

    from splent_io.splent_feature_spl_registry.config import inject_config

    root = Path(__file__).resolve().parents[5]
    declared = read_pyproject(
        "splent_feature_spl_registry",
        tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8")),
    )
    app = Flask(__name__)
    registry = runtime.ParamRegistry()
    registry.add(declared)
    app.extensions[runtime.PARAMS_KEY] = registry
    inject_config(app)
    runtime.resolve_feature(app, "splent_io.splent_feature_spl_registry")
    return app.config


def test_publishing_is_off_unless_something_arms_it(monkeypatch):
    """The relay defaults to disarmed, and that is the whole point.

    It used to default to on, so a development marketplace was armed against
    production the moment anything put a key in the environment, and the
    framework's load_dotenv() at import is enough to do that from the workspace
    .env even when the container itself carries no key. Combined with a public
    token endpoint, seeded credentials and auto-claiming of any free name, that
    is anyone who can reach the dev app minting permanent DOIs on the owner's
    account.
    """
    monkeypatch.delenv("SPL_REGISTRY_PUBLISHING_ENABLED", raising=False)

    assert _resolved()["SPL_REGISTRY_PUBLISHING_ENABLED"] is False


@pytest.mark.parametrize("value", ["true", "1", "yes", "on"])
def test_the_switch_arms_the_relay_when_it_is_set(monkeypatch, value):
    monkeypatch.setenv("SPL_REGISTRY_PUBLISHING_ENABLED", value)

    assert _resolved()["SPL_REGISTRY_PUBLISHING_ENABLED"] is True


def test_a_switch_set_to_a_word_it_does_not_know_stops_the_start(monkeypatch):
    """Before, anything but a yes left the relay off without a word; now
    the start says which key holds what."""
    from splent_framework.params.schema import ParamError

    monkeypatch.setenv("SPL_REGISTRY_PUBLISHING_ENABLED", "armed")

    with pytest.raises(ParamError, match="SPL_REGISTRY_PUBLISHING_ENABLED"):
        _resolved()


def test_the_switch_is_declared_in_the_feature_contract():
    """A kill switch nothing can see is a kill switch nobody uses.

    The framework reads it for the schema, which `splent feature:contract`
    does not scan, so `splent feature:env` would never put it in a generated
    .env and nobody reading the contract would know it exists.
    """
    import tomllib
    from pathlib import Path

    root = Path(__file__).resolve().parents[5]
    contract = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    env_vars = contract["tool"]["splent"]["contract"]["requires"]["env_vars"]

    assert "SPL_REGISTRY_PUBLISHING_ENABLED" in env_vars
    assert "UVLHUB_API_KEY" in env_vars


def test_a_disarmed_marketplace_refuses_before_anything_else(service):
    """Off, publishing answers 503 and every read path stays up."""
    from flask import current_app

    current_app.config["SPL_REGISTRY_PUBLISHING_ENABLED"] = False
    try:
        with pytest.raises(RegistryError) as caught:
            service.publish_release("demo_spl", upload(), user())
    finally:
        current_app.config["SPL_REGISTRY_PUBLISHING_ENABLED"] = True

    assert caught.value.code == "publishing_disabled"
    assert caught.value.status == 503
    service.releases.create.assert_not_called()
