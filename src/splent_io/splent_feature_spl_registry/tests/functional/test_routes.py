"""The registry over HTTP, end to end.

Three JSON endpoints and one page. What this level is for is the things only a
real request can show: which status code comes back, what the body says, that
the read path needs no account and the write path needs a token with a scope,
and that a refusal about a withdrawn line is byte for byte the refusal about a
name nobody registered.
"""

import io

from flask import url_for

from splent_io.splent_feature_spl_registry.models import (
    RELEASE_PUBLISHED,
    SPL_BLOCKED,
    Spl,
    SplRelease,
)
from splent_framework.db import db

SPLS_URL = "/api/v1/spls"
PAGE_URL = "/spls"


def releases_url(name="demo_spl"):
    return f"{SPLS_URL}/{name}/releases"


def auth(token):
    return {"Authorization": f"Bearer {token}"}


def uvl_part(content, filename="demo_spl.uvl", field="file"):
    if isinstance(content, str):
        content = content.encode("utf-8")
    return {field: (io.BytesIO(content), filename)}


def post_release(client, token, content, name="demo_spl", headers=None, **extra):
    data = uvl_part(content)
    data.update(extra)
    return client.post(
        releases_url(name),
        headers={**auth(token), **(headers or {})},
        data=data,
        content_type="multipart/form-data",
    )


ASYNC = {"Prefer": "respond-async"}


# =====================================================================
# GET /api/v1/spls
# =====================================================================


def test_the_index_needs_no_account(test_client, make_spl):
    """The splent CLI and the index builder read this and have no account."""
    make_spl(name="demo_spl", description="A line", latest_doi="10.5281/zenodo.1")

    response = test_client.get(SPLS_URL)

    assert response.status_code == 200
    assert response.get_json()["total"] == 1


def test_the_index_carries_everything_a_metadata_toml_carried(test_client, make_spl):
    make_spl(
        name="demo_spl",
        description="Websites assembled from real content features",
        uvl_mirror="uvlhub.io",
        latest_doi="10.5281/zenodo.21610307",
        latest_file="demo_spl.uvl",
    )

    body = test_client.get(SPLS_URL).get_json()

    assert body["spls"][0]["name"] == "demo_spl"
    assert body["spls"][0]["description"].startswith("Websites assembled")
    assert body["spls"][0]["uvl"] == {
        "mirror": "uvlhub.io",
        "doi": "10.5281/zenodo.21610307",
        "file": "demo_spl.uvl",
    }


def test_the_index_leaves_out_a_withdrawn_line(test_client, make_spl):
    make_spl(name="public_spl", listed=True)
    make_spl(name="withdrawn_spl", listed=False)

    body = test_client.get(SPLS_URL).get_json()

    assert [spl["name"] for spl in body["spls"]] == ["public_spl"]


def test_an_empty_registry_is_an_empty_index_not_an_error(test_client):
    response = test_client.get(SPLS_URL)

    assert response.status_code == 200
    assert response.get_json() == {"total": 0, "spls": []}


# =====================================================================
# GET /api/v1/spls/<name>
# =====================================================================


def test_one_line_is_served_with_its_release_history(test_client, make_spl, owner):
    spl = make_spl(name="demo_spl", owner_id=owner.id, latest_doi="10.5281/zenodo.1")
    with test_client.application.app_context():
        db.session.add(
            SplRelease(
                spl_id=spl.id,
                version=1,
                content_sha256="a" * 64,
                doi="10.5281/zenodo.1",
                state=RELEASE_PUBLISHED,
                published_by_id=owner.id,
            )
        )
        db.session.commit()

    body = test_client.get(f"{SPLS_URL}/demo_spl").get_json()

    assert body["name"] == "demo_spl"
    assert len(body["releases"]) == 1
    assert body["releases"][0]["doi"] == "10.5281/zenodo.1"


