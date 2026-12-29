"""The registry over HTTP.

Six JSON endpoints and one page. Publishing, following a publication and
listing a feature carry a splent token; the rest are public, because the
splent CLI and the marketplace index builder read them, and neither of those
has an account.

Nothing in here decides policy. Every refusal comes out of the service as a
RegistryError carrying its own status code, so the rules live in exactly one
place.
"""

import re

from flask import current_app, g, jsonify, render_template, request, url_for
from flask_babel import gettext as _

from splent_io.splent_feature_apikeys.decorators import require_token
from splent_io.splent_feature_spl_registry import spl_registry_bp, uvlhub
from splent_io.splent_feature_spl_registry.services import RegistryError
from splent_framework.services.service_locator import get_all_services, service_proxy

registry_service = service_proxy("SplRegistryService")
listing_service = service_proxy("FeatureListingService")

# The scope apikeys grants for writing to the registry. Reading needs none:
# the listings are public.
WRITE_SCOPE = "write_spl"

# RFC 7240. A client that sends it gets 202 as soon as the release is reserved
# and follows it at the status URL. A client that does not, which is every
# splent CLI older than this feature, gets the answer it always got.
PREFER_ASYNC = "respond-async"

# The product name the "start a product" command uses, the configurator's own
# default, so the two pages hand out the same recipe.
START_PRODUCT_NAME = "my_app"
# Values that end up in a command a person pastes into a shell: only a plain
# line name and a plain DOI, never anything a shell would read as more.
_SPL_NAME_RE = re.compile(r"[a-z][a-z0-9_]*")
_DOI_RE = re.compile(r"10\.\d{4,9}/[A-Za-z0-9._/:-]+")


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


def _feature_link():
    """How to link a feature to its marketplace page, or None without one."""
    if "marketplace.detail" not in current_app.view_functions:
        return None
    return lambda short: url_for("marketplace.detail", short=short)


def _line_products(spl) -> list[dict]:
    """The products built from this line, each with the page it leads to.

    The marketplace knows them, from its index. Like the links above, they
    are there only when the product installs a marketplace that lists them.
    """
    if "marketplace.product" not in current_app.view_functions:
        return []
    service = get_all_services(current_app).get("MarketplaceService")
    if service is None or not hasattr(service, "products_of_line"):
        return []
    return [
        {
            "name": product["name"],
            "url": url_for("marketplace.product", name=product["name"]),
        }
        for product in service().products_of_line(spl.name)
    ]


def _line_release(spl) -> dict | None:
    """The newest release of the line and the page of them all, when the
    product installs a marketplace whose index has releases."""
    if "marketplace.releases" not in current_app.view_functions:
        return None
    service = get_all_services(current_app).get("MarketplaceService")
    if service is None or not hasattr(service, "releases_of_line"):
        return None
    releases = service().releases_of_line(spl.name)
    if not releases:
        return None
    return {
        "version": releases[0]["version"],
        "url": url_for("marketplace.releases", name=spl.name),
    }


def start_command(spl) -> str | None:
    """The command that creates a product on the line's latest release.

    None for a line with no published model, which a new product could not
    fetch, and for anything that would not be one plain word in a shell.
    """
    doi = (spl.latest_doi or "").strip()
    if not _SPL_NAME_RE.fullmatch(spl.name or "") or not _DOI_RE.fullmatch(doi):
        return None
    return (
        f"splent product:create {START_PRODUCT_NAME} --spl {spl.name} --spl-doi {doi}"
    )


def _model_links(spl, doi: str, filename: str) -> dict:
    """Where one published model can be read: its dataset page and its file."""
    if not _DOI_RE.fullmatch(doi or ""):
        return {"dataset": None, "file": None}
    mirror = spl.uvl_mirror or ""
    return {
        "dataset": uvlhub.dataset_url_for(mirror, doi),
        "file": uvlhub.raw_url_for(mirror, doi, filename) if filename else None,
    }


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


def _prefers_async() -> bool:
    """Whether the request carries ``Prefer: respond-async``."""
    preferences = request.headers.get("Prefer", "")
    return any(
        part.split("=", 1)[0].strip().lower() == PREFER_ASYNC
        for part in preferences.replace(";", ",").split(",")
    )


