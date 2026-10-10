"""The public page of a product line, rendered without a database.

The rehearsal of the marketplace found the page broken on a phone (the DOI
wrapped one character per line and the last column was cut with no way to
reach it) and dressed in a look of its own: a monospace title in a narrower
column, no hero, no way on to the configurator, and a 404 that looked like
nothing else in the product. These tests render the real templates over two
stand-in layouts, the theme's public shell and a product's plain base
template, because the page has to work in both.
"""

from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from flask import Flask
from jinja2 import ChoiceLoader, DictLoader, Environment, FileSystemLoader

from splent_io.splent_feature_spl_registry import routes

TEMPLATES = Path(__file__).resolve().parents[2] / "templates"

# The two layouts a product can hand the page. The public shell has a hero
# slot and honours noindex, as the theme's public_base.html does. The plain
# base template has neither, like a product built without the theme.
LAYOUTS = {
    "public_base.html": (
        "<title>{% block title %}{% endblock %}</title>"
        "{% if noindex | default(false) %}<meta name=robots content=noindex>{% endif %}"
        "{% block head %}{% endblock %}"
        "<div id=hero>{% block hero %}{% endblock %}</div>"
        "<main>{% block content %}{% endblock %}</main>"
    ),
    "base_template.html": (
        "<title>{% block title %}{% endblock %}</title>"
        "{% block head %}{% endblock %}"
        "<main>{% block content %}{% endblock %}</main>"
    ),
}


def page_env() -> Environment:
    """The templates with gettext installed the way Flask-Babel installs it.

    Newstyle, so a translated sentence escapes the values put into it and
    keeps the markup of a value that is already markup, which is how the page
    puts a feature name in code inside a translated rule.
    """
    environment = Environment(
        loader=ChoiceLoader([FileSystemLoader(str(TEMPLATES)), DictLoader(LAYOUTS)]),
        autoescape=True,
        extensions=["jinja2.ext.i18n"],
    )
    environment.install_null_translations(newstyle=True)
    return environment


@pytest.fixture
def env():
    return page_env()


def _spl(**fields):
    values = {
        "name": "demo_spl",
        "description": "A line for the tests",
        "latest_version": 2,
        "latest_doi": "10.5281/zenodo.21954373",
        "latest_file": "demo_spl.uvl",
        "uvl_mirror": "uvlhub.io",
        "state": "published",
    }
    values.update(fields)
    return SimpleNamespace(**values)


def _release(
    version, doi="10.5281/zenodo.21954373", state="published", verification="match"
):
    return SimpleNamespace(
        id=version,
        version=version,
        doi=doi,
        filename="demo_spl.uvl" if doi else "",
        state=state,
        verification=verification,
        completed_at=datetime(2026, 8, 15, 17, 3),
        created_at=datetime(2026, 8, 15, 17, 0),
    )


def _links(doi, filename="demo_spl.uvl"):
    if not doi:
        return {"dataset": None, "file": None}
    return {
        "dataset": f"https://www.uvlhub.io/doi/{doi}/",
        "file": f"https://www.uvlhub.io/doi/{doi}/files/raw/{filename}/",
    }


def _detail(env, layout="public_base.html", **context):
    values = {
        "layout": layout,
        "public_shell": layout == "public_base.html",
        "spl": _spl(),
        "releases": [_release(2), _release(1, doi="")],
        "publishers": {2: "drorganvidez"},
        "owner": "drorganvidez",
        "labels": routes_labels(),
        "checks": checks_labels(),
        "configure_url": "/configurator/demo_spl",
        "lines_url": "/marketplace/spls",
        "latest_links": _links("10.5281/zenodo.21954373"),
        "release_links": {2: _links("10.5281/zenodo.21954373"), 1: _links("")},
        "start_command": (
            "splent product:create my_app --spl demo_spl "
            "--spl-doi 10.5281/zenodo.21954373"
        ),
        "catalog": {"status": "unavailable", "model": None, "stale": False},
    }
    values.update(context)
    return env.get_template("spl_registry/detail.html").render(**values)


def routes_labels():
    return {
        "reserved": "In progress",
        "published": "Published",
        "failed": "Refused",
        "unknown": "Outcome unknown",
        "draft": "Draft",
        "blocked": "Blocked",
    }


def checks_labels():
    return {
        "pending": "Not verified",
        "unknown": "Not verified",
        "match": "Verified, identical",
        "mismatch": "Different from what was sent",
        "imported": "Imported",
    }


def _not_found(env, layout="public_base.html", **context):
    values = {
        "layout": layout,
        "public_shell": layout == "public_base.html",
        "name": "no_such_spl",
        "noindex": True,
        "lines_url": "/marketplace/spls",
        "site": SimpleNamespace(name="SPLENT Marketplace"),
    }
    values.update(context)
    return env.get_template("spl_registry/not_found.html").render(**values)