def test_a_line_nobody_registered_is_a_404(test_client):
    response = test_client.get(f"{SPLS_URL}/no_such_spl")

    assert response.status_code == 404
    assert response.get_json()["code"] == "unknown_spl"


def test_a_withdrawn_line_is_a_404_too(test_client, make_spl):
    make_spl(name="demo_spl", listed=False)

    response = test_client.get(f"{SPLS_URL}/demo_spl")

    assert response.status_code == 404
    assert response.get_json()["code"] == "unknown_spl"


def test_a_publisher_is_named_without_their_address(test_client, make_spl, owner):
    """A published line is public, and so is everything on its page."""
    make_spl(name="demo_spl", owner_id=owner.id)

    body = test_client.get(f"{SPLS_URL}/demo_spl").get_json()

    assert body["owner"] == "owner"
    assert "@" not in body["owner"]


# =====================================================================
# POST /api/v1/spls/<name>/releases — authentication
# =====================================================================


def test_publishing_without_a_token_is_refused(test_client, valid_uvl):
    response = test_client.post(
        releases_url(), data=uvl_part(valid_uvl), content_type="multipart/form-data"
    )

    assert response.status_code == 401


def test_publishing_with_a_token_nobody_minted_is_refused(test_client, valid_uvl):
    response = post_release(test_client, "splent_deadbeef", valid_uvl)

    assert response.status_code == 403


def test_a_token_without_the_write_scope_cannot_publish(
    test_client, read_only_token, valid_uvl
):
    """read_spl reads. Publishing is the only thing that spends the key."""
    response = post_release(test_client, read_only_token, valid_uvl)

    assert response.status_code == 403
    with test_client.application.app_context():
        assert db.session.query(Spl).count() == 0


def test_an_account_waiting_for_activation_cannot_publish(
    test_client, pending_token, valid_uvl
):
    """Signing up is not the same as being let in.

    Accounts made through /signup/ start inactive, and the refusal has to say
    so, or the developer spends the afternoon regenerating a token that was
    never the problem.
    """
    response = post_release(test_client, pending_token, valid_uvl)

    assert response.status_code == 403
    assert "not active" in response.get_json()["error"]


# =====================================================================
# POST /api/v1/spls/<name>/releases — publishing
# =====================================================================


def test_a_first_publication_answers_201_with_the_doi(
    test_client, owner_token, valid_uvl, uvlhub_accepts
):
    response = post_release(test_client, owner_token, valid_uvl)

    assert response.status_code == 201
    body = response.get_json()
    assert body["doi"] == "10.5072/zenodo.1"
    assert body["version"] == 1
    assert body["idempotent"] is False
    assert body["uvl"]["file"] == "demo_spl.uvl"


def test_the_same_model_again_answers_200_and_the_same_doi(
    test_client, owner_token, valid_uvl, uvlhub_accepts
):
    """200 rather than 201, because nothing was created the second time."""
    first = post_release(test_client, owner_token, valid_uvl)
    again = post_release(test_client, owner_token, valid_uvl)

    assert first.status_code == 201
    assert again.status_code == 200
    assert again.get_json()["idempotent"] is True
    assert again.get_json()["doi"] == first.get_json()["doi"]
    assert len(uvlhub_accepts["publishes"]) == 1


def test_a_description_sent_with_the_release_reaches_the_index(
    test_client, owner_token, valid_uvl, uvlhub_accepts
):
    post_release(
        test_client, owner_token, valid_uvl, description="A line for the tests"
    )

    body = test_client.get(f"{SPLS_URL}/demo_spl").get_json()
    assert body["description"] == "A line for the tests"


def test_a_dataset_id_in_the_request_is_ignored(
    test_client, owner_token, valid_uvl, uvlhub_accepts, make_spl, owner
):
    """The one field that must never be honoured.

    UVLHub's ownership check passes for every dataset the marketplace key owns,
    so an id read out of the request would be a way onto somebody else's model.
    """
    make_spl(name="demo_spl", owner_id=owner.id, uvlhub_dataset_id=7)

    post_release(test_client, owner_token, valid_uvl, dataset_id="999")

    assert uvlhub_accepts["new_versions"][0]["dataset_id"] == 7


