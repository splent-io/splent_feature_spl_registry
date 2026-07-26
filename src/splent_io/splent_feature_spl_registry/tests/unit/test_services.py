"""The registry service, with the repositories and the relay mocked out.

The tests that matter most in this file are the ordering ones: that the release
row exists before UVLHub is called, and that a call which never reports back
settles as undetermined rather than as a failure the developer would be invited
to retry.
"""

import io
from unittest.mock import MagicMock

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
def service(test_app):
    """A service whose two repositories are mocks, inside an app context.

    The app is there only so app.config and the service locator resolve. Not a
    single query or request leaves this test.
    """
    with test_app.app_context():
        instance = SplRegistryService()
        instance.repository = MagicMock()
        instance.releases = MagicMock()
        instance.releases.next_version.return_value = 1
        instance.releases.get_by_content.return_value = None
        instance.releases.count_recent.return_value = 0
        instance.releases.count_recent_for_user.return_value = 0
        instance.releases.count_recent_for_spl.return_value = 0
        instance.repository.count_for_owner.return_value = 0
        yield instance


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

    service.repository.list_all.return_value = []
    current_app.config["SPL_REGISTRY_PUBLISHING_ENABLED"] = False
    try:
        assert service.index_payload() == {"total": 0, "spls": []}
    finally:
        current_app.config["SPL_REGISTRY_PUBLISHING_ENABLED"] = True


def test_a_marketplace_with_no_key_cannot_publish(service, monkeypatch):
    monkeypatch.delenv("UVLHUB_API_KEY", raising=False)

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
    """The lines imported from splent_catalog arrive without an owner."""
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
        current_app.config["SPL_REGISTRY_MAX_SPLS_PER_USER"] = 5

    assert caught.value.code == "quota_exceeded"
    service.repository.create.assert_not_called()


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
    getattr(service.releases, counter).return_value = 3
    try:
        with pytest.raises(RegistryError) as caught:
            service.publish_release("demo_spl", upload(), user())
    finally:
        current_app.config[setting] = original

    assert caught.value.code == "quota_exceeded"
    assert caught.value.status == 429
    assert caught.value.extra["retry_after"] > 0
    service.releases.create.assert_not_called()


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

    assert service.releases.count_recent.call_count == 2
    assert service.releases.count_recent_for_user.call_count == 2
    assert service.releases.count_recent_for_spl.call_count == 2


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
    assert "Do NOT send it again" in caught.value.message
    assert _settled_state(service) == RELEASE_UNKNOWN


def test_a_success_with_no_doi_in_it_is_undetermined_not_a_success(service, monkeypatch):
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


# ── Authorship ───────────────────────────────────────────────────────


def test_the_author_comes_from_the_publishers_profile(service, monkeypatch):
    profile = MagicMock()
    profile.to_author.return_value = {
        "name": "Ada Lovelace",
        "affiliation": "Analytical Engine",
        "orcid": "0000-0002-1825-0097",
    }
    _stub_profile(monkeypatch, profile)

    assert service.author_for(user()) == {
        "name": "Ada Lovelace",
        "affiliation": "Analytical Engine",
        "orcid": "0000-0002-1825-0097",
    }


def test_an_empty_profile_credits_the_marketplace(service, monkeypatch):
    profile = MagicMock()
    profile.to_author.return_value = {"name": "", "affiliation": "", "orcid": ""}
    _stub_profile(monkeypatch, profile)

    assert service.author_for(user()) == {
        "name": DEFAULT_AUTHOR,
        "affiliation": "",
        "orcid": "",
    }


def test_a_missing_profile_credits_the_marketplace(service, monkeypatch):
    _stub_profile(monkeypatch, None)

    assert service.author_for(user())["name"] == DEFAULT_AUTHOR


def test_the_author_is_never_the_email_address(service, monkeypatch):
    """An address on a permanent public record is a leak, not attribution."""
    _stub_profile(monkeypatch, None)

    author = service.author_for(user(email="secret.person@example.com"))

    assert "@" not in author["name"]
    assert author["name"] == DEFAULT_AUTHOR


def test_the_author_sent_to_uvlhub_is_the_resolved_one(service, monkeypatch):
    profile = MagicMock()
    profile.to_author.return_value = {
        "name": "Grace Hopper",
        "affiliation": "Yale",
        "orcid": "",
    }
    _stub_profile(monkeypatch, profile)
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

    assert seen["authors"] == [
        {"name": "Grace Hopper", "affiliation": "Yale", "orcid": ""}
    ]


def test_a_broken_profile_service_does_not_stop_a_release(service, monkeypatch):
    broken = MagicMock()
    broken.get.side_effect = RuntimeError("the profile feature is having a day")
    monkeypatch.setattr(
        SplRegistryService, "_profile_service", staticmethod(lambda: broken)
    )

    assert service.author_for(user())["name"] == DEFAULT_AUTHOR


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


def _stub_profile(monkeypatch, profile):
    resolved = MagicMock()
    resolved.get.return_value = profile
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
