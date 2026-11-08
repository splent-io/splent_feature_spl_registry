from splent_framework.fixtures.fixtures import *  # noqa: F401,F403

import os

import pytest
import requests
from flask import has_app_context

# The relay is armed on purpose or not at all: SPL_REGISTRY_PUBLISHING_ENABLED
# defaults to false, precisely so that a marketplace nobody armed cannot spend
# the shared key. A suite that exercises the write path is a deployment that
# wants it on, so it says so, here, before the application is built. It is
# forced, not defaulted: the release gate runs these tests inside the product's
# web container, whose own .env may keep publishing off (the dev marketplace
# does), and the suite must not inherit that. The tests that prove the switch
# closes the path turn it off themselves.
os.environ["SPL_REGISTRY_PUBLISHING_ENABLED"] = "true"
# And never the real instance either, so a URL built from config cannot name
# production even in a message. Set before the app is built too: the
# framework resolves UVLHUB_URL into app.config, where the relay reads it.
os.environ["UVLHUB_URL"] = "https://uvlhub.invalid"
# A key has to look present, or the write path answers 503 before reaching
# anything worth testing. Never the real one: forced over whatever the
# workspace .env loaded, before the framework resolves it into app.config.
os.environ["UVLHUB_API_KEY"] = "test-key-not-a-real-one"

from splent_io.splent_feature_apikeys.services import ApiTokenService
from splent_io.splent_feature_auth.models import User
from splent_io.splent_feature_spl_registry import jobs, uvlhub
from splent_io.splent_feature_spl_registry.models import Spl
from splent_framework.db import db

OWNER_EMAIL = "owner@example.com"
STRANGER_EMAIL = "stranger@example.com"
PENDING_EMAIL = "pending@example.com"
PASSWORD = "correct horse battery"

# What a successful relay answers with, once. Kept here so the integration and
# functional levels agree on the shape UVLHub returns.
PUBLISHED_DOI = "10.5072/zenodo.1"
NEW_VERSION_DOI = "10.5072/zenodo.2"

# A valid model whose root feature is the SPL name the tests publish to.
VALID_UVL = (
    "features\n"
    "\tdemo_spl\n"
    "\t\tmandatory\n"
    "\t\t\tauth {org 'splent-io', package 'splent_feature_auth'}\n"
    "\t\toptional\n"
    "\t\t\tsignup {org 'splent-io', package 'splent_feature_signup'}\n"
    "constraints\n"
    "\tsignup => auth\n"
)


class _NoNetwork:
    """Stands in for the requests module inside uvlhub, and refuses to work.

    This is the floor. Whatever a test does to the four relay functions above
    it, nothing in this suite can open a socket to UVLHub, because the object
    the relay reaches for to do so is this one.
    """

    # uvlhub catches requests.RequestException by attribute, so it has to be
    # the real class or the except clause stops matching.
    RequestException = requests.RequestException

    def request(self, *_args, **_kwargs):
        raise AssertionError(
            "A test tried to reach UVLHub over the network. Publishing is "
            "irreversible: a call that gets through mints a real, permanent DOI."
        )

    def get(self, *_args, **_kwargs):
        return self.request()


@pytest.fixture(autouse=True)
def no_network():
    """No test ever reaches UVLHub. Two layers, and the lower one is sealed.

    The upper layer replaces the four calls the relay makes, so a test that
    forgets to stub the one it exercises fails on that rather than on somebody's
    network. The lower layer replaces the HTTP client underneath them.

    The lower layer exists because the upper one was not enough. This fixture
    used to take the shared `monkeypatch` fixture, which meant its patches
    landed on the same undo stack as the test's own. A single
    ``monkeypatch.undo()`` in a test therefore restored the REAL relay AND the
    real UVLHUB_API_KEY from the environment, and the next publish in that test
    went to uvlhub.io and minted a permanent DOI. Nothing can take a DOI back.

    So this fixture now owns a private MonkeyPatch. A test undoing its own
    patches cannot reach these, and the client swap means that even a test that
    somehow restores upload() still cannot get a packet out.
    """
    guard = pytest.MonkeyPatch()

    def forbidden(*_args, **_kwargs):
        raise AssertionError("A test tried to call UVLHub for real.")

    for name in (
        "upload",
        "publish",
        "new_version",
        "lookup_doi",
        "versions",
        "fetch_published",
    ):
        guard.setattr(uvlhub, name, forbidden)
    guard.setattr(uvlhub, "requests", _NoNetwork())
    try:
        yield
    finally:
        guard.undo()


