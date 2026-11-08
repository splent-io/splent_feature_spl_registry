"""The feature model on the page of a product line.

The registry stores a pointer to each model; the parsed model, and what each
feature does and which version it is at, come from the marketplace index. These
tests cover the reshaping (feature_model), the soft dependency on the
marketplace (the service tolerates its absence), and what the page then shows:
the tree, each group's real cardinality, the rules as sentences, the optional
features every product has anyway, the features the marketplace does not list,
the command that starts a product, and verification wording that never makes a
published release look failed.

The live bug these pin down: cms_spl's captcha group sits under ``optional``,
so a product may have no captcha at all, and the page called it "choose
exactly one".
"""

from datetime import datetime

import pytest
from flask import Flask

from splent_io.splent_feature_spl_registry import feature_model, routes
from splent_io.splent_feature_spl_registry.services import SplRegistryService
from splent_io.splent_feature_spl_registry.tests.unit.test_public_page import (
    _detail,
    _release,
    _spl,
    page_env,
)
from splent_framework.services.service_locator import register_service


@pytest.fixture
def env():
    return page_env()


def _f(package, presence="optional", group=None, kind=None):
    return {
        "org": "splent-io",
        "package": f"splent_feature_{package}",
        "presence": presence,
        "group": group,
        "group_kind": kind,
    }


def _published(short, version, description):
    return {
        "short": short,
        "repo": f"splent_feature_{short}",
        "org": "splent-io",
        "version": f"v{version}",
        "project_version": version,
        "description": description,
    }


# Shaped like cms_spl in the published index: four features every product
# has, a required alternative (session), an optional one (captcha), an "or"
# group, and settings, optional in the model but needed by theme.
MODEL = {
    "features": {
        "theme": _f("theme", "mandatory"),
        "auth": _f("auth", "mandatory"),
        "session_filesystem": _f(
            "session_filesystem", "mandatory", "session", "alternative"
        ),
        "session_redis": _f("session_redis", "mandatory", "session", "alternative"),
        "settings": _f("settings"),
        "media": _f("media"),
        "cloudflare": _f("cloudflare", "optional", "captcha", "alternative"),
        "recaptcha": _f("recaptcha", "optional", "captcha", "alternative"),
        "rss": _f("rss", "optional", "feeds", "or"),
        "atom": _f("atom", "optional", "feeds", "or"),
        "redis": _f("redis"),
        "ghost": _f("ghost"),
    },
    "alternative_groups": [
        {
            "owner": "session",
            "kind": "alternative",
            "members": ["session_filesystem", "session_redis"],
        },
        {
            "owner": "captcha",
            "kind": "alternative",
            "members": ["cloudflare", "recaptcha"],
        },
        {"owner": "feeds", "kind": "or", "members": ["rss", "atom"]},
    ],
    "constraints": [
        ["theme", "settings"],
        ["media", "auth"],
        ["media", "settings"],
        ["session_redis", "redis"],
        ["cloudflare", "settings"],
    ],
}

INDEX = {
    "schema": 1,
    "features": [
        _published("theme", "0.13.0", "Public shell and design tokens"),
        _published("auth", "1.19.1", "Accounts and sign in"),
        _published("session_filesystem", "1.2.0", "Sessions on disk"),
        _published("session_redis", "1.1.0", "Sessions in Redis"),
        _published("settings", "0.4.2", "Site settings"),
        _published("media", "1.0.0", "Uploads"),
        _published("cloudflare", "0.3.0", "Turnstile captcha"),
        _published("recaptcha", "0.3.0", "Google reCAPTCHA"),
        _published("rss", "0.1.0", "RSS feed"),
        _published("atom", "0.1.0", "Atom feed"),
        _published("redis", "1.5.7", "Redis service"),
        # ghost is in the model and nowhere in the index.
    ],
    "spls": [
        {
            "name": "demo_spl",
            "description": "A line for the tests",
            "uvl": {
                "mirror": "uvlhub.io",
                "doi": "10.5281/zenodo.21954373",
                "version": "2",
                "file": "demo_spl.uvl",
            },
            "model": MODEL,
        }
    ],
    "collisions": [],
}


def _describe(index=INDEX, link=lambda short: f"/marketplace/{short}"):
    return feature_model.describe(
        feature_model.find_line(index, "demo_spl"), index, link
    )


