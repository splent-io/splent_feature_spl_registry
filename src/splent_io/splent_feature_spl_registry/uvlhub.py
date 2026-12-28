"""The marketplace's client for UVLHub.

This module is the ONLY place in the workspace that reads UVLHUB_API_KEY on the
server side, from app.config, where the framework resolves it as a secret. Developers never hold a UVLHub key and never learn UVLHub is
involved: they authenticate to the marketplace with a splent token, and the
marketplace relays with its own single key.

The call shape is lifted from ``splent_cli/commands/spl/spl_publish.py``
(``_api_upload``, ``_api_publish``, ``_api_new_version``, ``_api_lookup_doi``
and the byte for byte verification) so the two codebases read alike. The one
change that matters is the error model.

The CLI raised a single ClickException for everything. Here a failure is split
in two, because the caller has to write down which one happened:

``UvlhubRejected``
    UVLHub answered, and the answer was a refusal. Nothing was minted. Safe to
    retry once the cause is fixed.

``UvlhubUnavailable``
    No answer, a timeout, or a body that could not be read. If this comes back
    from the publish step, a DOI MAY have been minted and there is no way to
    tell from here. Never presented to a developer as safe to retry.

The key never appears in an exception message, a log line or a response body:
everything that leaves this module is either a UVLHub message or one written
here.
"""

from __future__ import annotations

import logging

import requests
from flask import current_app

logger = logging.getLogger(__name__)

DEFAULT_BASE_URL = "https://www.uvlhub.io"
DEFAULT_TIMEOUT = 60
# The two calls that mint a DOI wait on Zenodo, and a new version is six
# Zenodo calls in a row on UVLHub's side. They run in the background, so they
# can afford to wait for an answer rather than give up on one that is coming.
DEFAULT_PUBLISH_TIMEOUT = 600
# UVLHub's own cap on a UVL payload, which it enforces on upload. Mirrored so
# the marketplace refuses locally exactly what the other side would refuse
# remotely.
UVL_MAX_BYTES = 1 * 1024 * 1024


class UvlhubError(Exception):
    """Base for every failure of the relay."""


class UvlhubNotConfigured(UvlhubError):
    """No API key is configured, so the marketplace cannot publish at all."""


class UvlhubRejected(UvlhubError):
    """UVLHub answered with a refusal. Determinate: nothing was minted."""

    def __init__(self, message: str, status_code: int | None = None):
        self.status_code = status_code
        super().__init__(message)


class UvlhubUnavailable(UvlhubError):
    """UVLHub could not be reached or answered something unreadable.

    Indeterminate. If raised by publish() or new_version(), the caller must
    assume a DOI may exist.
    """


class UvlhubPending(UvlhubUnavailable):
    """UVLHub took the model and has not published it yet.

    A curator has to approve it first, or it is being published already.
    Either way the DOI comes later and without this side asking again, so a
    second copy sent meanwhile would end with a DOI of its own.
    """


#: What UVLHub answers, below 500, for a model that it holds and may publish
#: later. Every other refusal below 500 leaves nothing behind.
PENDING_CODES = ("publication_under_review", "publication_in_progress")


def base_url() -> str:
    """The UVLHub instance this marketplace publishes to."""
    configured = (current_app.config.get("UVLHUB_URL") or "").strip()
    return (configured or DEFAULT_BASE_URL).rstrip("/")


def api_key() -> str:
    """The marketplace's UVLHub key, as the framework resolved it.

    Declared ``type = "secret"``, so every listing of the configuration
    masks it and no committed file may hold it.
    """
    return str(current_app.config.get("UVLHUB_API_KEY") or "").strip()


def is_configured() -> bool:
    return bool(api_key())


def timeout() -> int:
    return int(current_app.config.get("SPL_REGISTRY_UVLHUB_TIMEOUT", DEFAULT_TIMEOUT))


def publish_timeout() -> int:
    """How long the two calls that mint a DOI may take.

    Longer than every other call on purpose. Giving up early does not stop
    UVLHub: it carries on and mints the DOI anyway, and the release is left
    undetermined until somebody finds it. Waiting is what avoids that.
    """
    return int(
        current_app.config.get(
            "SPL_REGISTRY_UVLHUB_PUBLISH_TIMEOUT", DEFAULT_PUBLISH_TIMEOUT
        )
    )