class _BackgroundJobs:
    """Stands in for jobs.start, and keeps what would have run in a thread.

    A real thread would race the test for the database and outlive it, so
    nothing in this suite starts one. A test that publishes in the background
    runs the job itself, when it has looked at what the reservation answered.
    """

    def __init__(self):
        self.pending = []

    def start(self, target, *args):
        self.pending.append((target, args))

    def run_all(self):
        while self.pending:
            target, args = self.pending.pop(0)
            target(*args)


@pytest.fixture(autouse=True)
def background_jobs():
    """What the publications under test left to run in the background."""
    guard = pytest.MonkeyPatch()
    recorder = _BackgroundJobs()
    guard.setattr(jobs, "start", recorder.start)
    try:
        yield recorder
    finally:
        guard.undo()


def _create_user(app, email, active=True):
    with app.app_context():
        user = User(email=email, password=PASSWORD, active=active)
        db.session.add(user)
        db.session.commit()
        # commit expires every attribute; reload them before detaching so the
        # test can still read user.id and user.email outside this context.
        db.session.refresh(user)
        db.session.expunge(user)
        return user


# These depend on test_client, not test_app, so the rows survive the per test
# database reset whatever order the fixtures are requested in.
@pytest.fixture(scope="function")
def owner(test_client):
    """The developer who owns the product line under test."""
    return _create_user(test_client.application, OWNER_EMAIL)


@pytest.fixture(scope="function")
def stranger(test_client):
    """Another activated developer, who owns nothing."""
    return _create_user(test_client.application, STRANGER_EMAIL)


@pytest.fixture(scope="function")
def pending_developer(test_client):
    """Signed up, still waiting for an administrator to activate the account.

    Accounts created through /signup/ start here, and must not be able to
    publish while they wait.
    """
    return _create_user(test_client.application, PENDING_EMAIL, active=False)


@pytest.fixture(scope="function")
def owner_token(test_client, owner):
    """A write_spl token for `owner`, as its plaintext."""
    return _mint(test_client.application, owner, ["read_spl", "write_spl"])


@pytest.fixture(scope="function")
def stranger_token(test_client, stranger):
    return _mint(test_client.application, stranger, ["read_spl", "write_spl"])


@pytest.fixture(scope="function")
def read_only_token(test_client, owner):
    return _mint(test_client.application, owner, ["read_spl"])


@pytest.fixture(scope="function")
def pending_token(test_client, pending_developer):
    """A token minted before the account was deactivated, or by an admin.

    Its existence is the point: the scope is right, the token is usable, and
    the request still has to be refused because the person behind it is not
    activated yet.
    """
    return _mint(test_client.application, pending_developer, ["read_spl", "write_spl"])


def _mint(app, user, scopes):
    with app.app_context():
        _row, plaintext = ApiTokenService().mint(user, "test suite", scopes, 30)
        return plaintext


@pytest.fixture(scope="function")
def valid_uvl():
    return VALID_UVL


@pytest.fixture(scope="function")
def spl_name():
    """The name the fixture model's root feature carries."""
    return "demo_spl"


# ── Rows in the real database ────────────────────────────────────────


@pytest.fixture(scope="function")
def make_spl(test_client):
    """Write a product line straight into the database.

    Used by the integration and functional levels, where the point is what the
    database and the HTTP layer actually do rather than what a mock was told
    to say.
    """

    def write(name, fields):
        spl = Spl(name=name, **fields)
        db.session.add(spl)
        db.session.commit()
        db.session.refresh(spl)
        return spl

    def build(name="demo_spl", **fields):
        # Reuse the caller's app context when there is one. Opening a nested
        # one would commit through a second session, and the outer session's
        # transaction snapshot (MariaDB reads REPEATABLE READ) would never see
        # the row, so the test would fail on a write that plainly succeeded.
        if has_app_context():
            return write(name, fields)
        with test_client.application.app_context():
            spl = write(name, fields)
            db.session.expunge(spl)
            return spl

    return build