# =====================================================================
# Prefer: respond-async, and following the release
# =====================================================================


def test_a_client_that_prefers_async_gets_202_and_where_to_follow_it(
    test_client, owner_token, valid_uvl, uvlhub_accepts, background_jobs
):
    response = post_release(test_client, owner_token, valid_uvl, headers=ASYNC)

    assert response.status_code == 202
    body = response.get_json()
    assert body["accepted"] is True
    assert body["state"] == "reserved"
    assert body["status_url"] == f"{releases_url()}/1"
    assert response.headers["Location"] == body["status_url"]
    assert response.headers["Preference-Applied"] == "respond-async"
    assert uvlhub_accepts["uploads"] == []


def test_following_the_release_shows_how_it_ended(
    test_client, owner_token, valid_uvl, uvlhub_accepts, background_jobs
):
    post_release(test_client, owner_token, valid_uvl, headers=ASYNC)
    before = test_client.get(f"{releases_url()}/1", headers=auth(owner_token))
    with test_client.application.app_context():
        background_jobs.run_all()
    after = test_client.get(f"{releases_url()}/1", headers=auth(owner_token))

    assert before.status_code == 200
    assert before.get_json()["state"] == "reserved"
    assert after.get_json()["state"] == "published"
    assert after.get_json()["doi"] == "10.5072/zenodo.1"
    assert after.get_json()["uvl"]["file"] == "demo_spl.uvl"


def test_a_client_that_does_not_ask_gets_the_answer_it_always_got(
    test_client, owner_token, valid_uvl, uvlhub_accepts, background_jobs
):
    response = post_release(test_client, owner_token, valid_uvl)

    assert response.status_code == 201
    assert response.get_json()["doi"] == "10.5072/zenodo.1"
    assert background_jobs.pending == []


def test_following_a_release_needs_a_token(test_client, make_spl, owner):
    make_spl(name="demo_spl", owner_id=owner.id)

    response = test_client.get(f"{releases_url()}/1")

    assert response.status_code == 401


def test_another_developer_cannot_follow_the_release(
    test_client, owner_token, stranger_token, valid_uvl, uvlhub_accepts
):
    post_release(test_client, owner_token, valid_uvl, headers=ASYNC)

    response = test_client.get(f"{releases_url()}/1", headers=auth(stranger_token))

    assert response.status_code == 403


def test_a_release_that_does_not_exist_answers_404(
    test_client, owner_token, make_spl, owner
):
    make_spl(name="demo_spl", owner_id=owner.id)

    response = test_client.get(f"{releases_url()}/9", headers=auth(owner_token))

    assert response.status_code == 404
    assert response.get_json()["code"] == "unknown_release"


# =====================================================================
# POST — 403 when the line is listed, 404 when it is not
# =====================================================================


def test_another_developers_listed_line_answers_403(
    test_client, stranger_token, valid_uvl, make_spl, owner
):
    """Free to admit: anyone can read this name in GET /api/v1/spls."""
    make_spl(name="demo_spl", owner_id=owner.id, listed=True)

    response = post_release(test_client, stranger_token, valid_uvl)

    assert response.status_code == 403
    assert response.get_json()["code"] == "not_owner"


def test_another_developers_withdrawn_line_answers_404(
    test_client, stranger_token, valid_uvl, make_spl, owner
):
    make_spl(name="demo_spl", owner_id=owner.id, listed=False)

    response = post_release(test_client, stranger_token, valid_uvl)

    assert response.status_code == 404
    assert response.get_json()["code"] == "unknown_spl"


