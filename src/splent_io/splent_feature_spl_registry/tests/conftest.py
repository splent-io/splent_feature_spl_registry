from splent_framework.fixtures.fixtures import *  # noqa: F401,F403

import pytest

from splent_io.splent_feature_apikeys.services import ApiTokenService
from splent_io.splent_feature_auth.models import User
from splent_io.splent_feature_spl_registry import uvlhub
from splent_framework.db import db

OWNER_EMAIL = "owner@example.com"
STRANGER_EMAIL = "stranger@example.com"
PASSWORD = "correct horse battery"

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


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    """No test ever reaches UVLHub.

    Every call the relay can make is replaced by one that fails loudly, so a
    test that forgets to stub the one it exercises fails on that rather than on
    somebody's network.
    """

    def forbidden(*_args, **_kwargs):
        raise AssertionError("A test tried to call UVLHub for real.")

    for name in ("upload", "publish", "new_version", "lookup_doi", "fetch_published"):
        monkeypatch.setattr(uvlhub, name, forbidden)
    # A key has to look present, or the write path answers 503 before reaching
    # anything worth testing.
    monkeypatch.setenv("UVLHUB_API_KEY", "test-key-not-a-real-one")
    yield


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
def owner_token(test_client, owner):
    """A write_spl token for `owner`, as its plaintext."""
    return _mint(test_client.application, owner, ["read_spl", "write_spl"])


@pytest.fixture(scope="function")
def stranger_token(test_client, stranger):
    return _mint(test_client.application, stranger, ["read_spl", "write_spl"])


@pytest.fixture(scope="function")
def read_only_token(test_client, owner):
    return _mint(test_client.application, owner, ["read_spl"])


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
