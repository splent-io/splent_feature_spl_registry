"""The registry over HTTP.

Three JSON endpoints and one page. The publishing one carries a splent token;
the rest are public, because the splent CLI and the marketplace index builder
read them, and neither of those has an account.

Nothing in here decides policy. Every refusal comes out of the service as a
RegistryError carrying its own status code, so the rules live in exactly one
place.
"""

from flask import current_app, g, jsonify, render_template, request, url_for
from flask_babel import gettext as _

from splent_io.splent_feature_apikeys.decorators import require_token
from splent_io.splent_feature_spl_registry import spl_registry_bp
from splent_io.splent_feature_spl_registry.services import RegistryError
from splent_framework.services.service_locator import service_proxy

registry_service = service_proxy("SplRegistryService")

# The scope apikeys grants for writing to the registry. Reading needs none:
# the listings are public.
WRITE_SCOPE = "write_spl"


def _error(exc: RegistryError):
    response = jsonify(exc.to_payload())
    if "retry_after" in exc.extra:
        response.headers["Retry-After"] = str(int(exc.extra["retry_after"]))
    return response, exc.status


def _layout() -> str:
    """The base template to extend, whichever this product happens to ship.

    The marketplace dresses its public pages with the theme's public_base.html.
    A product built without the theme still has its own base_template.html and
    the page renders there too, rather than making this feature depend on a
    shared feature it does not otherwise need.
    """
    try:
        current_app.jinja_env.get_template("public_base.html")
        return "public_base.html"
    except Exception:  # noqa: BLE001 - any resolution failure means fall back
        return "base_template.html"


def _page_links(spl) -> dict:
    """Where the public page can send a reader next, in this product.

    Both targets belong to other features, so each link exists only when the
    product installs the feature that answers it: the configurator for "set up
    a product from this line", the marketplace for the list of every line.
    Nothing here imports either of them. A line with no published model has
    nothing for the configurator to read, so it gets no such link, and neither
    does a 404, which has no line at all.
    """
    views = current_app.view_functions
    configure_url = None
    if spl is not None and spl.latest_doi and "configurator.configure" in views:
        configure_url = url_for("configurator.configure", spl_name=spl.name)
    lines_url = url_for("marketplace.spls") if "marketplace.spls" in views else None
    return {"configure_url": configure_url, "lines_url": lines_url}


# =====================================================================
# PUBLIC API, read by the splent CLI and the index builder
# =====================================================================


@spl_registry_bp.route("/api/v1/spls", methods=["GET"])
def api_list_spls():
    """Every product line the marketplace knows about.

    Carries everything a metadata.toml carried: the name, the description and
    the UVL pointer as {mirror, doi, file}. That is the whole reason it is
    public and unauthenticated.
    """
    return jsonify(registry_service.index_payload()), 200


@spl_registry_bp.route("/api/v1/spls/<name>", methods=["GET"])
def api_get_spl(name):
    """One product line, with its release history.

    Only a listed line. A line an administrator has withdrawn answers exactly
    what a name nobody registered answers, here and on the publishing endpoint
    alike, so neither can be walked to discover the other's secrets.
    """
    try:
        spl = registry_service.require_public_by_name(name)
    except RegistryError as exc:
        return _error(exc)
    return jsonify(registry_service.detail_payload(spl)), 200


# =====================================================================
# PUBLISHING, with a splent token and never a UVLHub one
# =====================================================================


@spl_registry_bp.route("/api/v1/spls/<name>/releases", methods=["POST"])
@require_token(WRITE_SCOPE)
def api_create_release(name):
    """Publish a product line, or a new version of one.

    The developer sends one .uvl file and their splent token. They never hold
    UVLHub credentials and never name a UVLHub dataset: the marketplace relays
    with its own key, onto the dataset recorded for this line.
    """
    try:
        result = registry_service.publish_release(
            name,
            request.files,
            g.api_user,
            description=request.form.get("description"),
        )
    except RegistryError as exc:
        return _error(exc)
    return jsonify(result), 200 if result.get("idempotent") else 201


# =====================================================================
# PUBLIC PAGE
# =====================================================================


@spl_registry_bp.route("/marketplace/spls/<name>", methods=["GET"])
def detail(name):
    """Every release of one product line, with its version, DOI, date and
    publisher."""
    spl = registry_service.get_public_by_name(name)
    layout = _layout()
    # The theme's shell has a hero slot above the content; a plain base
    # template does not, so there the heading stays inside the content.
    public_shell = layout == "public_base.html"
    if spl is None:
        # noindex: the shell then tells crawlers to drop the address and
        # derives no breadcrumb from it, as it does for its own 404.
        return (
            render_template(
                "spl_registry/not_found.html",
                layout=layout,
                public_shell=public_shell,
                noindex=True,
                name=name,
                **_page_links(None),
            ),
            404,
        )
    releases = registry_service.releases_for(spl)
    return render_template(
        "spl_registry/detail.html",
        layout=layout,
        public_shell=public_shell,
        **_page_links(spl),
        spl=spl,
        releases=releases,
        publishers={
            release.id: registry_service.publisher_label(release.published_by)
            for release in releases
        },
        owner=registry_service.publisher_label(spl.owner),
        labels=_state_labels(),
    )


def _state_labels() -> dict:
    """User visible wording for the stored state names."""
    return {
        "reserved": _("In progress"),
        "published": _("Published"),
        "failed": _("Refused"),
        "unknown": _("Outcome unknown"),
        "match": _("Verified"),
        "mismatch": _("Does not match"),
        "pending": _("Not checked"),
        "imported": _("Imported"),
        "draft": _("Draft"),
        "blocked": _("Blocked"),
    }