def test_the_withdrawn_answer_is_the_registrys_own_no_such_line_answer(
    test_client, stranger_token, valid_uvl, make_spl, owner
):
    """The endpoint must not be an oracle for the names the index hides.

    Writing to a withdrawn line answers exactly what reading a name the
    registry will not talk about answers, down to the code and the wording. A
    difference in either would hand back the one bit the 404 exists to
    withhold, which is that the name is taken.

    A name the registry has genuinely never seen answers 201 and gets claimed,
    which is a different answer and therefore a distinguisher. It is bounded to
    the caller's ceiling on product lines and costs a permanent, publicly
    listed line with their name on it every time, and once that ceiling is
    reached the two answers converge: see
    ``test_probing_at_the_ceiling_cannot_tell_a_withdrawn_name_from_a_free_one``.
    """
    make_spl(name="demo_spl", owner_id=owner.id, listed=False)

    written = post_release(test_client, stranger_token, valid_uvl)
    read = test_client.get(f"{SPLS_URL}/no_such_spl")

    assert written.status_code == read.status_code == 404
    assert written.get_json()["code"] == read.get_json()["code"] == "unknown_spl"
    assert (
        written.get_json()["error"].replace("demo_spl", "no_such_spl")
        == (read.get_json()["error"])
    )


def test_probing_at_the_ceiling_cannot_tell_a_withdrawn_name_from_a_free_one(
    test_client, stranger_token, valid_uvl, make_spl, owner, stranger
):
    """The cheap version of the oracle, which used to work for ever.

    Claim as many lines as the ceiling allows and the write path stops being
    able to create anything. From then on every FREE name answered 429 from the
    claim quota and every WITHDRAWN name answered 404 from the ownership check,
    which ran before a single quota was counted. That is unlimited, side effect
    free enumeration of exactly the names the public index is hiding.

    A withdrawn line is now measured against the same ceilings a free name is,
    in the same order, before it is refused. At the ceiling both answers are
    the same bytes.
    """
    make_spl(name="withdrawn_spl", owner_id=owner.id, listed=False)
    make_spl(name="held_spl", owner_id=stranger.id, listed=True)
    test_client.application.config["SPL_REGISTRY_MAX_SPLS_PER_USER"] = 1
    try:
        on_free = post_release(
            test_client,
            stranger_token,
            valid_uvl.replace("demo_spl", "free_spl"),
            name="free_spl",
        )
        on_withdrawn = post_release(
            test_client,
            stranger_token,
            valid_uvl.replace("demo_spl", "withdrawn_spl"),
            name="withdrawn_spl",
        )
    finally:
        test_client.application.config["SPL_REGISTRY_MAX_SPLS_PER_USER"] = 0

    assert on_free.status_code == on_withdrawn.status_code == 429
    assert on_free.get_json() == on_withdrawn.get_json()


def test_a_blocked_line_answers_403_while_it_is_listed(
    test_client, owner_token, valid_uvl, make_spl, owner
):
    make_spl(name="demo_spl", owner_id=owner.id, state=SPL_BLOCKED, listed=True)

    response = post_release(test_client, owner_token, valid_uvl)

    assert response.status_code == 403
    assert response.get_json()["code"] == "spl_blocked"


def test_a_line_with_no_owner_answers_403(
    test_client, owner_token, valid_uvl, make_spl
):
    """The seeded lines arrive unowned and stay that way until handed over."""
    make_spl(name="demo_spl", owner_id=None, listed=True)

    response = post_release(test_client, owner_token, valid_uvl)

    assert response.status_code == 403
    assert response.get_json()["code"] == "no_owner"


# =====================================================================
# POST — validation, before anything reaches UVLHub
# =====================================================================


def test_a_request_with_no_file_is_refused(test_client, owner_token, uvlhub_accepts):
    response = test_client.post(
        releases_url(),
        headers=auth(owner_token),
        data={},
        content_type="multipart/form-data",
    )

    assert response.status_code == 400
    assert response.get_json()["code"] == "no_file"
    assert uvlhub_accepts["uploads"] == []