def _headers() -> dict:
    key = api_key()
    if not key:
        raise UvlhubNotConfigured(
            "This marketplace has no UVLHub credentials configured."
        )
    # UVLHub authenticates with X-API-Key, not a Bearer token.
    return {"X-API-Key": key}


def _answer_body(response) -> dict:
    """What UVLHub answered, or nothing when it is not a JSON object."""
    try:
        data = response.json()
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _server_message(response) -> str:
    """The human readable part of a UVLHub error response."""
    data = _answer_body(response)
    # Where both come, ``error`` is the code and ``message`` the sentence.
    keys = ("error", "message", "detail")
    if data.get("message") and data.get("error") == data.get("code"):
        keys = ("message",)
    for key in keys:
        if data.get(key):
            return str(data[key])[:500]
    text = (getattr(response, "text", "") or "").strip()
    return text[:300] if text else f"HTTP {response.status_code}"


def _check_response(response, action: str, irreversible: bool = False) -> dict:
    """Return the JSON body, or raise the right kind of failure.

    A 4xx is a refusal UVLHub decided on before doing anything, so it is
    determinate, except for the two that say the DOI comes later
    (``PENDING_CODES``): a hub that reviews what it publishes answers 423 and
    mints the DOI the day a curator approves it. A 2xx whose body cannot be read is NOT: the work may well have
    been done, and only the report of it was lost.

    Neither is a 5xx on a call that mints a DOI. A proxy in front of UVLHub
    answers 504 when IT stops waiting, while UVLHub carries on and mints the
    DOI, and UVLHub itself can fail after Zenodo has already published. Calling
    that a refusal would free the same bytes to be sent again and mint a second
    permanent DOI, so it is reported as unavailable instead, and the release
    stays undetermined until the DOI is found or ruled out. The one 5xx that
    is a refusal is the one that says so, with ``"minted": false``.
    """
    said = _answer_body(response)
    if irreversible and said.get("code") in PENDING_CODES:
        raise UvlhubPending(_server_message(response))
    if irreversible and response.status_code >= 500 and said.get("minted") is not False:
        raise UvlhubUnavailable(
            f"UVLHub answered the {action} with HTTP {response.status_code}, "
            "which does not say whether a DOI was minted: "
            f"{_server_message(response)}"
        )
    if response.status_code not in (200, 201):
        raise UvlhubRejected(
            f"UVLHub rejected the {action}: {_server_message(response)}",
            response.status_code,
        )
    try:
        data = response.json()
    except ValueError:
        raise UvlhubUnavailable(
            f"UVLHub answered the {action} with something that is not JSON."
        )
    if not isinstance(data, dict):
        raise UvlhubUnavailable(f"UVLHub answered the {action} unexpectedly.")
    return data


def _request(
    method: str,
    path: str,
    action: str,
    irreversible: bool = False,
    wait: int | None = None,
    **kwargs,
) -> dict:
    url = f"{base_url()}{path}"
    try:
        response = requests.request(
            method, url, headers=_headers(), timeout=wait or timeout(), **kwargs
        )
    except requests.RequestException as exc:
        # No answer at all. The request may still have been executed on the
        # other side, which is exactly why the caller has to have written the
        # release row down first.
        raise UvlhubUnavailable(f"Could not reach UVLHub: {exc}") from exc
    return _check_response(response, action, irreversible)


# ── The calls the relay makes ─────────────────────────────────────────


def upload(
    uvl_bytes: bytes,
    filename: str,
    title: str,
    description: str,
    authors: list[dict] | None = None,
) -> dict:
    """POST /api/v1/datasets/upload — create a draft dataset holding the UVL.

    ``authors`` is UVLHub's optional credit list. It is how the marketplace
    publishes with its own key while the dataset is attributed to the real
    developer, and it is built server side from the publisher's profile,
    never from a request field.
    """
    import json

    data = {"title": title, "description": description}
    if authors:
        data["authors"] = json.dumps(authors)
    return _request(
        "POST",
        "/api/v1/datasets/upload",
        "upload",
        data=data,
        files={"uvl_file": (filename, uvl_bytes)},
    )