def _items(model, key):
    branch = next(b for b in model["branches"] if b["key"] == key)
    return branch["items"]


def _group(model, owner):
    for branch in model["branches"]:
        for item in branch["items"]:
            if item["kind"] == "group" and item["owner"] == owner:
                return item
    raise AssertionError(owner)


# ── Reshaping the index ────────────────────────────────────────────────


def test_every_product_has_the_mandatory_features_and_the_required_groups():
    always = _items(_describe(), "always")

    shorts = [
        i["feature"]["short"] if i["kind"] == "feature" else i["owner"] for i in always
    ]
    assert shorts == ["theme", "auth", "session"]


def test_the_optional_branch_keeps_the_declaration_order_with_its_groups():
    optional = _items(_describe(), "optional")

    shorts = [
        i["feature"]["short"] if i["kind"] == "feature" else i["owner"]
        for i in optional
    ]
    assert shorts == ["settings", "media", "captcha", "feeds", "redis", "ghost"]


@pytest.mark.parametrize(
    "owner, rule",
    [
        ("session", feature_model.EXACTLY_ONE),
        # Under optional: a product may have no captcha at all.
        ("captcha", feature_model.AT_MOST_ONE),
        ("feeds", feature_model.ANY),
    ],
)
def test_a_group_rule_follows_its_kind_and_where_it_sits(owner, rule):
    assert _group(_describe(), owner)["rule"] == rule


def _with_required(owner, required):
    import copy

    index = copy.deepcopy(INDEX)
    for group in index["spls"][0]["model"]["alternative_groups"]:
        if group["owner"] == owner:
            group["required"] = required
    return index


def test_a_group_the_index_calls_required_is_required():
    # The members read as optional, but the solver found the group's owner
    # in every product, as with openhubs_spl's identities.
    model = _describe(_with_required("captcha", True))

    assert _group(model, "captcha")["rule"] == feature_model.EXACTLY_ONE
    assert "captcha" in [i.get("owner") for i in _items(model, "always")]


def test_the_index_can_also_say_a_group_is_not_required():
    model = _describe(_with_required("session", False))

    assert _group(model, "session")["rule"] == feature_model.AT_MOST_ONE


def test_a_required_or_group_asks_for_at_least_one():
    assert feature_model.group_rule("or", True) == feature_model.AT_LEAST_ONE


def test_each_feature_carries_what_the_index_says_about_it():
    theme = _items(_describe(), "always")[0]["feature"]

    assert theme["version"] == "0.13.0"
    assert theme["description"] == "Public shell and design tokens"
    assert theme["url"] == "/marketplace/theme"
    assert theme["published"] is True


def test_a_feature_the_index_does_not_list_has_no_page_and_is_reported():
    model = _describe()
    ghost = _items(model, "optional")[-1]["feature"]

    assert ghost["published"] is False
    assert ghost["url"] is None
    assert ghost["version"] is None
    assert model["unpublished"] == ["ghost"]


def test_no_links_without_a_marketplace_page():
    theme = _items(_describe(link=None), "always")[0]["feature"]

    assert theme["url"] is None


def test_an_optional_feature_something_every_product_has_needs_is_forced():
    model = _describe()

    assert model["forced"] == [{"short": "settings", "by": "theme"}]
    settings = _items(model, "optional")[0]["feature"]
    assert settings["forced_by"] == "theme"


def test_what_every_choice_of_a_required_group_needs_is_forced_too():
    model = {
        "features": {
            "a": _f("a", "mandatory", "g", "alternative"),
            "b": _f("b", "mandatory", "g", "alternative"),
            "shared": _f("shared"),
            "only_a": _f("only_a"),
        },
        "alternative_groups": [
            {"owner": "g", "kind": "alternative", "members": ["a", "b"]}
        ],
        "constraints": [["a", "shared"], ["b", "shared"], ["a", "only_a"]],
    }
    described = feature_model.describe({"name": "x", "model": model}, {"features": []})

    assert described["forced"] == [{"short": "shared", "group": "g"}]


def test_rules_read_one_sentence_per_feature_in_model_order():
    rules = _describe()["rules"]

    assert rules[0] == {"feature": "theme", "needs": ["settings"]}
    assert {"feature": "media", "needs": ["auth", "settings"]} in rules