def test_two_files_are_refused(test_client, owner_token, valid_uvl, uvlhub_accepts):
    response = test_client.post(
        releases_url(),
        headers=auth(owner_token),
        data={
            "file": (io.BytesIO(valid_uvl.encode()), "demo_spl.uvl"),
            "uvl_file": (io.BytesIO(valid_uvl.encode()), "other.uvl"),
        },
        content_type="multipart/form-data",
    )

    assert response.status_code == 400
    assert response.get_json()["code"] == "too_many_files"


def test_a_file_name_with_a_path_in_it_is_refused(
    test_client, owner_token, valid_uvl, uvlhub_accepts
):
    response = test_client.post(
        releases_url(),
        headers=auth(owner_token),
        data={"file": (io.BytesIO(valid_uvl.encode()), "../../etc/passwd.uvl")},
        content_type="multipart/form-data",
    )

    assert response.status_code == 400
    assert response.get_json()["code"] == "bad_filename"
    assert uvlhub_accepts["uploads"] == []


def test_something_that_is_not_a_uvl_model_is_refused(
    test_client, owner_token, uvlhub_accepts
):
    """UVLHub parses with flamapy before minting, so this never gets sent."""
    response = post_release(test_client, owner_token, "just some prose, honestly")

    assert response.status_code == 400
    assert response.get_json()["code"] == "invalid_uvl"
    assert uvlhub_accepts["uploads"] == []


def test_content_that_is_not_utf8_is_refused(test_client, owner_token, uvlhub_accepts):
    response = post_release(test_client, owner_token, b"features\n\t\xff\xfe x\n")

    assert response.status_code == 400
    assert response.get_json()["code"] == "not_utf8"


def test_a_model_over_uvlhubs_own_cap_is_refused_here(
    test_client, owner_token, uvlhub_accepts
):
    """1 MB is 1 MB on both sides, so nothing UVLHub would refuse is sent."""
    response = post_release(test_client, owner_token, b"x" * (1024 * 1024 + 1))

    assert response.status_code == 413
    assert uvlhub_accepts["uploads"] == []


def test_the_root_feature_has_to_be_the_line_name(
    test_client, owner_token, valid_uvl, uvlhub_accepts
):
    response = post_release(test_client, owner_token, valid_uvl, name="other_spl")

    assert response.status_code == 400
    assert response.get_json()["code"] == "root_mismatch"


def test_a_malformed_line_name_is_refused(test_client, owner_token, valid_uvl):
    response = post_release(test_client, owner_token, valid_uvl, name="Demo-Spl")

    assert response.status_code == 400
    assert response.get_json()["code"] == "invalid_name"


# =====================================================================
# POST — quotas and the kill switch
# =====================================================================


def test_a_quota_answers_429_with_a_retry_after_header(
    test_client, owner_token, valid_uvl, uvlhub_accepts
):
    test_client.application.config["SPL_REGISTRY_MAX_RELEASES_TOTAL"] = 0
    try:
        response = post_release(test_client, owner_token, valid_uvl)
    finally:
        test_client.application.config["SPL_REGISTRY_MAX_RELEASES_TOTAL"] = 100

    assert response.status_code == 429
    assert response.get_json()["code"] == "quota_exceeded"
    assert int(response.headers["Retry-After"]) > 0


def test_the_kill_switch_closes_publishing(
    test_client, owner_token, valid_uvl, uvlhub_accepts
):
    test_client.application.config["SPL_REGISTRY_PUBLISHING_ENABLED"] = False
    try:
        response = post_release(test_client, owner_token, valid_uvl)
    finally:
        test_client.application.config["SPL_REGISTRY_PUBLISHING_ENABLED"] = True

    assert response.status_code == 503
    assert response.get_json()["code"] == "publishing_disabled"
    assert uvlhub_accepts["uploads"] == []