def _status_url(name: str, version) -> str:
    return url_for("spl_registry.api_release_status", name=name, version=version)


@spl_registry_bp.route("/api/v1/spls/<name>/releases", methods=["POST"])
@require_token(WRITE_SCOPE)
def api_create_release(name):
    """Publish a product line, or a new version of one.

    The developer sends one .uvl file and their splent token. They never hold
    UVLHub credentials and never name a UVLHub dataset: the marketplace relays
    with its own key, onto the dataset recorded for this line.

    With ``Prefer: respond-async`` the answer is 202 the moment the release is
    reserved, with a ``Location`` to follow it at, and UVLHub is called in the
    background.
    """
    background = _prefers_async()
    try:
        result = registry_service.publish_release(
            name,
            request.files,
            g.api_user,
            description=request.form.get("description"),
            background=background,
        )
    except RegistryError as exc:
        return _error(exc)
    if result.get("version"):
        result["status_url"] = _status_url(name, result["version"])
    if result.get("accepted"):
        response = jsonify(result)
        response.headers["Location"] = result["status_url"]
        response.headers["Preference-Applied"] = PREFER_ASYNC
        return response, 202
    return jsonify(result), 200 if result.get("idempotent") else 201


@spl_registry_bp.route("/api/v1/spls/<name>/releases/<int:version>", methods=["GET"])
@require_token(WRITE_SCOPE)
def api_release_status(name, version):
    """How one publication stands, for the developer who sent it.

    Behind the token that publishes, because asking about a release that never
    reported back makes the registry go and look for it on UVLHub, and that is
    spent on the marketplace's key.
    """
    try:
        result = registry_service.release_status(name, version, g.api_user)
    except RegistryError as exc:
        return _error(exc)
    result["status_url"] = _status_url(name, version)
    return jsonify(result), 200


# =====================================================================
# FEATURE LISTINGS, read by the index builder
# =====================================================================


@spl_registry_bp.route("/api/v1/features", methods=["GET"])
def api_list_features():
    """Every feature repository developers listed here, for the index builder."""
    return jsonify(listing_service.index_payload()), 200


@spl_registry_bp.route("/api/v1/features", methods=["POST"])
@require_token(WRITE_SCOPE)
def api_list_feature():
    """List a feature repository, sent as ``{"repository": "host/org/name"}``.

    201 when it is new, 200 when it was already listed. Either way the index
    picks it up on its next build, from the repository's own contract.
    """
    body = request.get_json(silent=True) or {}
    try:
        listing, created = listing_service.list_feature(
            body.get("repository"), g.api_user
        )
    except RegistryError as exc:
        return _error(exc)
    return jsonify(listing), 201 if created else 200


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
        checks=_verification_labels(),
        latest_links=_model_links(spl, spl.latest_doi, spl.latest_file),
        release_links={
            release.id: _model_links(spl, release.doi, release.filename)
            for release in releases
        },
        start_command=start_command(spl),
        products=_line_products(spl),
        line_release=_line_release(spl),
        catalog=registry_service.catalog_model(spl, _feature_link()),
    )


def _state_labels() -> dict:
    """User visible wording for the stored state names of a line or a release."""
    return {
        "reserved": _("In progress"),
        "published": _("Published"),
        "failed": _("Refused"),
        "unknown": _("Outcome unknown"),
        "draft": _("Draft"),
        "blocked": _("Blocked"),
    }


def _verification_labels() -> dict:
    """What the read back after publishing found, for a published release.

    Its own wording on purpose. It used to share the state labels, and both
    vocabularies have an "unknown": a published release whose file simply
    could not be read back then read "Outcome unknown", as if the publication
    itself had failed. A check that did not run, or could not finish, says
    nothing against the release.
    """
    return {
        "pending": _("Not verified"),
        "unknown": _("Not verified"),
        "match": _("Verified, identical"),
        "mismatch": _("Different from what was sent"),
        "imported": _("Imported"),
    }
