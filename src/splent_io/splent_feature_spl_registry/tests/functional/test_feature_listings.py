"""Listing a feature repository with a splent token, and reading the listings.

The index builder reads GET /api/v1/features with no account, and
``splent feature:release`` posts to it with the token from ``splent login``.
"""

from splent_io.splent_feature_spl_registry.models import FeatureListing
from splent_framework.db import db

FEATURES_URL = "/api/v1/features"
REPOSITORY = "git.splent.io/acme/splent_feature_notes"


def auth(token):
    return {"Authorization": f"Bearer {token}"}


def post_listing(client, token, repository=REPOSITORY):
    return client.post(
        FEATURES_URL, headers=auth(token), json={"repository": repository}
    )


def test_an_empty_list_needs_no_account(test_client):
    response = test_client.get(FEATURES_URL)

    assert response.status_code == 200
    assert response.get_json() == {"total": 0, "repositories": []}


def test_a_new_listing_is_created_and_then_read(test_client, owner_token):
    response = post_listing(test_client, owner_token)

    assert response.status_code == 201
    assert response.get_json()["repository"] == REPOSITORY
    body = test_client.get(FEATURES_URL).get_json()
    assert [r["repository"] for r in body["repositories"]] == [REPOSITORY]


def test_listing_twice_is_not_an_error(test_client, owner_token, stranger_token):
    post_listing(test_client, owner_token)

    again = post_listing(test_client, owner_token)
    by_someone_else = post_listing(
        test_client,
        stranger_token,
        "https://Git.Splent.io/acme/splent_feature_notes.git",
    )

    assert again.status_code == 200
    assert by_someone_else.status_code == 200
    with test_client.application.app_context():
        rows = db.session.query(FeatureListing).all()
        assert len(rows) == 1
        assert rows[0].listed_by.email == "owner@example.com"


def test_listing_needs_a_token(test_client):
    response = test_client.post(FEATURES_URL, json={"repository": REPOSITORY})

    assert response.status_code == 401


def test_listing_needs_the_publishing_scope(test_client, read_only_token):
    response = post_listing(test_client, read_only_token)

    assert response.status_code == 403


def test_a_reference_that_is_not_a_feature_is_refused(test_client, owner_token):
    response = post_listing(test_client, owner_token, "git.splent.io/acme/notes")

    assert response.status_code == 400
    assert response.get_json()["code"] == "invalid_repository"


def test_a_body_without_a_repository_is_refused(test_client, owner_token):
    response = test_client.post(FEATURES_URL, headers=auth(owner_token), data="x")

    assert response.status_code == 400


def test_a_withdrawn_listing_is_hidden_and_not_brought_back(test_client, owner_token):
    post_listing(test_client, owner_token)
    with test_client.application.app_context():
        db.session.query(FeatureListing).update({"listed": False})
        db.session.commit()

    response = post_listing(test_client, owner_token)

    assert response.status_code == 403
    assert response.get_json()["code"] == "listing_withdrawn"
    assert test_client.get(FEATURES_URL).get_json()["total"] == 0


def test_a_developer_can_list_only_so_many(test_client, owner_token):
    test_client.application.config["SPL_REGISTRY_MAX_FEATURES_PER_USER"] = 2
    try:
        first = post_listing(
            test_client, owner_token, "git.splent.io/acme/splent_feature_a"
        )
        second = post_listing(
            test_client, owner_token, "git.splent.io/acme/splent_feature_b"
        )
        third = post_listing(
            test_client, owner_token, "git.splent.io/acme/splent_feature_c"
        )
        already = post_listing(
            test_client, owner_token, "git.splent.io/acme/splent_feature_a"
        )
    finally:
        test_client.application.config["SPL_REGISTRY_MAX_FEATURES_PER_USER"] = 50

    assert (first.status_code, second.status_code) == (201, 201)
    assert third.status_code == 429
    assert third.get_json()["code"] == "quota_exceeded"
    assert already.status_code == 200