def test_the_kill_switch_leaves_every_read_path_up(test_client, make_spl):
    """Pausing publication must not take the catalogue down with it."""
    make_spl(name="demo_spl", latest_doi="10.5281/zenodo.1")
    test_client.application.config["SPL_REGISTRY_PUBLISHING_ENABLED"] = False
    try:
        index = test_client.get(SPLS_URL)
        detail = test_client.get(f"{SPLS_URL}/demo_spl")
        page = test_client.get(f"{PAGE_URL}/demo_spl")
    finally:
        test_client.application.config["SPL_REGISTRY_PUBLISHING_ENABLED"] = True

    assert index.status_code == 200
    assert detail.status_code == 200
    assert page.status_code == 200


def test_a_marketplace_with_no_key_says_so_rather_than_failing_oddly(
    test_client, owner_token, valid_uvl, monkeypatch
):
    monkeypatch.setitem(test_client.application.config, "UVLHUB_API_KEY", "")

    response = post_release(test_client, owner_token, valid_uvl)

    assert response.status_code == 503
    assert response.get_json()["code"] == "publishing_disabled"


# =====================================================================
# GET /spls/<name> — the public page
# =====================================================================


def test_the_public_page_renders_a_line_and_its_releases(test_client, make_spl, owner):
    spl = make_spl(
        name="demo_spl",
        owner_id=owner.id,
        description="A line for the tests",
        latest_doi="10.5281/zenodo.1",
        latest_version=1,
    )
    with test_client.application.app_context():
        db.session.add(
            SplRelease(
                spl_id=spl.id,
                version=1,
                content_sha256="a" * 64,
                doi="10.5281/zenodo.1",
                state=RELEASE_PUBLISHED,
                published_by_id=owner.id,
            )
        )
        db.session.commit()

    response = test_client.get(f"{PAGE_URL}/demo_spl")
    page = response.get_data(as_text=True)

    assert response.status_code == 200
    assert "demo_spl" in page
    assert "10.5281/zenodo.1" in page
    assert "A line for the tests" in page


def test_the_public_page_of_an_unknown_line_is_a_404_page(test_client):
    response = test_client.get(f"{PAGE_URL}/no_such_spl")

    assert response.status_code == 404
    assert "no_such_spl" in response.get_data(as_text=True)


def test_the_public_page_of_a_withdrawn_line_is_a_404_page(test_client, make_spl):
    make_spl(name="demo_spl", listed=False)

    response = test_client.get(f"{PAGE_URL}/demo_spl")

    assert response.status_code == 404


def test_a_line_with_no_releases_says_so_rather_than_breaking(test_client, make_spl):
    make_spl(name="demo_spl")

    response = test_client.get(f"{PAGE_URL}/demo_spl")

    assert response.status_code == 200
    assert "no releases yet" in response.get_data(as_text=True)


def test_the_public_page_offers_the_configurator_only_when_it_is_installed(
    test_client, make_spl
):
    make_spl(name="demo_spl", latest_doi="10.5281/zenodo.1", latest_version=1)
    installed = "configurator.configure" in test_client.application.view_functions

    page = test_client.get(f"{PAGE_URL}/demo_spl").get_data(as_text=True)

    assert ('href="/configurator/demo_spl"' in page) is installed


def test_the_public_page_keeps_a_doi_whole(test_client, make_spl):
    make_spl(name="demo_spl", latest_doi="10.5281/zenodo.1", latest_version=1)

    page = test_client.get(f"{PAGE_URL}/demo_spl").get_data(as_text=True)

    assert "break-all" not in page


def _address(app, endpoint, **values):
    """Where the feature that has the page serves it, whatever its version."""
    with app.test_request_context():
        return url_for(endpoint, **values)


def test_the_404_page_leads_back_and_is_not_indexed(test_client):
    response = test_client.get(f"{PAGE_URL}/no_such_spl")
    page = response.get_data(as_text=True)

    assert response.status_code == 404
    if "public_base.html" in test_client.application.jinja_env.list_templates():
        assert 'name="robots" content="noindex' in page
    if "marketplace.spls" in test_client.application.view_functions:
        lines = _address(test_client.application, "marketplace.spls")
        assert f'href="{lines}"' in page