def test_counts_sum_up_the_model():
    assert _describe()["counts"] == {
        "features": 12,
        "always": 2,
        "optional": 4,
        "groups": 3,
    }


def test_a_line_without_a_model_has_nothing_to_describe():
    assert feature_model.describe({"name": "demo_spl", "model": None}, INDEX) is None
    assert feature_model.find_line(INDEX, "no_such_line") is None
    assert feature_model.find_line(None, "demo_spl") is None


# ── The soft dependency on the marketplace ─────────────────────────────


def _service_app(marketplace=None):
    app = Flask(__name__)
    if marketplace is not None:
        register_service(app, "MarketplaceService", marketplace)
    return app


class _Marketplace:
    payload = INDEX

    def index(self):
        return self.payload


class _BrokenMarketplace:
    def index(self):
        raise RuntimeError("the index could not be fetched")


class _EmptyMarketplace:
    def index(self):
        return {"features": [], "spls": [], "collisions": []}


@pytest.mark.parametrize("marketplace", [None, _BrokenMarketplace, _EmptyMarketplace])
def test_no_marketplace_index_means_no_model_and_no_error(marketplace):
    with _service_app(marketplace).test_request_context():
        service = SplRegistryService()
        assert service.marketplace_index() is None
        catalog = service.catalog_model(_spl())

    assert catalog == {"status": "unavailable", "model": None, "stale": False}


def test_the_model_comes_from_the_marketplace_when_it_is_installed():
    with _service_app(_Marketplace).test_request_context():
        catalog = SplRegistryService().catalog_model(_spl())

    assert catalog["status"] == "ok"
    assert catalog["stale"] is False
    assert catalog["model"]["counts"]["features"] == 12


def test_a_line_the_index_does_not_describe_says_so():
    with _service_app(_Marketplace).test_request_context():
        catalog = SplRegistryService().catalog_model(_spl(name="other_spl"))

    assert catalog["status"] == "not_indexed"


def test_an_index_behind_the_registry_is_flagged():
    with _service_app(_Marketplace).test_request_context():
        catalog = SplRegistryService().catalog_model(
            _spl(latest_doi="10.5281/zenodo.99")
        )

    assert catalog["stale"] is True


# ── The command that starts a product ──────────────────────────────────


def test_the_start_command_uses_the_real_flags_of_product_create():
    assert routes.start_command(_spl()) == (
        "splent product:create my_app --spl demo_spl --spl-doi 10.5281/zenodo.21954373"
    )


@pytest.mark.parametrize(
    "fields",
    [
        {"latest_doi": ""},
        {"latest_doi": "10.5281/zenodo.1; rm -rf ~"},
        {"name": "Demo SPL"},
    ],
)
def test_no_start_command_for_a_line_a_shell_could_misread(fields):
    assert routes.start_command(_spl(**fields)) is None


# ── The page ───────────────────────────────────────────────────────────


def _with_model(env, **context):
    catalog = {"status": "ok", "model": _describe(), "stale": False}
    return _detail(env, catalog=catalog, **context)


def test_the_page_draws_the_tree_with_versions_descriptions_and_links(env):
    page = _with_model(env)

    assert 'href="/marketplace/theme"' in page
    assert "v0.13.0" in page
    assert "Public shell and design tokens" in page
    assert "Always included" in page and "Optional" in page


def test_the_page_words_each_group_like_the_configurator(env):
    page = _with_model(env)
    captcha = page.split(">captcha<", 1)[1].split("</p>", 1)[0]
    session = page.split(">session<", 1)[1].split("</p>", 1)[0]
    feeds = page.split(">feeds<", 1)[1].split("</p>", 1)[0]

    assert "Exclusive group. Pick one at most." in captcha
    assert "exactly" not in captcha
    assert "Exclusive group. Pick exactly one." in session
    assert "Pick any number, or none." in feeds


def test_the_rules_read_as_sentences_with_the_names_as_code(env):
    page = _with_model(env)

    assert (
        '<code class="store-code">theme</code> needs <code class="store-code">settings</code>'
        in page
    )
    assert "&lt;code" not in page


def test_the_page_says_which_optional_features_every_product_has(env):
    page = _with_model(env)

    assert "Optional in the model, yet in every product" in page
    assert (
        '<code class="store-code">settings</code>, because '
        '<code class="store-code">theme</code> needs it.'
    ) in page
    assert "In every product" in page