# ── The releases table on a phone ───────────────────────────────────────


def test_a_doi_is_never_broken_at_any_character(env):
    page = _detail(env)

    assert "break-all" not in page
    assert "overflow-wrap: anywhere" not in page


def test_every_release_cell_names_its_column_for_the_stacked_layout(env):
    page = _detail(env)

    for label in (
        "Version",
        "DOI",
        "Date",
        "Published by",
        "Model file",
        "Verification",
    ):
        assert f'data-label="{label}"' in page


def test_a_narrow_screen_stacks_the_releases_instead_of_cutting_them(env):
    page = _detail(env)

    assert "@media (max-width: 40rem)" in page
    assert "attr(data-label)" in page


def test_the_wide_table_scrolls_inside_a_labelled_region(env):
    page = _detail(env)

    assert 'class="splreg__scroll" role="region"' in page
    assert 'tabindex="0"' in page


# ── The store's look ────────────────────────────────────────────────────


def test_the_public_shell_gets_the_name_in_its_hero(env):
    page = _detail(env)
    hero = page.split("<div id=hero>", 1)[1].split("</div>", 1)[0]

    assert "<h1" in hero and "demo_spl" in hero
    assert "store-hero" in hero
    assert "A line for the tests" in hero
    assert page.count("<h1") == 1


def test_the_title_is_no_longer_set_in_monospace(env):
    page = _detail(env)

    assert "splreg__name" not in page


def test_a_plain_base_template_still_shows_the_name(env):
    page = _detail(env, layout="base_template.html", public_shell=False)

    assert page.count("<h1") == 1
    assert "demo_spl" in page.split("<main>", 1)[1]


def test_the_page_offers_to_configure_the_line(env):
    page = _detail(env)

    assert 'href="/configurator/demo_spl"' in page
    assert "Configure this line" in page


def test_no_call_to_action_without_a_configurator(env):
    page = _detail(env, configure_url=None)

    assert "Configure this line" not in page


def test_the_content_sits_in_the_shared_container(env):
    page = _detail(env)

    assert 'class="container splreg"' in page


# ── The 404 ────────────────────────────────────────────────────────────


def test_the_404_names_only_itself_and_leaves_the_site_to_the_shell(env):
    """The theme's shell adds the site name to every public title, so a
    suffix written here would read twice ("... · Site · Site")."""
    page = _not_found(env)

    assert "<title>Product line not found</title>" in page


def test_the_page_names_only_the_line_and_leaves_the_site_to_the_shell(env):
    page = _detail(env)

    assert "<title>demo_spl</title>" in page


def test_the_404_tells_crawlers_to_leave_it(env):
    assert "noindex" in _not_found(env)


def test_the_404_leads_back_to_the_product_lines(env):
    page = _not_found(env)

    assert 'href="/marketplace/spls"' in page
    assert "See all product lines" in page
    assert "no_such_spl" in page


def test_the_404_leads_home_when_there_is_no_list(env):
    page = _not_found(env, lines_url=None)

    assert 'href="/"' in page
    assert "Back to the home page" in page


def test_the_404_renders_without_the_theme(env):
    page = _not_found(env, layout="base_template.html", public_shell=False, site=None)

    assert "<title>Product line not found</title>" in page
    assert "no_such_spl" in page


# ── Where the links point ──────────────────────────────────────────────


def _app(*endpoints):
    app = Flask(__name__)
    for endpoint in endpoints:
        rule = {
            "configurator.configure": "/configurator/<spl_name>",
            "marketplace.spls": "/marketplace/spls",
        }[endpoint]
        app.add_url_rule(rule, endpoint=endpoint, view_func=lambda **_: "")
    return app


def test_links_point_at_the_features_the_product_installs():
    app = _app("configurator.configure", "marketplace.spls")
    with app.test_request_context():
        links = routes._page_links(_spl())

    assert links == {
        "configure_url": "/configurator/demo_spl",
        "lines_url": "/marketplace/spls",
    }


def test_no_links_to_features_the_product_lacks():
    with _app().test_request_context():
        links = routes._page_links(_spl())

    assert links == {"configure_url": None, "lines_url": None}


def test_an_unpublished_line_has_nothing_to_configure():
    app = _app("configurator.configure")
    with app.test_request_context():
        links = routes._page_links(_spl(latest_doi=""))

    assert links["configure_url"] is None


def test_the_404_has_no_line_to_configure():
    app = _app("configurator.configure", "marketplace.spls")
    with app.test_request_context():
        links = routes._page_links(None)

    assert links == {"configure_url": None, "lines_url": "/marketplace/spls"}