def _title_and_trail(page):
    import re

    title = re.search(r"<title>(.*?)</title>", page, re.S).group(1).strip()
    site = re.search(r'<meta property="og:site_name" content="([^"]*)"', page)
    match = re.search(r'<ol class="breadcrumb-trail">(.*?)</ol>', page, re.S)
    items = re.findall(r"<li[^>]*>(.*?)</li>", match.group(1), re.S) if match else []
    trail = [" ".join(re.sub(r"<[^>]+>", " ", i).split()) for i in items]
    return title, site.group(1) if site else None, trail


def test_the_public_page_is_titled_page_then_site(test_client, make_spl):
    make_spl(name="demo_spl")

    page = test_client.get(f"{PAGE_URL}/demo_spl").get_data(as_text=True)
    title, site, trail = _title_and_trail(page)

    if site is None:
        assert title == "demo_spl"  # a product without the theme's shell
        return
    assert title == f"demo_spl · {site}"
    app = test_client.application
    if not trail or "marketplace.spls" not in app.view_functions:
        return
    if _address(app, "marketplace.spls") == PAGE_URL:
        # The level the nav calls "Product lines", not the raw "Spls".
        assert trail[-2:] == ["Product lines", "demo_spl"]
        assert "Spls" not in trail


def test_the_404_page_is_titled_page_then_site(test_client):
    response = test_client.get(f"{PAGE_URL}/no_such_spl")
    title, site, _ = _title_and_trail(response.get_data(as_text=True))

    assert response.status_code == 404
    if site is None:
        assert title == "Product line not found"
    else:
        assert title == f"Product line not found · {site}"


# =====================================================================
# The public page: the feature model, a way to start, every version
# =====================================================================


def _model_index():
    def feature(package, presence="optional", group=None, kind=None):
        return {
            "org": "splent-io",
            "package": f"splent_feature_{package}",
            "presence": presence,
            "group": group,
            "group_kind": kind,
        }

    return {
        "schema": 1,
        "features": [
            {
                "short": "auth",
                "repo": "splent_feature_auth",
                "org": "splent-io",
                "version": "v1.19.1",
                "project_version": "1.19.1",
                "description": "Accounts and sign in",
            },
            {
                "short": "signup",
                "repo": "splent_feature_signup",
                "org": "splent-io",
                "version": "v0.2.0",
                "project_version": "0.2.0",
                "description": "Self service sign up",
            },
        ],
        "spls": [
            {
                "name": "demo_spl",
                "uvl": {
                    "mirror": "uvlhub.io",
                    "doi": "10.5281/zenodo.1",
                    "version": "1",
                },
                "model": {
                    "features": {
                        "auth": feature("auth", "mandatory"),
                        "signup": feature("signup"),
                        "cloudflare": feature(
                            "cloudflare", "optional", "captcha", "alternative"
                        ),
                        "recaptcha": feature(
                            "recaptcha", "optional", "captcha", "alternative"
                        ),
                    },
                    "alternative_groups": [
                        {
                            "owner": "captcha",
                            "kind": "alternative",
                            "members": ["cloudflare", "recaptcha"],
                        }
                    ],
                    "constraints": [["signup", "auth"]],
                },
            }
        ],
        "collisions": [],
    }


def test_the_page_shows_the_feature_model_from_the_marketplace_index(
    test_client, make_spl, owner, offline_marketplace
):
    offline_marketplace.index_document = _model_index()
    make_spl(
        name="demo_spl",
        owner_id=owner.id,
        latest_doi="10.5281/zenodo.1",
        latest_version=1,
    )

    page = test_client.get(f"{PAGE_URL}/demo_spl").get_data(as_text=True)

    assert "Feature model" in page
    assert "Accounts and sign in" in page
    assert "v1.19.1" in page
    # captcha sits under optional: one at most, never "exactly one".
    captcha = page.split(">captcha<", 1)[1].split("</p>", 1)[0]
    assert "one at most" in captcha
    assert "exactly" not in captcha
    # The rule as a sentence, and the two captchas the index does not list.
    assert (
        '<code class="store-code">signup</code> needs <code class="store-code">auth</code>'
        in page
    )
    assert "Not in the marketplace yet" in page
    if "marketplace.detail" in test_client.application.view_functions:
        sheet = _address(test_client.application, "marketplace.detail", short="auth")
        assert f'href="{sheet}"' in page