@pytest.fixture(scope="function")
def uvlhub_accepts(monkeypatch):
    """A relay that works, and remembers what it was handed.

    Returns the record, so a test can assert on the bytes and the dataset id
    that actually reached the far side, which is the only place the
    never-trust-the-request rule can be checked from.
    """
    # `fail` is how a test makes the relay misbehave and then behave again,
    # without touching monkeypatch.undo(): undoing reaches the whole stack,
    # including the fixture that keeps this suite off the network.
    seen = {
        "uploads": [],
        "publishes": [],
        "new_versions": [],
        "served": None,
        "fail": None,
    }

    def check():
        if seen["fail"] is not None:
            raise seen["fail"]

    def upload(content, filename, title, description, authors=None):
        check()
        seen["uploads"].append(
            {
                "content": content,
                "filename": filename,
                "title": title,
                "description": description,
                "authors": authors,
            }
        )
        seen["served"] = content
        return {"dataset_id": 42}

    def publish(dataset_id):
        check()
        seen["publishes"].append(dataset_id)
        return {
            "doi": PUBLISHED_DOI,
            "dataset_id": dataset_id,
            "files": [{"name": "demo_spl.uvl", "raw_url": "https://uvlhub/raw"}],
        }

    def new_version(dataset_id, content, filename):
        check()
        seen["new_versions"].append({"dataset_id": dataset_id, "content": content})
        seen["served"] = content
        return {
            "doi": NEW_VERSION_DOI,
            "dataset_id": dataset_id,
            "files": [{"name": filename, "raw_url": "https://uvlhub/raw"}],
        }

    monkeypatch.setattr(uvlhub, "upload", upload)
    monkeypatch.setattr(uvlhub, "publish", publish)
    monkeypatch.setattr(uvlhub, "new_version", new_version)
    # A lineage whose newest version is the dataset asked about, which is what
    # a line the registry has kept up with looks like.
    monkeypatch.setattr(
        uvlhub,
        "versions",
        lambda dataset_id: {
            "dataset_id": dataset_id,
            "latest": {"dataset_id": dataset_id},
        },
    )
    # Verification downloads whatever was last sent, so a normal publication
    # comes out verified rather than mismatched.
    monkeypatch.setattr(uvlhub, "fetch_published", lambda *_a, **_kw: seen["served"])
    return seen


@pytest.fixture(scope="function")
def uvlhub_lineage(monkeypatch, uvlhub_accepts):
    """UVLHub's side of a line, as the registry reads it when it goes looking.

    ``mint(doi, dataset_id, content)`` adds a version to the lineage and
    serves ``content`` under it. Downloads of anything else fall through to
    what the relay was last handed, so a publication made in the same test
    still verifies.
    """
    raw = "https://uvlhub.invalid/raw/"
    state = {"versions": [], "served": {}, "asked": [], "looked_up": [], "read": []}

    def mint(doi, dataset_id, content):
        if isinstance(content, str):
            content = content.encode("utf-8")
        state["versions"].append({"dataset_id": dataset_id, "doi": doi})
        state["served"][doi] = content

    def versions(dataset_id):
        state["asked"].append(dataset_id)
        return {"dataset_id": dataset_id, "versions": list(state["versions"])}

    def lookup_doi(doi):
        state["looked_up"].append(doi)
        dataset_id = next(
            (v["dataset_id"] for v in state["versions"] if v["doi"] == doi), None
        )
        return {
            "dataset_id": dataset_id,
            "doi": doi,
            "files": [{"name": "demo_spl.uvl", "raw_url": f"{raw}{doi}"}],
        }

    def fetch_published(url, *_args, **_kwargs):
        if url.startswith(raw):
            doi = url[len(raw) :]
            state["read"].append(doi)
            return state["served"][doi]
        return uvlhub_accepts["served"]

    monkeypatch.setattr(uvlhub, "versions", versions)
    monkeypatch.setattr(uvlhub, "lookup_doi", lookup_doi)
    monkeypatch.setattr(uvlhub, "fetch_published", fetch_published)
    state["mint"] = mint
    return state
