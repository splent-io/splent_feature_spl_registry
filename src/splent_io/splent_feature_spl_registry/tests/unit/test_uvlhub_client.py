"""How the relay reads UVLHub's answers, and how long it waits for them.

The line that matters: a 5xx on a call that mints a DOI does not say whether
the DOI exists, so it must never be reported as a refusal. A refusal frees the
same bytes to be sent again, and that is how a second permanent DOI is minted.
"""

from types import SimpleNamespace

import pytest
import requests

from splent_io.splent_feature_spl_registry import uvlhub


def answer(status, body=None):
    return SimpleNamespace(
        status_code=status,
        json=lambda: body if body is not None else {"error": "boom"},
        text="",
    )


@pytest.mark.parametrize("status", [500, 502, 504])
def test_a_5xx_on_a_call_that_mints_is_undetermined(test_app, status):
    with test_app.app_context():
        with pytest.raises(uvlhub.UvlhubUnavailable):
            uvlhub._check_response(answer(status), "publish", irreversible=True)


def test_a_4xx_on_a_call_that_mints_is_still_a_refusal(test_app):
    with test_app.app_context():
        with pytest.raises(uvlhub.UvlhubRejected):
            uvlhub._check_response(answer(400), "publish", irreversible=True)


def test_a_5xx_on_a_call_that_mints_nothing_is_a_refusal(test_app):
    """An upload makes a draft. Nothing permanent can be behind its 500."""
    with test_app.app_context():
        with pytest.raises(uvlhub.UvlhubRejected):
            uvlhub._check_response(answer(500), "upload")


class _Recorder:
    """Stands in for requests, and only remembers how long it was told to wait."""

    RequestException = requests.RequestException

    def __init__(self):
        self.timeouts = []

    def request(self, *_args, timeout=None, **_kwargs):
        self.timeouts.append(timeout)
        return answer(200, {"doi": "10.5072/zenodo.1"})


def test_the_calls_that_mint_wait_longer_than_the_rest(test_app, monkeypatch):
    recorder = _Recorder()
    monkeypatch.setattr(uvlhub, "requests", recorder)
    with test_app.app_context():
        test_app.config["SPL_REGISTRY_UVLHUB_TIMEOUT"] = 60
        test_app.config["SPL_REGISTRY_UVLHUB_PUBLISH_TIMEOUT"] = 600
        uvlhub._request("POST", "/x", "publish", irreversible=True, wait=600)
        uvlhub._request("GET", "/y", "versions")

    assert recorder.timeouts == [600, 60]