def test_the_page_warns_about_features_the_marketplace_does_not_list(env):
    page = _with_model(env)

    assert "Not in the marketplace yet" in page
    assert '<code class="store-code">ghost</code>' in page


def test_no_warning_when_every_feature_is_published(env):
    model = _describe()
    model["unpublished"] = []
    page = _detail(env, catalog={"status": "ok", "model": model, "stale": False})

    assert "Not in the marketplace yet" not in page


def test_an_index_behind_the_registry_is_said_on_the_page(env):
    model = _describe()
    page = _detail(env, catalog={"status": "ok", "model": model, "stale": True})

    assert "still describes an earlier version" in page


def test_without_the_index_the_page_still_shows_every_version(env):
    page = _detail(env)

    assert "cannot be shown right now" in page
    assert "splreg-tree" not in page
    assert "10.5281/zenodo.21954373" in page
    assert "files/raw/demo_spl.uvl/" in page


def test_a_line_the_index_has_not_caught_up_with_says_so(env):
    page = _detail(
        env, catalog={"status": "not_indexed", "model": None, "stale": False}
    )

    assert "does not describe this line yet" in page


def test_the_start_block_shows_the_command_split_for_a_phone(env):
    page = _detail(env)

    assert "Start a product" in page
    assert (
        '<span class="store-cmd__part">10.5281/</span><span class="store-cmd__part">zenodo.21954373</span>'
        in page
    )
    assert (
        'data-copy="splent product:create my_app --spl demo_spl --spl-doi 10.5281/zenodo.21954373"'
        in page
    )
    assert "Choose its features in the configurator" in page


def test_no_start_block_for_a_line_with_nothing_published(env):
    page = _detail(env, start_command=None, configure_url=None)

    assert "Start a product" not in page


# ── Versions ───────────────────────────────────────────────────────────


def test_each_version_links_its_dataset_and_its_file(env):
    page = _detail(env)

    assert 'href="https://www.uvlhub.io/doi/10.5281/zenodo.21954373/"' in page
    assert (
        'href="https://www.uvlhub.io/doi/10.5281/zenodo.21954373/files/raw/demo_spl.uvl/"'
        in page
    )


def test_a_published_release_that_could_not_be_read_back_is_not_verified_not_failed(
    env,
):
    page = _detail(env, releases=[_release(2, verification="unknown")])

    assert "Not verified" in page
    assert "Outcome unknown" not in page
    assert 'class="splreg__tag splreg__tag--bad"' not in page


@pytest.mark.parametrize(
    "verification, label",
    [
        ("match", "Verified, identical"),
        ("mismatch", "Different from what was sent"),
        ("pending", "Not verified"),
        ("imported", "Imported"),
    ],
)
def test_every_verification_has_its_own_words(env, verification, label):
    page = _detail(env, releases=[_release(2, verification=verification)])

    assert label in page


def test_a_publication_that_never_reported_back_still_says_so(env):
    page = _detail(
        env, releases=[_release(3, doi="", state="unknown", verification="unknown")]
    )

    assert "Outcome unknown" in page
    assert "never reported back" in page


def test_the_current_version_is_marked(env):
    page = _detail(env, spl=_spl(latest_version=2))

    row = page.split('data-label="Version"', 1)[1].split("</td>", 1)[0]
    assert "Current" in row


def test_the_verification_labels_are_their_own_set(monkeypatch):
    monkeypatch.setattr(routes, "_", lambda text: text)

    checks = routes._verification_labels()
    states = routes._state_labels()

    assert checks["unknown"] == "Not verified"
    assert states["unknown"] == "Outcome unknown"
    assert "match" not in states


def test_dates_are_shown(env):
    page = _detail(env, releases=[_release(2)])

    assert datetime(2026, 8, 15, 17, 3).strftime("%Y-%m-%d %H:%M") in page


def test_owner_falls_back_to_the_marketplace(env):
    page = _detail(env, owner="")

    assert "The marketplace" in page


def test_a_line_page_works_in_a_plain_base_template(env):
    page = _with_model(env, layout="base_template.html", public_shell=False)

    assert page.count("<h1") == 1
    assert "splreg-tree" in page


def test_icons_are_inline_svg_and_hidden_from_readers(env):
    page = _with_model(env)

    assert 'class="store-icon"' in page
    assert 'aria-hidden="true"' in page
