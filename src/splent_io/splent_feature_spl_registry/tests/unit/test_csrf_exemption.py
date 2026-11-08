"""The publishing API answers to a bearer token, not to the session cookie.

The framework turned CSRF protection on for every product, and until the
publishing endpoint was exempted every ``splent spl:publish`` met a 400 before
reaching the registry.
"""

from types import SimpleNamespace

from splent_io.splent_feature_spl_registry import _exempt_token_api_from_csrf


class _RecordingCsrf:
    def __init__(self):
        self.exempted = []

    def exempt(self, view):
        self.exempted.append(view.__name__)
        return view


def test_the_token_endpoints_are_exempt():
    csrf = _RecordingCsrf()
    _exempt_token_api_from_csrf(SimpleNamespace(extensions={"splent_csrf": csrf}))
    assert csrf.exempted == ["api_create_release", "api_list_feature"]


def test_nothing_happens_when_csrf_is_off():
    _exempt_token_api_from_csrf(SimpleNamespace(extensions={}))