def publish(dataset_id) -> dict:
    """POST /api/v1/datasets/<id>/publish — mints the DOI. IRREVERSIBLE."""
    return _request(
        "POST",
        f"/api/v1/datasets/{dataset_id}/publish",
        "publish",
        irreversible=True,
        wait=publish_timeout(),
    )


def new_version(dataset_id, uvl_bytes: bytes, filename: str) -> dict:
    """POST /api/v1/datasets/<id>/new-version — mints a DOI. IRREVERSIBLE."""
    return _request(
        "POST",
        f"/api/v1/datasets/{dataset_id}/new-version",
        "new version",
        irreversible=True,
        wait=publish_timeout(),
        files={"file": (filename, uvl_bytes)},
    )


def lookup_doi(doi: str) -> dict:
    """GET /api/v1/datasets/doi/<doi> — resolve a DOI to its dataset."""
    return _request("GET", f"/api/v1/datasets/doi/{doi}", "DOI lookup")


def versions(dataset_id) -> dict:
    """GET /api/v1/datasets/<id>/versions — every version of a dataset.

    Takes the id of any version and answers the whole lineage, oldest first,
    each entry with its own dataset id and DOI. It is how a publication that
    never reported back is found afterwards: whatever UVLHub minted for it is
    in this list.
    """
    return _request("GET", f"/api/v1/datasets/{dataset_id}/versions", "versions")


# ── Reading the answer ────────────────────────────────────────────────


def pick_remote_file(files, local_name: str) -> tuple[str, str | None]:
    """(name, raw_url) of the real remote file in UVLHub's files list.

    UVLHub may rename the upload (secure_filename, collision suffixes), so the
    name the server reports is the one the registry has to point at, not the
    one that was sent.
    """
    if not isinstance(files, list) or not files:
        raise UvlhubUnavailable("UVLHub did not report the published files.")
    entries = [f for f in files if isinstance(f, dict) and f.get("name")]
    if not entries:
        raise UvlhubUnavailable("UVLHub did not report the published file name.")
    chosen = next(
        (f for f in entries if f["name"] == local_name),
        next((f for f in entries if str(f["name"]).endswith(".uvl")), entries[0]),
    )
    raw_url = chosen.get("raw_url")
    return str(chosen["name"]), raw_url if isinstance(raw_url, str) else None


# A pointer names its mirror the way metadata.toml does, "uvlhub.io", and that
# host answers every page with a redirect to www. Links go straight there.
MIRROR_HOSTS = {"uvlhub.io": "www.uvlhub.io"}


def _mirror_host(mirror: str) -> str:
    host = (mirror or "uvlhub.io").strip().rstrip("/")
    host = MIRROR_HOSTS.get(host, host)
    if not host.startswith(("http://", "https://")):
        host = f"https://{host}"
    return host


def raw_url_for(mirror: str, doi: str, filename: str) -> str:
    """The public download URL of a published file, built from the pointer."""
    return f"{_mirror_host(mirror)}/doi/{doi}/files/raw/{filename}/"


def dataset_url_for(mirror: str, doi: str) -> str:
    """The public page of the dataset a DOI was minted for."""
    return f"{_mirror_host(mirror)}/doi/{doi}/"


def fetch_published(url: str) -> bytes:
    """Download a published raw file for verification.

    Unauthenticated on purpose: this checks what the WORLD can see behind the
    DOI, which is the only thing worth verifying. Redirects are followed
    because a DOI mapping may bounce to the versioned dataset.
    """
    try:
        response = requests.get(url, timeout=timeout(), allow_redirects=True)
    except requests.RequestException as exc:
        raise UvlhubUnavailable(f"The verification download failed: {exc}") from exc
    if response.status_code != 200:
        raise UvlhubUnavailable(
            f"UVLHub answered {response.status_code} for the published file."
        )
    return response.content