def test_the_page_works_without_the_marketplace_feature(test_client, make_spl, owner):
    services = test_client.application.splent_services
    services.pop("MarketplaceService", None)
    spl = make_spl(
        name="demo_spl",
        owner_id=owner.id,
        latest_doi="10.5281/zenodo.1",
        latest_file="demo_spl.uvl",
        latest_version=1,
    )
    with test_client.application.app_context():
        db.session.add(
            SplRelease(
                spl_id=spl.id,
                version=1,
                content_sha256="b" * 64,
                doi="10.5281/zenodo.1",
                filename="demo_spl.uvl",
                state=RELEASE_PUBLISHED,
                verification="unknown",
                published_by_id=owner.id,
            )
        )
        db.session.commit()

    response = test_client.get(f"{PAGE_URL}/demo_spl")
    page = response.get_data(as_text=True)

    assert response.status_code == 200
    assert "cannot be shown right now" in page
    assert "https://www.uvlhub.io/doi/10.5281/zenodo.1/files/raw/demo_spl.uvl/" in page
    # Published, and its file simply could not be read back: never "failed".
    assert "Not verified" in page
    assert "Outcome unknown" not in page


def test_the_page_offers_the_command_that_starts_a_product(test_client, make_spl):
    make_spl(name="demo_spl", latest_doi="10.5281/zenodo.1", latest_version=1)

    page = test_client.get(f"{PAGE_URL}/demo_spl").get_data(as_text=True)

    assert (
        'data-copy="splent product:create my_app --spl demo_spl --spl-doi 10.5281/zenodo.1"'
        in page
    )


def test_a_line_with_nothing_published_offers_no_command(test_client, make_spl):
    make_spl(name="demo_spl")

    page = test_client.get(f"{PAGE_URL}/demo_spl").get_data(as_text=True)

    assert "product:create" not in page


def test_the_line_shows_the_products_built_from_it(
    test_client, make_spl, owner, monkeypatch
):
    app = test_client.application
    make_spl(name="demo_spl", owner_id=owner.id, latest_doi="10.5281/zenodo.1")

    class Marketplace(app.splent_services.get("MarketplaceService", object)):
        def products_of_line(self, name):
            return [{"name": "campus_site"}] if name == "demo_spl" else []

    monkeypatch.setitem(app.splent_services, "MarketplaceService", Marketplace)
    page = test_client.get("/spls/demo_spl").get_data(as_text=True)
    if "marketplace.product" in app.view_functions:
        product = _address(app, "marketplace.product", name="campus_site")
        assert f'href="{product}"' in page
    else:
        assert "campus_site" not in page


def test_the_line_leads_to_its_releases(test_client, make_spl, owner, monkeypatch):
    app = test_client.application
    make_spl(name="demo_spl", owner_id=owner.id, latest_doi="10.5281/zenodo.1")

    class Marketplace(app.splent_services.get("MarketplaceService", object)):
        def products_of_line(self, name):
            return []

        def releases_of_line(self, name):
            return [{"version": "1.1.0"}, {"version": "1.0.0"}]

    monkeypatch.setitem(app.splent_services, "MarketplaceService", Marketplace)
    page = test_client.get("/spls/demo_spl").get_data(as_text=True)
    installed = "marketplace.releases" in app.view_functions
    if installed:
        releases = _address(app, "marketplace.releases", name="demo_spl")
        assert f'href="{releases}">1.1.0</a>' in page
    assert ("Model version" in page) is installed
