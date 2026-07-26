"""The registry, and the relay to UVLHub.

The publishing path is the whole point of this feature, and its order is not
negotiable:

    validate  ->  authorise  ->  count quotas  ->  RESERVE the release row
              ->  call UVLHub  ->  settle the row  ->  verify

The reservation happens before the irreversible call, never after. Recording
the outcome afterwards reads more naturally and is wrong: if the publish call
times out, a process that has written nothing down cannot tell whether a DOI
was minted, so the only honest thing it can say to the developer is "I do not
know", and the tempting thing it says instead is "try again", which mints a
second permanent DOI for the same model. With the row reserved first, a crash
leaves evidence, and the answer to "did this publish" is a SELECT.

Everything that reaches UVLHub is checked here first, in cost order, because
the marketplace holds ONE key for everybody and a rejected upload still spends
it.
"""

from __future__ import annotations

import hashlib
import logging
import re

from flask import current_app
from sqlalchemy.exc import IntegrityError
from werkzeug.utils import secure_filename

from splent_io.splent_feature_spl_registry import uvlhub
from splent_io.splent_feature_spl_registry.models import (
    DEFAULT_MIRROR,
    MAX_NAME_LENGTH,
    RELEASE_FAILED,
    RELEASE_PUBLISHED,
    RELEASE_RESERVED,
    RELEASE_UNKNOWN,
    SPL_BLOCKED,
    SPL_PUBLISHED,
    VERIFICATION_MATCH,
    VERIFICATION_MISMATCH,
    VERIFICATION_PENDING,
    VERIFICATION_UNKNOWN,
    Spl,
    utcnow,
)
from splent_io.splent_feature_spl_registry.repositories import (
    SplReleaseRepository,
    SplRepository,
)
from splent_io.splent_feature_spl_registry.uvl import UvlSyntaxError, parse_uvl_structure
from splent_framework.services.BaseService import BaseService
from splent_framework.services.service_locator import get_service_class

logger = logging.getLogger(__name__)

# The author put on a permanent DOI when the publishing developer's profile
# carries no name. Never a free text field from the request: a DOI is forever,
# and an author line a stranger can choose is an impersonation vector.
DEFAULT_AUTHOR = "SPLENT MARKETPLACE"

# An SPL name is the UVL root feature name, a URL segment and a directory name.
SPL_NAME = re.compile(r"^[a-z][a-z0-9_]{1,%d}$" % (MAX_NAME_LENGTH - 1))
# Only what is safe as a file name, and only .uvl.
UVL_FILENAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,254}$")

# Below this there is no model, whatever the bytes say.
MIN_UVL_BYTES = 8
# UVLHub's own cap, mirrored so nothing that would be refused there is sent.
MAX_UVL_BYTES = uvlhub.UVL_MAX_BYTES

MAX_DESCRIPTION_LENGTH = 2000
# How many times to step over a version number another publisher just took.
VERSION_RACE_RETRIES = 3


class RegistryError(Exception):
    """A refusal with an HTTP shape, so routes stay free of policy."""

    def __init__(self, code: str, message: str, status: int = 400, **extra):
        self.code = code
        self.message = message
        self.status = status
        self.extra = extra
        super().__init__(message)

    def to_payload(self) -> dict:
        return {"error": self.message, "code": self.code, **self.extra}


class ValidatedUvl:
    """A payload that has passed every local check, ready to forward."""

    __slots__ = ("content", "text", "filename", "sha256", "size", "structure")

    def __init__(self, content, text, filename, structure):
        self.content = content
        self.text = text
        self.filename = filename
        self.structure = structure
        self.size = len(content)
        self.sha256 = hashlib.sha256(content).hexdigest()

    @property
    def root(self) -> str:
        return self.structure["root"]


class SplRegistryService(BaseService):
    def __init__(self):
        super().__init__(SplRepository())
        self.releases = SplReleaseRepository()

    # ── Reading ───────────────────────────────────────────────────────

    def list_spls(self) -> list[Spl]:
        return self.repository.list_all()

    def get_by_name(self, name: str) -> Spl | None:
        return self.repository.get_by_name(name)

    def require_by_name(self, name: str) -> Spl:
        spl = self.repository.get_by_name(name)
        if spl is None:
            raise RegistryError(
                "unknown_spl", f"There is no product line called '{name}'.", 404
            )
        return spl

    def releases_for(self, spl: Spl):
        return self.releases.list_for_spl(spl.id)

    def index_payload(self) -> dict:
        """Everything the metadata.toml files used to carry, for everyone.

        This is what the splent CLI and the index builder read instead of
        walking splent_catalog, so it has to stand on its own.
        """
        spls = self.list_spls()
        return {"total": len(spls), "spls": [spl.to_summary() for spl in spls]}

    def detail_payload(self, spl: Spl) -> dict:
        payload = spl.to_summary()
        payload["owner"] = self.publisher_label(spl.owner)
        payload["releases"] = [
            release.to_dict(self.publisher_label(release.published_by))
            for release in self.releases_for(spl)
        ]
        return payload

    def publisher_label(self, user) -> str:
        """How to name a person publicly, without leaking their address.

        Falls back from the profile name to the local part of the email, never
        to the address itself: the listing of a published line is public.
        """
        if user is None:
            return ""
        profile_service = self._profile_service()
        if profile_service is not None:
            try:
                name = profile_service.display_name(user, default="")
                if name:
                    return name
            except Exception:  # noqa: BLE001 - a profile must not break a listing
                logger.exception("Could not resolve the display name of a publisher.")
        email = (getattr(user, "email", "") or "").strip()
        return email.split("@")[0]

    # ── Publishing ────────────────────────────────────────────────────

    def publish_release(self, name: str, files, user, description=None) -> dict:
        """Publish or version a product line. The one path that spends the key.

        ``files`` is the request's MultiDict of file parts, so the "exactly one
        file" rule is enforced here rather than trusted from the route.
        """
        self._require_publishing_enabled()
        name = self._clean_name(name)

        # Cheapest first: a bad payload never reaches authorisation, a quota
        # count or the network.
        payload = self.validate_upload(files)
        if payload.root != name:
            raise RegistryError(
                "root_mismatch",
                f"The UVL root feature is '{payload.root}' but the product line "
                f"is '{name}'. They have to be the same name.",
            )

        spl = self._resolve_target(name, user, description)
        self._check_quotas(spl, user)

        settled = self._existing_outcome(spl, payload)
        if settled is not None:
            return settled

        author = self.author_for(user)
        release = self._reserve(spl, payload, user, author)
        return self._forward_and_settle(spl, release, payload, author)

    # ── Validation, in cost order ─────────────────────────────────────

    def validate_upload(self, files) -> ValidatedUvl:
        """Everything that can be judged without leaving the process.

        The order is the cost order: the number of parts is a length, the file
        name is a regex, the size is an integer, the decode walks the bytes
        once and the parse walks the lines. Size is checked before the decode
        on purpose, because decoding untrusted length is what allocates.
        """
        parts = self._file_parts(files)
        if not parts:
            raise RegistryError(
                "no_file", "Attach the .uvl model as a file part named 'file'."
            )
        if len(parts) > 1:
            raise RegistryError(
                "too_many_files", "Send exactly one .uvl file, not several."
            )

        upload = parts[0]
        filename = self._clean_filename(getattr(upload, "filename", "") or "")

        content = upload.read()
        if not isinstance(content, bytes):  # pragma: no cover - defensive
            content = bytes(content or b"")

        if len(content) < MIN_UVL_BYTES:
            raise RegistryError(
                "too_small",
                f"The file holds {len(content)} bytes. A UVL model is at least "
                f"{MIN_UVL_BYTES}.",
            )
        if len(content) > MAX_UVL_BYTES:
            raise RegistryError(
                "too_large",
                f"The file is larger than the {MAX_UVL_BYTES // 1024} KB limit.",
                413,
            )

        try:
            text = content.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise RegistryError(
                "not_utf8",
                f"The model has to be UTF-8. It is not, at byte {exc.start}.",
            ) from exc

        try:
            structure = parse_uvl_structure(text)
        except UvlSyntaxError as exc:
            raise RegistryError("invalid_uvl", f"The model does not parse. {exc}")

        return ValidatedUvl(content, text, filename, structure)

    @staticmethod
    def _file_parts(files) -> list:
        """Every file part of the request, under either accepted name.

        Both names are counted together, so sending one part as 'file' and
        another as 'uvl_file' is two parts and is refused, rather than one of
        them being quietly ignored.
        """
        if files is None:
            return []
        if not hasattr(files, "getlist"):
            return list(files)
        return files.getlist("file") + files.getlist("uvl_file")

    def _clean_name(self, name) -> str:
        name = (name or "").strip()
        if not SPL_NAME.match(name):
            raise RegistryError(
                "invalid_name",
                "A product line name is lower case letters, digits and "
                "underscores, starting with a letter.",
            )
        return name

    def _clean_filename(self, raw: str) -> str:
        """A file name that is safe here, on UVLHub and on every disk between.

        Path separators are refused outright rather than stripped, so a caller
        that meant something by them finds out.
        """
        raw = (raw or "").strip()
        if not raw:
            raise RegistryError("bad_filename", "The file part has no name.")
        if "/" in raw or "\\" in raw or "\x00" in raw:
            raise RegistryError("bad_filename", "The file name cannot contain a path.")
        cleaned = secure_filename(raw)
        if not cleaned or not UVL_FILENAME.match(cleaned):
            raise RegistryError("bad_filename", f"'{raw}' is not usable as a file name.")
        if not cleaned.lower().endswith(".uvl"):
            raise RegistryError("bad_filename", "The model has to be a .uvl file.")
        return cleaned

    def _clean_description(self, description) -> str:
        text = (description or "").strip()
        if len(text) > MAX_DESCRIPTION_LENGTH:
            raise RegistryError(
                "invalid_description",
                f"The description is longer than {MAX_DESCRIPTION_LENGTH} characters.",
            )
        return text

    # ── Authorisation ─────────────────────────────────────────────────

    def _resolve_target(self, name: str, user, description) -> Spl:
        """The line being published to, claimed on the spot if it is new."""
        description = self._clean_description(description)
        spl = self.repository.get_by_name(name)

        if spl is None:
            owned = self.repository.count_for_owner(user.id)
            ceiling = int(current_app.config.get("SPL_REGISTRY_MAX_SPLS_PER_USER", 5))
            if owned >= ceiling:
                raise RegistryError(
                    "quota_exceeded",
                    f"You already own {owned} product lines, which is the limit.",
                    429,
                )
            try:
                return self.repository.create(
                    name=name, description=description, owner_id=user.id
                )
            except IntegrityError:
                # Two first publications of the same name raced. The unique
                # constraint picked a winner; read it and fall through to the
                # ownership check, which refuses the loser if it is not theirs.
                self.repository.session.rollback()
                spl = self.repository.get_by_name(name)
                if spl is None:  # pragma: no cover - the constraint said it exists
                    raise

        if spl.state == SPL_BLOCKED:
            raise RegistryError(
                "spl_blocked",
                f"'{spl.name}' is not accepting releases. Ask an administrator.",
                403,
            )
        if spl.owner_id is None:
            raise RegistryError(
                "no_owner",
                f"'{spl.name}' has no owner yet, so nobody can publish to it. "
                "Ask an administrator to assign one.",
                403,
            )
        if spl.owner_id != user.id:
            raise RegistryError(
                "not_owner", f"'{spl.name}' belongs to another developer.", 403
            )

        if description and description != (spl.description or ""):
            self.repository.update(spl.id, description=description)
        return spl

    def _require_publishing_enabled(self) -> None:
        if not current_app.config.get("SPL_REGISTRY_PUBLISHING_ENABLED", True):
            raise RegistryError(
                "publishing_disabled",
                "Publishing is paused on this marketplace right now. Reading "
                "the registry still works.",
                503,
            )
        if not uvlhub.is_configured():
            raise RegistryError(
                "publishing_disabled",
                "This marketplace has no publishing credentials configured.",
                503,
            )

    # ── Quotas, counted in SQL ────────────────────────────────────────

    def _check_quotas(self, spl: Spl, user) -> None:
        """Three ceilings, all counted in the database.

        Counting in SQL rather than in memory is what makes them mean anything:
        the marketplace runs several workers, and a per process counter would
        multiply every allowance below by the number of them.
        """
        hours = int(current_app.config.get("SPL_REGISTRY_QUOTA_WINDOW_HOURS", 24))
        checks = (
            (
                self.releases.count_recent(hours),
                current_app.config.get("SPL_REGISTRY_MAX_RELEASES_TOTAL", 100),
                "This marketplace has published all it can for now. Try later.",
            ),
            (
                self.releases.count_recent_for_user(user.id, hours),
                current_app.config.get("SPL_REGISTRY_MAX_RELEASES_PER_USER", 10),
                f"You have published as many releases as you can in {hours} hours.",
            ),
            (
                self.releases.count_recent_for_spl(spl.id, hours),
                current_app.config.get("SPL_REGISTRY_MAX_RELEASES_PER_SPL", 5),
                f"'{spl.name}' has had as many releases as it can in {hours} hours.",
            ),
        )
        for used, allowed, message in checks:
            if used >= int(allowed):
                raise RegistryError(
                    "quota_exceeded", message, 429, retry_after=hours * 3600
                )

    # ── Idempotency ───────────────────────────────────────────────────

    def _existing_outcome(self, spl: Spl, payload: ValidatedUvl):
        """What to answer when these exact bytes have been sent before.

        Identical content is never published twice. Depending on how the first
        attempt ended this returns the DOI it minted, refuses because the
        answer is not known yet, or returns None to let a failed attempt be
        tried again.
        """
        previous = self.releases.get_by_content(spl.id, payload.sha256)
        if previous is None:
            return None

        if previous.state == RELEASE_PUBLISHED:
            result = self._result(spl, previous)
            result["idempotent"] = True
            result["message"] = (
                "This exact model is already published. Nothing was sent to "
                "UVLHub and no new DOI was minted."
            )
            return result

        if previous.state == RELEASE_RESERVED:
            raise RegistryError(
                "release_in_flight",
                "A publication of this exact model is already under way. Wait "
                "for it to finish before sending it again.",
                409,
                version=previous.version,
            )

        if previous.state == RELEASE_UNKNOWN:
            raise RegistryError(
                "release_undetermined",
                "An earlier publication of this exact model did not report "
                "back, so it is not known whether a DOI was minted for it. "
                "Sending it again could mint a second permanent DOI for the "
                f"same model. An administrator has to settle release "
                f"{previous.version} first.",
                409,
                version=previous.version,
            )
        # RELEASE_FAILED: nothing was minted, so the same bytes may go again.
        return None

    # ── Reserve, forward, settle ──────────────────────────────────────

    def _reserve(self, spl: Spl, payload: ValidatedUvl, user, author: dict):
        """Write the release row BEFORE UVLHub is called.

        This is the ordering the whole design turns on. Once this returns there
        is a durable record that a publication of these bytes was started, so
        any outcome, including no outcome at all, is answerable afterwards.
        """
        previous = self.releases.get_by_content(spl.id, payload.sha256)
        for attempt in range(VERSION_RACE_RETRIES):
            version = self.releases.next_version(spl.id)
            try:
                if previous is not None:
                    # A failed attempt at these exact bytes. Re-arm it with a
                    # fresh version so releases stay in publication order.
                    return self.releases.update(
                        previous.id,
                        version=version,
                        state=RELEASE_RESERVED,
                        verification=VERIFICATION_PENDING,
                        detail="",
                        doi="",
                        uvlhub_dataset_id=None,
                        filename=payload.filename,
                        size_bytes=payload.size,
                        published_by_id=user.id,
                        author_name=author.get("name", ""),
                        attempts=(previous.attempts or 0) + 1,
                        completed_at=None,
                        created_at=utcnow(),
                    )
                return self.releases.create(
                    spl_id=spl.id,
                    version=version,
                    content_sha256=payload.sha256,
                    size_bytes=payload.size,
                    filename=payload.filename,
                    published_by_id=user.id,
                    author_name=author.get("name", ""),
                    state=RELEASE_RESERVED,
                    verification=VERIFICATION_PENDING,
                    attempts=1,
                )
            except IntegrityError:
                self.releases.session.rollback()
                if attempt == VERSION_RACE_RETRIES - 1:
                    raise RegistryError(
                        "release_in_flight",
                        "Another release of this product line is being "
                        "published right now. Try again in a moment.",
                        409,
                    )
        raise AssertionError("unreachable")  # pragma: no cover

    def _forward_and_settle(
        self, spl: Spl, release, payload: ValidatedUvl, author: dict
    ) -> dict:
        """Call UVLHub and write down what happened, whatever happened."""
        title = spl.name
        description = (spl.description or "").strip() or (
            f"UVL variability model for the '{spl.name}' SPLENT product line."
        )

        try:
            if spl.uvlhub_dataset_id:
                # A dataset id is NEVER taken from the request. It comes from
                # this row, which UVLHub itself filled in. Reading it from the
                # client would let any authenticated developer push a version
                # onto somebody else's model, because UVLHub's ownership check
                # is satisfied by the marketplace key for every dataset the
                # marketplace owns.
                result = uvlhub.new_version(
                    spl.uvlhub_dataset_id, payload.content, payload.filename
                )
            else:
                result = self._create_and_publish(
                    release, payload, title, description, author
                )
        except uvlhub.UvlhubRejected as exc:
            # UVLHub answered. Nothing was minted, so this is safe to retry.
            self._settle(release, RELEASE_FAILED, detail=str(exc))
            raise RegistryError("uvlhub_rejected", str(exc), 502) from exc
        except uvlhub.UvlhubNotConfigured as exc:
            self._settle(release, RELEASE_FAILED, detail=str(exc))
            raise RegistryError("publishing_disabled", str(exc), 503) from exc
        except uvlhub.UvlhubUnavailable as exc:
            raise self._undetermined(release, exc) from exc

        doi = str(result.get("doi") or "").strip()
        if not doi:
            # A 2xx with no DOI in it. Something was done and this side cannot
            # say what, which is the undetermined case, not a failure.
            raise self._undetermined(
                release,
                uvlhub.UvlhubUnavailable("UVLHub published but returned no DOI."),
            )

        try:
            remote_name, raw_url = uvlhub.pick_remote_file(
                result.get("files"), payload.filename
            )
        except uvlhub.UvlhubUnavailable:
            # The DOI is real and known; only the file listing is missing. Keep
            # the DOI and carry on with the name that was sent.
            remote_name, raw_url = payload.filename, None

        release = self._settle(
            release, RELEASE_PUBLISHED, doi=doi, filename=remote_name, detail=""
        )
        self._promote(spl, release, result, remote_name)
        self._verify(release, spl, payload, raw_url)
        return self._result(spl, release)

    def _create_and_publish(self, release, payload, title, description, author):
        """First release of a line: create the draft, then mint the DOI.

        The dataset id is written onto the release row the moment UVLHub hands
        it over and before the publish call, so a publish that never reports
        back still leaves a thread to pull on.
        """
        draft = uvlhub.upload(
            payload.content, payload.filename, title, description, [author]
        )
        dataset_id = draft.get("dataset_id")
        if not dataset_id:
            raise uvlhub.UvlhubRejected("UVLHub created no dataset for the model.")
        self.releases.update(release.id, uvlhub_dataset_id=int(dataset_id))
        return uvlhub.publish(dataset_id)

    def _settle(self, release, state: str, **fields):
        return (
            self.releases.update(
                release.id, state=state, completed_at=utcnow(), **fields
            )
            or release
        )

    def _undetermined(self, release, exc) -> RegistryError:
        """The case this whole ordering exists for.

        UVLHub did not report back after the irreversible call. A DOI may
        exist. The row is marked so, and the developer is told the truth rather
        than invited to retry. Returns the refusal for the caller to raise, so
        the control flow at the call site stays visible.
        """
        self._settle(
            release, RELEASE_UNKNOWN, verification=VERIFICATION_UNKNOWN, detail=str(exc)
        )
        logger.error(
            "Release %s of SPL %s did not report back (dataset %s): %s",
            release.version,
            release.spl_id,
            release.uvlhub_dataset_id,
            exc,
        )
        return RegistryError(
            "release_undetermined",
            "The publication was sent but UVLHub did not report back, so it is "
            "not known whether a DOI was minted. Do NOT send it again: an "
            f"administrator has to check and settle release {release.version} "
            "first.",
            502,
            version=release.version,
            state=RELEASE_UNKNOWN,
        )

    def _promote(self, spl: Spl, release, result: dict, remote_name: str) -> None:
        """Move the line's pointer onto the release that just succeeded."""
        dataset_id = result.get("dataset_id") or spl.uvlhub_dataset_id
        try:
            dataset_id = int(dataset_id) if dataset_id else None
        except (TypeError, ValueError):
            dataset_id = spl.uvlhub_dataset_id
        self.repository.update(
            spl.id,
            uvlhub_dataset_id=dataset_id,
            latest_doi=release.doi,
            latest_file=remote_name,
            latest_version=release.version,
            uvl_mirror=spl.uvl_mirror or DEFAULT_MIRROR,
            state=SPL_PUBLISHED,
        )

    def _verify(self, release, spl: Spl, payload: ValidatedUvl, raw_url) -> None:
        """Download what UVLHub now serves and compare it byte for byte.

        The same check `splent spl:publish` did before writing metadata.toml.
        A mismatch does not undo the DOI, which is why it is recorded on the
        release instead of raised: the publication happened, and the record has
        to say what it actually contains.
        """
        if not current_app.config.get("SPL_REGISTRY_VERIFY_PUBLISHED", True):
            self.releases.update(release.id, verification=VERIFICATION_UNKNOWN)
            return
        url = raw_url or uvlhub.raw_url_for(
            spl.uvl_mirror or DEFAULT_MIRROR, release.doi, release.filename
        )
        try:
            served = uvlhub.fetch_published(url)
        except uvlhub.UvlhubError as exc:
            self.releases.update(
                release.id,
                verification=VERIFICATION_UNKNOWN,
                detail=f"The published file could not be read back. {exc}",
            )
            return
        if served == payload.content:
            self.releases.update(release.id, verification=VERIFICATION_MATCH)
            return
        self.releases.update(
            release.id,
            verification=VERIFICATION_MISMATCH,
            detail="What UVLHub serves for this DOI is not what was sent.",
        )
        logger.error(
            "Release %s of SPL %s does not match what UVLHub serves at %s",
            release.version,
            spl.name,
            url,
        )

    def _result(self, spl: Spl, release) -> dict:
        return {
            "name": spl.name,
            "version": release.version,
            "doi": release.doi,
            "uvl": {
                "mirror": spl.uvl_mirror or DEFAULT_MIRROR,
                "doi": release.doi,
                "file": release.filename,
            },
            "state": release.state,
            "verification": release.verification,
            "content_sha256": release.content_sha256,
            "author": release.author_name,
            "idempotent": False,
        }

    # ── Authorship, taken server side ─────────────────────────────────

    def author_for(self, user) -> dict:
        """Who a publication is credited to.

        Taken from the publishing developer's own profile, never from the
        request. A free text author on a permanent DOI would let anyone put
        anyone else's name on a model.
        """
        author = {"name": "", "affiliation": "", "orcid": ""}
        profile_service = self._profile_service()
        if profile_service is not None:
            try:
                profile = profile_service.get(user)
                if profile is not None:
                    resolved = profile.to_author()
                    if isinstance(resolved, dict):
                        author.update(
                            {
                                key: str(resolved.get(key) or "")
                                for key in ("name", "affiliation", "orcid")
                            }
                        )
            except Exception:  # noqa: BLE001 - never block a release on this
                logger.exception("Could not read the publisher's profile.")

        if not author["name"].strip():
            # The profile is empty. Credit the marketplace rather than guess at
            # a person, and never fall back to the email address: it would end
            # up on a permanent public record.
            author["name"] = DEFAULT_AUTHOR
            author["affiliation"] = ""
            author["orcid"] = ""
        return author

    @staticmethod
    def _profile_service():
        """The profile feature's service, if the product installs it.

        Resolved through the locator so a refinement can override it, and
        tolerated absent so this feature still works in a product built without
        profiles.
        """
        try:
            return get_service_class(current_app, "ProfileService")()
        except (KeyError, RuntimeError):
            return None

    # ── Administration ────────────────────────────────────────────────

    def stuck_releases(self, older_than_hours: int = 1):
        """Releases whose outcome nobody knows yet."""
        return self.releases.list_stuck(older_than_hours)

    def settle_manually(self, release, doi: str = "", note: str = "") -> None:
        """Record what an administrator found out about an undetermined release.

        With a DOI the release becomes published and the line's pointer moves
        onto it. Without one it becomes failed, which is what frees the same
        bytes to be published again.
        """
        doi = (doi or "").strip()
        if doi:
            self.releases.update(
                release.id,
                state=RELEASE_PUBLISHED,
                doi=doi,
                verification=VERIFICATION_UNKNOWN,
                detail=note or "Settled by an administrator.",
                completed_at=utcnow(),
            )
            spl = self.repository.get_by_id(release.spl_id)
            if spl is not None and release.version >= (spl.latest_version or 0):
                self.repository.update(
                    spl.id,
                    latest_doi=doi,
                    latest_file=release.filename,
                    latest_version=release.version,
                    uvlhub_dataset_id=release.uvlhub_dataset_id or spl.uvlhub_dataset_id,
                    state=SPL_PUBLISHED,
                )
            return
        self.releases.update(
            release.id,
            state=RELEASE_FAILED,
            verification=VERIFICATION_UNKNOWN,
            detail=note or "Settled by an administrator: nothing was minted.",
            completed_at=utcnow(),
        )
