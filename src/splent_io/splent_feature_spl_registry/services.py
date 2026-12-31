"""The registry, and the relay to UVLHub.

The publishing path is the whole point of this feature, and its order is not
negotiable:

    validate  ->  authorise  ->  ┌ gate ───────────────────────────┐
                                 │ count quotas                    │
                                 │ RESERVE the release row and     │
                                 │ record the call on the key      │
                                 └─────────────────────────────────┘
              ->  call UVLHub  ->  settle the row  ->  verify

A client that sends ``Prefer: respond-async`` gets the reservation back the
moment it is committed, with 202, and the steps after it run in the background
(:mod:`splent_io.splent_feature_spl_registry.jobs`). Minting a DOI waits on
Zenodo, and that can take longer than any HTTP client is willing to wait. The
client then asks for the release until it settles.

A release that never reports back is no longer left for a human to chase. The
registry looks for it on UVLHub (:meth:`SplRegistryService.reconcile`): it
walks the line's dataset versions, downloads each DOI it does not know yet, and
settles the release as published only when the bytes UVLHub serves hash to the
bytes that were sent. Nothing short of that settles anything.

The reservation happens before the irreversible call, never after. Recording
the outcome afterwards reads more naturally and is wrong: if the publish call
times out, a process that has written nothing down cannot tell whether a DOI
was minted, so the only honest thing it can say to the developer is "I do not
know", and the tempting thing it says instead is "try again", which mints a
second permanent DOI for the same model. With the row reserved first, a crash
leaves evidence, and the answer to "did this publish" is a SELECT.

Counting and reserving are inside one gate because they are one decision. A
count is a snapshot and the row that would change it is written afterwards, so
without the gate every concurrent publication reads the same number, passes the
same ceiling, and the bound on the single shared key is only as tight as the
traffic is quiet. See :mod:`splent_io.splent_feature_spl_registry.gate`.

Everything that reaches UVLHub is checked here first, in cost order, because
the marketplace holds ONE key for everybody and a rejected upload still spends
it. What "spends it" means is recorded in ``SplKeyCall``, one row per
invocation, which is what the ceilings count.
"""

from __future__ import annotations

import hashlib
import logging
import re
from datetime import timedelta

from flask import current_app
from sqlalchemy.exc import IntegrityError
from werkzeug.utils import secure_filename

from splent_io.splent_feature_spl_registry import feature_model, jobs, uvlhub
from splent_io.splent_feature_spl_registry.gate import GateBusy, publishing_gate
from splent_io.splent_feature_spl_registry.i18n import translate as _
from splent_io.splent_feature_spl_registry.models import (
    DEFAULT_MIRROR,
    MAX_NAME_LENGTH,
    RELEASE_FAILED,
    RELEASE_PUBLISHED,
    RELEASE_RESERVED,
    RELEASE_UNKNOWN,
    SETTLES_FROM,
    SPL_BLOCKED,
    SPL_PUBLISHED,
    VERIFICATION_MATCH,
    VERIFICATION_MISMATCH,
    VERIFICATION_PENDING,
    VERIFICATION_UNKNOWN,
    Spl,
    as_utc,
    utcnow,
)
from splent_io.splent_feature_spl_registry.repositories import (
    SplKeyCallRepository,
    SplReleaseRepository,
    SplRepository,
)
from splent_io.splent_feature_spl_registry.uvl import (
    UvlSyntaxError,
    parse_uvl_structure,
)
from splent_framework.services.BaseService import BaseService
from splent_framework.services.service_locator import (
    get_service_class,
    service_proxy,
)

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

# How often one undetermined release may be looked for on UVLHub, however often
# its publisher asks how it went.
RECONCILE_INTERVAL_SECONDS = 60
# How many of a lineage's newest unrecorded DOIs one look downloads. Each costs
# two calls on the shared key, and the DOI being looked for is a recent one.
RECONCILE_MAX_CANDIDATES = 5
# Added to the longest a publication can take before a reserved row is taken
# for abandoned.
STALE_MARGIN_SECONDS = 60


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


class _AlreadySettled(Exception):
    """These exact bytes settled while this request was still deciding.

    Internal to :meth:`SplRegistryService.publish_release`: it lets the
    reservation step hand a finished answer back up rather than re-arm a row
    that is not its to re-arm. Never leaves this module.
    """

    def __init__(self, result: dict):
        self.result = result
        super().__init__("release already settled")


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
        self.key_calls = SplKeyCallRepository()

    # ── Reading ───────────────────────────────────────────────────────

    def list_spls(self) -> list[Spl]:
        """Every row, listed or not. Administrative, never served over HTTP."""
        return self.repository.list_all()

    def list_public_spls(self) -> list[Spl]:
        """What an unauthenticated caller is allowed to know exists."""
        return self.repository.list_listed()

    def get_by_name(self, name: str) -> Spl | None:
        return self.repository.get_by_name(name)

    def get_public_by_name(self, name: str) -> Spl | None:
        """A line by name, but only if the world may know it exists."""
        spl = self.repository.get_by_name(name)
        return spl if spl is not None and spl.is_listed else None

    def unknown_spl_error(self, name: str) -> RegistryError:
        """The single 'no such line' refusal.

        Built in one place because two different situations have to be
        indistinguishable from outside: a name nobody registered, and a name
        that is registered but not publicly listed. If the second one answered
        anything else, the endpoint would confirm the existence of exactly the
        names the read path is hiding.
        """
        return RegistryError(
            "unknown_spl",
            _("There is no product line called '{name}'.").format(name=name),
            404,
        )

    def require_public_by_name(self, name: str) -> Spl:
        spl = self.get_public_by_name(name)
        if spl is None:
            raise self.unknown_spl_error(name)
        return spl

    def releases_for(self, spl: Spl):
        return self.releases.list_for_spl(spl.id)

    def index_payload(self) -> dict:
        """Every public line with its pointer, for everyone.

        This is what the splent CLI and the marketplace index builder read, so
        it has to stand on its own.
        """
        spls = self.list_public_spls()
        return {"total": len(spls), "spls": [spl.to_summary() for spl in spls]}

    def detail_payload(self, spl: Spl) -> dict:
        payload = spl.to_summary()
        payload["owner"] = self.publisher_label(spl.owner)
        payload["releases"] = [
            release.to_dict(self.publisher_label(release.published_by))
            for release in self.releases_for(spl)
        ]
        return payload

    # ── The line's feature model, from the marketplace index ──────────

    def marketplace_index(self) -> dict | None:
        """The marketplace index, when the product installs the marketplace.

        A SOFT dependency: the registry keeps only a pointer to each model, and
        the parsed model lives in the index the marketplace feature serves. A
        product without that feature, or one whose index cannot be read right
        now, gets None and the public page still renders everything the
        registry itself knows.
        """
        try:
            index = service_proxy("MarketplaceService").index()
        except Exception:  # noqa: BLE001 - absent, misconfigured or unreachable
            logger.debug("The marketplace index is not available.", exc_info=True)
            return None
        if not isinstance(index, dict):
            return None
        # The marketplace answers an empty index when it could read neither
        # its remote nor its local copy. That is "unavailable", not "this line
        # has no features".
        if not (index.get("spls") or index.get("features")):
            return None
        return index

    def catalog_model(self, spl: Spl, link=None) -> dict:
        """What the public page shows about the line's features.

        ``status`` is ``ok`` with the readable model, ``not_indexed`` when the
        index does not describe this line yet, or ``unavailable`` when there is
        no index to read. ``stale`` says the index still describes an older
        release than the registry's latest. ``link`` builds the URL of a
        feature's marketplace page from its short name.
        """
        index = self.marketplace_index()
        if index is None:
            return {"status": "unavailable", "model": None, "stale": False}
        entry = feature_model.find_line(index, spl.name)
        model = feature_model.describe(entry, index, link) if entry else None
        if model is None:
            return {"status": "not_indexed", "model": None, "stale": False}
        stale = bool(spl.latest_doi and model["doi"] and model["doi"] != spl.latest_doi)
        return {"status": "ok", "model": model, "stale": stale}

    def publisher_label(self, user) -> str:
        """How to name a person publicly, without leaking their address.

        Falls back from the profile name to the local part of the email, never
        to the address itself: the listing of a published line is public.
        """
        if user is None:
            return ""
        name = self._profile_name(user)
        if name:
            return name
        email = (getattr(user, "email", "") or "").strip()
        return email.split("@")[0]

    # ── Publishing ────────────────────────────────────────────────────

    def publish_release(
        self, name: str, files, user, description=None, background: bool = False
    ) -> dict:
        """Publish or version a product line. The one path that spends the key.

        ``files`` is the request's MultiDict of file parts, so the "exactly one
        file" rule is enforced here rather than trusted from the route.

        With ``background`` the answer comes back as soon as the release is
        reserved, marked ``accepted``, and the relay to UVLHub runs on its own
        (see :mod:`splent_io.splent_feature_spl_registry.jobs`). The caller
        then follows it with :meth:`release_status`.

        The order below is deliberate, and three steps of it were in the wrong
        place in an earlier draft:

        * Idempotency is decided BEFORE the quotas. Re-sending bytes that are
          already published does no work and spends no key, so refusing it for
          being over quota would be punishing a caller for a call nobody makes.
        * The quotas are counted BEFORE a new line is created. Creating the row
          first meant a caller who was over quota still left an empty product
          line behind, holding a name and eating into their own ceiling on how
          many lines they may own.
        * Counting and reserving happen INSIDE the gate, and the line is read
          again once it is held. Deciding outside it means deciding against a
          number another worker is in the middle of changing.
        """
        self._require_publishing_enabled()
        name = self._clean_name(name)

        # Cheapest first: a bad payload never reaches authorisation, a quota
        # count or the network.
        payload = self.validate_upload(files)
        if payload.root != name:
            raise RegistryError(
                "root_mismatch",
                _(
                    "The UVL root feature is '{root}' but the product line is "
                    "'{name}'. They have to be the same name."
                ).format(root=payload.root, name=name),
            )

        # Read outside the gate: it goes to the profile feature and can be slow,
        # and nothing about it depends on the counts.
        author = self.author_for(user)
        # Also outside it, because it may go to UVLHub. An earlier publication
        # of this line that never reported back is looked for first, so the
        # same model sent again is answered with the DOI it already minted
        # rather than refused, and a new one chains onto it.
        self._reconcile_line(name, user)

        try:
            with publishing_gate(self._gate_timeout()):
                spl, release = self._decide_and_reserve(
                    name, payload, user, description, author
                )
        except GateBusy as exc:
            raise RegistryError(
                "registry_busy",
                _(
                    "The marketplace is publishing something else right now. "
                    "Try again in a moment."
                ),
                503,
                retry_after=5,
            ) from exc
        except _AlreadySettled as settled:
            return settled.result

        if release is None:
            # An idempotent answer decided inside the gate.
            return spl
        if background:
            # Ids, not rows: the job runs with a database session of its own.
            jobs.start(self._finish, spl.id, release.id, payload, author)
            return self._accepted(spl, release)
        return self._forward_and_settle(spl, release, payload, author)

    def _finish(self, spl_id: int, release_id: int, payload, author: dict) -> None:
        """The relay, run in the background once the request has its answer.

        Every outcome is written onto the release row, which is where its
        publisher reads it, so the refusals raised along the way only need
        logging here.
        """
        spl = self.repository.get_by_id(spl_id)
        release = self.releases.get_by_id(release_id)
        if spl is None or release is None or release.state != RELEASE_RESERVED:
            return
        try:
            self._forward_and_settle(spl, release, payload, author)
        except RegistryError as exc:
            logger.info(
                "Release %s of %s ended as %s: %s",
                release_id,
                spl_id,
                exc.code,
                exc.message,
            )
        except Exception as exc:  # noqa: BLE001 - the row must still say something
            # A fault here, not an answer from UVLHub. Whether the call that
            # mints the DOI had gone out is not known, so the row says exactly
            # that and the registry goes looking for it.
            self.releases.session.rollback()
            logger.exception(
                "Release %s of %s stopped unexpectedly.", release_id, spl_id
            )
            self._settle(
                release,
                RELEASE_UNKNOWN,
                verification=VERIFICATION_UNKNOWN,
                detail=_("The publication stopped unexpectedly. {reason}").format(
                    reason=exc
                ),
            )

    def _accepted(self, spl: Spl, release) -> dict:
        """The answer to a publication that carries on in the background."""
        result = self._result(spl, release)
        result["accepted"] = True
        result["message"] = _(
            "The model was accepted and UVLHub is minting its DOI. Ask for "
            "this release to see how it ends."
        )
        return result

    def _decide_and_reserve(self, name, payload, user, description, author):
        """Everything that has to happen while nobody else is publishing.

        Returns ``(spl, release)`` for a publication that must now go out, or
        ``(answer, None)`` when these bytes already have an answer.
        """
        spl = self.repository.get_by_name(name)
        if spl is not None:
            if self._hidden_from(spl, user):
                self._refuse_hidden(name, user)
            self._authorise(spl, user)
            settled = self._existing_outcome(spl, payload)
            if settled is not None:
                # What the line says of itself is not in the model, so a new
                # text needs neither a new model nor another DOI.
                self._update_description(spl, description)
                return settled, None
            self._refuse_while_in_flight(spl)

        self._check_release_quotas(user)

        if spl is None:
            spl = self._claim(name, user, description)
        else:
            self._update_description(spl, description)
        self._check_spl_quota(spl)

        return spl, self._reserve(spl, payload, user, author)

    def _refuse_while_in_flight(self, spl: Spl) -> None:
        """One publication per line at a time.

        Each version is minted on top of the one before it. A second model
        sent while the first is still being minted would be versioned onto the
        same parent, and the line would fork on UVLHub.
        """
        in_flight = self.releases.in_flight_for_spl(spl.id, self.stale_after_seconds())
        if in_flight is None:
            return
        raise RegistryError(
            "release_in_flight",
            _(
                "Release {version} of '{name}' is still being published. Wait "
                "for it to finish before sending another model."
            ).format(version=in_flight.version, name=spl.name),
            409,
            version=in_flight.version,
        )

    # ── Validation, in cost order ─────────────────────────────────────

    def validate_upload(self, files) -> ValidatedUvl:
        """Everything that can be judged without leaving the process.

        The order is the cost order: the number of parts is a length, the file
        name is a regex, the size is an integer, the decode walks the bytes
        once and the parse walks the lines.

        The read itself is bounded rather than the length being checked after
        the fact. An earlier draft called ``read()`` and then compared the
        result against the cap, which means the caller had already chosen how
        much this process allocated by the time the cap was consulted. Reading
        one byte past the cap answers the same question and lets the caller
        choose nothing.
        """
        parts = self._file_parts(files)
        if not parts:
            raise RegistryError(
                "no_file", _("Attach the .uvl model as a file part named 'file'.")
            )
        if len(parts) > 1:
            raise RegistryError(
                "too_many_files", _("Send exactly one .uvl file, not several.")
            )

        upload = parts[0]
        filename = self._clean_filename(getattr(upload, "filename", "") or "")

        # One byte past the cap is enough to know the file is over it, and
        # stops a caller choosing how much memory this process allocates.
        content = upload.read(MAX_UVL_BYTES + 1)
        if not isinstance(content, bytes):  # pragma: no cover - defensive
            content = bytes(content or b"")

        if len(content) > MAX_UVL_BYTES:
            raise RegistryError(
                "too_large",
                _("The file is larger than the {limit} KB limit.").format(
                    limit=MAX_UVL_BYTES // 1024
                ),
                413,
            )
        if len(content) < MIN_UVL_BYTES:
            raise RegistryError(
                "too_small",
                _(
                    "The file holds {size} bytes. A UVL model is at least {least}."
                ).format(size=len(content), least=MIN_UVL_BYTES),
            )

        try:
            text = content.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise RegistryError(
                "not_utf8",
                _("The model has to be UTF-8. It is not, at byte {at}.").format(
                    at=exc.start
                ),
            ) from exc

        try:
            structure = parse_uvl_structure(text)
        except UvlSyntaxError as exc:
            raise RegistryError(
                "invalid_uvl",
                _("The model does not parse. {reason}").format(reason=exc),
            )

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
                _(
                    "A product line name is lower case letters, digits and "
                    "underscores, starting with a letter."
                ),
            )
        return name

    def _clean_filename(self, raw: str) -> str:
        """A file name that is safe here, on UVLHub and on every disk between.

        Path separators are refused outright rather than stripped, so a caller
        that meant something by them finds out.
        """
        raw = (raw or "").strip()
        if not raw:
            raise RegistryError("bad_filename", _("The file part has no name."))
        if "/" in raw or "\\" in raw or "\x00" in raw:
            raise RegistryError(
                "bad_filename", _("The file name cannot contain a path.")
            )
        cleaned = secure_filename(raw)
        if not cleaned or not UVL_FILENAME.match(cleaned):
            raise RegistryError(
                "bad_filename",
                _("'{raw}' is not usable as a file name.").format(raw=raw),
            )
        if not cleaned.lower().endswith(".uvl"):
            raise RegistryError("bad_filename", _("The model has to be a .uvl file."))
        return cleaned

    def _clean_description(self, description) -> str:
        text = (description or "").strip()
        if len(text) > MAX_DESCRIPTION_LENGTH:
            raise RegistryError(
                "invalid_description",
                _("The description is longer than {limit} characters.").format(
                    limit=MAX_DESCRIPTION_LENGTH
                ),
            )
        return text

    # ── Authorisation ─────────────────────────────────────────────────

    def _authorise(self, spl: Spl, user) -> None:
        """Refuse a caller who may not publish to an existing line.

        Every refusal here goes through ``_refuse_existing``, which decides
        between 403 and 404 by whether the line is publicly listed. That is the
        whole of the rule: a 403 admits the name is taken, which is free to
        admit about a line anybody can read in ``GET /api/v1/spls``, and is a
        disclosure about one they cannot.
        """
        if spl.state == SPL_BLOCKED:
            raise self._refuse_existing(
                spl,
                "spl_blocked",
                _("'{name}' is not accepting releases. Ask an administrator.").format(
                    name=spl.name
                ),
            )
        if spl.owner_id is None:
            raise self._refuse_existing(
                spl,
                "no_owner",
                _(
                    "'{name}' has no owner yet, so nobody can publish to it. Ask "
                    "an administrator to assign one."
                ).format(name=spl.name),
            )
        if spl.owner_id != user.id:
            raise self._refuse_existing(
                spl,
                "not_owner",
                _("'{name}' belongs to another developer.").format(name=spl.name),
            )

    def _refuse_existing(self, spl: Spl, code: str, message: str) -> RegistryError:
        """403 for a line the world can see, 404 for one it cannot.

        A 403 admits the name is taken, which is free to admit about a line
        anybody can already read in GET /api/v1/spls and is a disclosure about
        one they cannot, so a line that is not listed is answered with the same
        refusal a name nobody registered gets. Callers that are not the owner
        never reach this for an unlisted line; they are turned away earlier, by
        ``_refuse_hidden``, which also charges them for it.
        """
        if not spl.is_listed:
            return self.unknown_spl_error(spl.name)
        return RegistryError(code, message, 403)

    def _hidden_from(self, spl: Spl, user) -> bool:
        """Whether this caller must not learn that this line exists."""
        return not spl.is_listed and spl.owner_id != getattr(user, "id", None)

    def _refuse_hidden(self, name: str, user) -> None:
        """Answer a withdrawn line the way an unregistered name answers.

        The 404 alone was never enough, because an unregistered name does not
        answer 404: it answers 201, and the line gets created. That made the
        publishing endpoint the exact oracle ``Spl.listed`` exists to prevent,
        and the cheapest way to read it was to stop being able to create
        anything: own five lines, and from then on every free name answered 429
        from the claim ceiling while every withdrawn one answered 404 from the
        ownership check, which ran before a single quota was counted. Unlimited
        and free.

        So the quotas are counted first, in the same order and against the same
        ceilings a claim would meet. A caller who cannot claim now gets 429 for
        a withdrawn name and 429 for a free one, which is the same answer, and
        a caller who can claim learns the difference only by actually claiming:
        a permanent, publicly listed line, at most as many as their ceiling
        allows, with their name on every one of them.
        """
        self._check_release_quotas(user)
        self._check_claim_quota(user)
        raise self.unknown_spl_error(name)

    def _check_claim_quota(self, user) -> None:
        """The ceiling on how many product lines one developer may own.

        0 (the default) is no ceiling: a developer may own as many lines as
        they publish, bounded only by the release quotas, which are what
        protect the shared key.
        """
        ceiling = int(current_app.config.get("SPL_REGISTRY_MAX_SPLS_PER_USER") or 0)
        if ceiling <= 0:
            return
        owned = self.repository.count_for_owner(user.id)
        if owned >= ceiling:
            raise RegistryError(
                "quota_exceeded",
                _("You already own {owned} product lines, which is the limit.").format(
                    owned=owned
                ),
                429,
            )

    def _claim(self, name: str, user, description) -> Spl:
        """Register a line nobody holds yet, on its first publication."""
        description = self._clean_description(description)
        self._check_claim_quota(user)
        try:
            return self.repository.create(
                name=name, description=description, owner_id=user.id
            )
        except IntegrityError:
            # Two first publications of the same name raced. The unique
            # constraint picked a winner; read it back and put the loser
            # through the ownership check, which refuses it.
            self.repository.session.rollback()
            spl = self.repository.get_by_name(name)
            if spl is None:  # pragma: no cover - the constraint said it exists
                raise
            self._authorise(spl, user)
            return spl

    def _update_description(self, spl: Spl, description) -> None:
        description = self._clean_description(description)
        if description and description != (spl.description or ""):
            self.repository.update(spl.id, description=description)

    def _require_publishing_enabled(self) -> None:
        if not current_app.config.get("SPL_REGISTRY_PUBLISHING_ENABLED", True):
            raise RegistryError(
                "publishing_disabled",
                _(
                    "Publishing is paused on this marketplace right now. "
                    "Reading the registry still works."
                ),
                503,
            )
        if not uvlhub.is_configured():
            raise RegistryError(
                "publishing_disabled",
                _("This marketplace has no publishing credentials configured."),
                503,
            )

    # ── Quotas, counted in SQL ────────────────────────────────────────

    def _quota_window_hours(self) -> int:
        return int(current_app.config.get("SPL_REGISTRY_QUOTA_WINDOW_HOURS", 24))

    def _gate_timeout(self) -> int:
        return int(current_app.config.get("SPL_REGISTRY_GATE_TIMEOUT_SECONDS", 10))

    def _check_release_quotas(self, user) -> None:
        """The two ceilings that do not need a product line to exist yet.

        Counted over the key call ledger, not over the releases: a model that
        is refused and sent again re-arms its release row, so counting rows
        would say one call where ten were made, and a broken model could be
        retried against the shared key for ever.

        Counting in SQL rather than in memory is what makes them mean anything
        across workers, and every one of these runs inside the publishing gate,
        which is what makes them mean anything across concurrent requests.
        """
        hours = self._quota_window_hours()
        self._enforce(
            self.key_calls.count_recent(hours),
            current_app.config.get("SPL_REGISTRY_MAX_RELEASES_TOTAL", 100),
            _("This marketplace has published all it can for now. Try later."),
            hours,
        )
        self._enforce(
            self.key_calls.count_recent_for_user(user.id, hours),
            current_app.config.get("SPL_REGISTRY_MAX_RELEASES_PER_USER", 10),
            _(
                "You have published as many releases as you can in {hours} hours."
            ).format(hours=hours),
            hours,
        )

    def _check_spl_quota(self, spl: Spl) -> None:
        """The ceiling on one product line, counted once the line is known."""
        hours = self._quota_window_hours()
        self._enforce(
            self.key_calls.count_recent_for_spl(spl.id, hours),
            current_app.config.get("SPL_REGISTRY_MAX_RELEASES_PER_SPL", 5),
            _("'{name}' has had as many releases as it can in {hours} hours.").format(
                name=spl.name, hours=hours
            ),
            hours,
        )

    @staticmethod
    def _enforce(used: int, allowed, message: str, hours: int) -> None:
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
        return self._outcome_for(
            spl, self.releases.get_by_content(spl.id, payload.sha256)
        )

    def _outcome_for(self, spl: Spl, previous):
        """The same decision, for a row the caller has already read.

        Split out so ``_reserve`` can ask it about the row it is holding rather
        than assume a caller filtered it. That assumption is what let a
        PUBLISHED release be re-armed: its permanent DOI erased from the
        registry and the same bytes relayed again, minting a second one.
        """
        if previous is None:
            return None

        if previous.state == RELEASE_PUBLISHED:
            result = self._result(spl, previous)
            result["idempotent"] = True
            result["message"] = _(
                "This exact model is already published. Nothing was sent to "
                "UVLHub and no new DOI was minted."
            )
            return result

        if previous.state == RELEASE_RESERVED:
            raise RegistryError(
                "release_in_flight",
                _(
                    "A publication of this exact model is already under way. "
                    "Wait for it to finish before sending it again."
                ),
                409,
                version=previous.version,
            )

        if previous.state == RELEASE_UNKNOWN:
            raise RegistryError(
                "release_undetermined",
                _(
                    "An earlier publication of this exact model did not report "
                    "back, and UVLHub holds no DOI for it yet. Sending it again "
                    "could mint a second permanent DOI for the same model, so "
                    "nothing was sent. The registry keeps looking for release "
                    "{version} on UVLHub, and this same model sent later is "
                    "answered with its DOI once it is found."
                ).format(version=previous.version),
                409,
                version=previous.version,
            )
        # RELEASE_FAILED: nothing was minted, so the same bytes may go again.
        return None

    # ── Reserve, forward, settle ──────────────────────────────────────

    def _reserve(self, spl: Spl, payload: ValidatedUvl, user, author: dict):
        """Write the release row BEFORE UVLHub is called, and charge the key.

        This is the ordering the whole design turns on. Once this returns there
        is a durable record that a publication of these bytes was started, so
        any outcome, including no outcome at all, is answerable afterwards. The
        ``SplKeyCall`` row written beside it is the other half: it is what the
        ceilings count, so a retry costs allowance even though it reuses the
        release row.

        The dataset id is written here too, before anything irreversible, for
        the line that already has one. On that path UVLHub is asked for a new
        version of a dataset the registry already knows, so there is no later
        moment at which the id becomes known, and a call that never reports
        back would otherwise leave a reserved row with nothing in it to look
        the publication up by.

        ONLY A FAILED ROW IS EVER RE-ARMED, and that is checked here rather
        than assumed of the caller. An earlier version re-armed whatever
        ``get_by_content`` returned, on the strength of ``_existing_outcome``
        having filtered it first, and there was a path where it had not run at
        all: the claim race, where the line was read back after another request
        created it. Re-arming a PUBLISHED row sets its doi to "" and sends the
        same bytes to UVLHub again, which erases a permanent identifier from
        the registry and mints a second one for the same model. That is the one
        outcome this whole design exists to prevent.
        """
        previous = self.releases.get_by_content(spl.id, payload.sha256)
        if previous is not None and previous.state != RELEASE_FAILED:
            settled = self._outcome_for(spl, previous)
            if settled is not None:
                raise _AlreadySettled(settled)

        for attempt in range(VERSION_RACE_RETRIES):
            version = self.releases.next_version(spl.id)
            try:
                if previous is not None:
                    # A failed attempt at these exact bytes. Re-arm it with a
                    # fresh version so releases stay in publication order.
                    release = self.releases.update(
                        previous.id,
                        version=version,
                        state=RELEASE_RESERVED,
                        verification=VERIFICATION_PENDING,
                        detail="",
                        doi="",
                        uvlhub_dataset_id=spl.uvlhub_dataset_id,
                        filename=payload.filename,
                        size_bytes=payload.size,
                        published_by_id=user.id,
                        author_name=author.get("name", ""),
                        attempts=(previous.attempts or 0) + 1,
                        completed_at=None,
                        created_at=utcnow(),
                    )
                else:
                    release = self.releases.create(
                        spl_id=spl.id,
                        version=version,
                        content_sha256=payload.sha256,
                        size_bytes=payload.size,
                        filename=payload.filename,
                        uvlhub_dataset_id=spl.uvlhub_dataset_id,
                        published_by_id=user.id,
                        author_name=author.get("name", ""),
                        state=RELEASE_RESERVED,
                        verification=VERIFICATION_PENDING,
                        attempts=1,
                    )
                self._charge_key(spl, release, user)
                return release
            except IntegrityError:
                self.releases.session.rollback()
                if attempt == VERSION_RACE_RETRIES - 1:
                    raise RegistryError(
                        "release_in_flight",
                        _(
                            "Another release of this product line is being "
                            "published right now. Try again in a moment."
                        ),
                        409,
                    )
        raise AssertionError("unreachable")  # pragma: no cover

    def _charge_key(self, spl: Spl, release, user) -> None:
        """Record that the one shared UVLHub key is about to be used.

        Written for every reservation, first attempt and retry alike, and never
        updated afterwards. It is committed here, inside the gate and before
        the network call, so the next request's count sees it whatever happens
        to this one.
        """
        self.key_calls.record(
            spl_id=spl.id,
            release_id=release.id,
            user_id=getattr(user, "id", None),
        )
        self.key_calls.session.commit()

    def _forward_and_settle(
        self, spl: Spl, release, payload: ValidatedUvl, author: dict
    ) -> dict:
        """Call UVLHub and write down what happened, whatever happened."""
        title = spl.name
        description = (spl.description or "").strip() or (
            f"UVL variability model for the '{spl.name}' SPLENT product line."
        )

        try:
            dataset_id = spl.uvlhub_dataset_id or self._adopt_dataset(spl, release)
            if dataset_id:
                dataset_id = self._newest_in_lineage(spl, release, dataset_id)
                # A dataset id is NEVER taken from the request. It comes from
                # this row, which UVLHub itself filled in. Reading it from the
                # client would let any authenticated developer push a version
                # onto somebody else's model, because UVLHub's ownership check
                # is satisfied by the marketplace key for every dataset the
                # marketplace owns.
                result = uvlhub.new_version(
                    dataset_id, payload.content, payload.filename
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
                uvlhub.UvlhubUnavailable(_("UVLHub published but returned no DOI.")),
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

    def _adopt_dataset(self, spl: Spl, release):
        """The dataset behind a DOI the registry already points at.

        A line can carry a published DOI and no dataset id: every line that
        predates this registry does. The seeder writes ``latest_doi`` from the
        record those lines were published with, and that record never held a
        dataset.

        Until this existed, that line's first real publication took the "create
        a new dataset" branch, minted an unrelated DOI, and ``_promote``
        overwrote the pointer with it. The original DOI was left orphaned:
        still permanent on Zenodo, no longer pointed at by anything, and not a
        version predecessor of the new one, so the version chain this feature
        exists to maintain was quietly cut in two. That is the normal path for
        every line that predates the registry, not an edge case, and
        ``uvlhub.lookup_doi`` had been sitting here unused since the day it was
        written.

        The lookup is a GET and happens before anything irreversible, so a
        failure settles the reservation as FAILED, which is the state that says
        nothing was minted and the same bytes may go again.

        Returns None when the line has no DOI either, which is a genuinely new
        line and belongs on the create path.
        """
        if not spl.latest_doi:
            return None
        try:
            found = uvlhub.lookup_doi(spl.latest_doi)
            dataset_id = int(found.get("dataset_id") or 0)
        except uvlhub.UvlhubUnavailable as exc:
            self._settle(release, RELEASE_FAILED, detail=str(exc))
            raise RegistryError(
                "uvlhub_unavailable",
                _(
                    "UVLHub could not be asked which dataset {doi} belongs to, "
                    "so nothing was published. Nothing was minted either, so "
                    "the same model can be sent again."
                ).format(doi=spl.latest_doi),
                502,
            ) from exc
        except (uvlhub.UvlhubError, TypeError, ValueError) as exc:
            self._settle(release, RELEASE_FAILED, detail=str(exc))
            raise RegistryError(
                "dataset_unresolved",
                _(
                    "'{name}' points at DOI {doi}, but UVLHub does not resolve "
                    "it to a dataset this marketplace can version. Publishing "
                    "anyway would mint a second, unrelated DOI and orphan that "
                    "one, so an administrator has to sort the pointer out "
                    "first."
                ).format(name=spl.name, doi=spl.latest_doi),
                409,
            ) from exc

        if not dataset_id:
            self._settle(
                release,
                RELEASE_FAILED,
                detail=f"UVLHub named no dataset for {spl.latest_doi}.",
            )
            raise RegistryError(
                "dataset_unresolved",
                _(
                    "'{name}' points at DOI {doi}, but UVLHub does not resolve "
                    "it to a dataset this marketplace can version. Publishing "
                    "anyway would mint a second, unrelated DOI and orphan that "
                    "one, so an administrator has to sort the pointer out "
                    "first."
                ).format(name=spl.name, doi=spl.latest_doi),
                409,
            )

        # Written down before the irreversible call, on both rows, exactly as
        # the create path writes it the moment UVLHub hands it over.
        self.repository.update(spl.id, uvlhub_dataset_id=dataset_id)
        self.releases.update(release.id, uvlhub_dataset_id=dataset_id)
        return dataset_id

    def _newest_in_lineage(self, spl: Spl, release, dataset_id: int) -> int:
        """The dataset a new version has to hang from.

        UVLHub only versions the newest dataset of a lineage. The id on the row
        can lag behind it: a release settled by reconciliation or by an
        administrator keeps the id it was sent with, so the next publication
        named a superseded dataset and UVLHub refused it.

        The lineage is read before anything irreversible, so a failure settles
        the reservation as FAILED and the same bytes may go again. A newest
        version whose DOI no release of this line holds is refused rather than
        versioned onto: it is a publication this side has not accounted for.
        """
        try:
            latest = (uvlhub.versions(dataset_id) or {}).get("latest") or {}
        except uvlhub.UvlhubError as exc:
            self._settle(release, RELEASE_FAILED, detail=str(exc))
            raise RegistryError(
                "uvlhub_unavailable",
                _(
                    "UVLHub could not be asked for the newest version of "
                    "'{name}', so nothing was published. Nothing was minted "
                    "either, so the same model can be sent again."
                ).format(name=spl.name),
                502,
            ) from exc

        newest = _as_int(latest.get("dataset_id"))
        if not newest or newest == dataset_id:
            return dataset_id

        doi = str(latest.get("doi") or "").strip()
        known = {row.doi for row in self.releases.list_for_spl(spl.id) if row.doi}
        known.add(spl.latest_doi or "")
        if doi not in known:
            self._settle(
                release,
                RELEASE_FAILED,
                detail=f"The newest version on UVLHub, {doi}, is not a release of this line.",
            )
            raise RegistryError(
                "dataset_unresolved",
                _(
                    "The newest version of '{name}' on UVLHub is {doi}, which "
                    "no release of this line holds. An administrator has to "
                    "reconcile it before the line takes another version."
                ).format(name=spl.name, doi=doi or "?"),
                409,
            )

        self.repository.update(spl.id, uvlhub_dataset_id=newest)
        self.releases.update(release.id, uvlhub_dataset_id=newest)
        return newest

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
            raise uvlhub.UvlhubRejected(_("UVLHub created no dataset for the model."))
        self.releases.update(release.id, uvlhub_dataset_id=int(dataset_id))
        return uvlhub.publish(dataset_id)

    def _settle(self, release, state: str, **fields):
        """Write how a release ended, unless something stronger is there.

        The publication and the registry looking for its DOI can both settle
        the same row, and whichever comes second must not erase what the first
        learned: see ``SETTLES_FROM``. Returns the row as it now stands.
        """
        settled = self.releases.settle(
            release.id,
            SETTLES_FROM[state],
            state=state,
            completed_at=utcnow(),
            **fields,
        )
        if settled is None:
            logger.info(
                "Release %s was already settled; '%s' was not written over it.",
                release.id,
                state,
            )
            return self.releases.get_by_id(release.id) or release
        return settled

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
        if isinstance(exc, uvlhub.UvlhubPending):
            return RegistryError(
                "release_pending",
                _(
                    "UVLHub has the model and has not published it yet: "
                    "{reason} Do not send it again. The registry looks for "
                    "release {version} on UVLHub by itself, and this same "
                    "model sent later is answered with its DOI once it is "
                    "published."
                ).format(reason=str(exc), version=release.version),
                409,
                version=release.version,
                state=RELEASE_UNKNOWN,
            )
        return RegistryError(
            "release_undetermined",
            _(
                "The publication was sent but UVLHub did not report back, so "
                "it is not known whether a DOI was minted. Do not send it "
                "again now. The registry looks for release {version} on "
                "UVLHub by itself, and this same model sent later is answered "
                "with its DOI once it is found, never with a second one."
            ).format(version=release.version),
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
        self._point_line_at(spl, release, remote_name, dataset_id)

    def _point_line_at(self, spl: Spl, release, filename: str, dataset_id) -> None:
        """Move the line's pointer onto a published release.

        Unless a later version already holds it. A release found on UVLHub
        long after it was sent may be older than the latest one, and the
        pointer has to stay on the newest.
        """
        if release.version < (spl.latest_version or 0):
            return
        self.repository.update(
            spl.id,
            uvlhub_dataset_id=dataset_id or spl.uvlhub_dataset_id,
            latest_doi=release.doi,
            latest_file=filename,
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
            # Left pending, which is the state that reads "not checked".
            # Calling it unknown would claim a check ran and came back
            # inconclusive, and no check ran at all.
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
                detail=_("The published file could not be read back. {reason}").format(
                    reason=exc
                ),
            )
            return
        if served == payload.content:
            self.releases.update(release.id, verification=VERIFICATION_MATCH)
            return
        self.releases.update(
            release.id,
            verification=VERIFICATION_MISMATCH,
            detail=_("What UVLHub serves for this DOI is not what was sent."),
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

    # ── Following a publication, and finding lost ones ────────────────

    def stale_after_seconds(self) -> int:
        """How long a reserved release can still be publishing.

        Every call a publication makes is bounded: the lookup of the line's
        dataset and the upload by the ordinary timeout, the call that mints
        the DOI by the publish timeout. Past their sum and a margin, whoever
        was publishing it is gone.
        """
        return 2 * uvlhub.timeout() + uvlhub.publish_timeout() + STALE_MARGIN_SECONDS

    def is_undetermined(self, release) -> bool:
        """Nobody knows how this release ended, and nobody is still finding out."""
        if release.state == RELEASE_UNKNOWN:
            return True
        if release.state != RELEASE_RESERVED:
            return False
        started = as_utc(release.created_at)
        if started is None:
            return False
        return utcnow() - started > timedelta(seconds=self.stale_after_seconds())

    def release_status(self, name: str, version: int, user) -> dict:
        """How one publication stands, for the developer who sent it.

        Asking about an undetermined release also starts a look for its DOI on
        UVLHub, at most once a minute. The look runs in the background, so this
        answers at once with what is known now, and a later question gets what
        the look found.
        """
        spl = self.repository.get_by_name(name)
        if spl is None or self._hidden_from(spl, user):
            raise self.unknown_spl_error(name)
        if spl.owner_id != getattr(user, "id", None):
            raise self._refuse_existing(
                spl,
                "not_owner",
                _("'{name}' belongs to another developer.").format(name=spl.name),
            )
        release = self.releases.get_by_version(spl.id, version)
        if release is None:
            raise RegistryError(
                "unknown_release",
                _("'{name}' has no release {version}.").format(
                    name=spl.name, version=version
                ),
                404,
            )
        self._look_for(release)
        result = self._result(spl, release)
        result["detail"] = release.detail or ""
        return result

    def _due_for_a_look(self, release) -> bool:
        """Undetermined, and not looked for in the last minute."""
        if not self.is_undetermined(release):
            return False
        last = as_utc(release.checked_at)
        interval = timedelta(seconds=RECONCILE_INTERVAL_SECONDS)
        return last is None or utcnow() - last >= interval

    def _look_for(self, release) -> None:
        """Start looking for an undetermined release's DOI, without waiting.

        The time of the look is written before it starts, so the questions
        that arrive while it runs do not start another one.
        """
        if not self._due_for_a_look(release):
            return
        self.releases.update(release.id, checked_at=utcnow())
        jobs.start(self._reconcile_by_id, release.id)

    def _reconcile_by_id(self, release_id: int) -> None:
        """:meth:`reconcile`, for a job that only carries the id."""
        release = self.releases.get_by_id(release_id)
        if release is not None:
            self.reconcile(release, force=True)

    def reconcile(self, release, force: bool = False) -> bool:
        """Look on UVLHub for the DOI of a release nobody knows the outcome of.

        Settles it as published when, and only when, UVLHub serves exactly
        the bytes that were sent under a DOI no other release of the line
        holds: the sha256 of what comes back has to be the sha256 recorded at
        reservation. A name, a date or a version number would be a guess, and
        a guess is how a release ends up pointing at somebody else's model.

        Not finding it proves nothing either way, so the release stays as it
        was, with one exception: a reserved row that has gone stale becomes
        unknown, which is what it is. Nobody is publishing it any more and
        nobody knows whether a DOI exists.

        Asked at most once a minute per release unless ``force``. Returns True
        when it settled the release as published.
        """
        if not (
            self.is_undetermined(release) if force else self._due_for_a_look(release)
        ):
            return False
        self.releases.update(release.id, checked_at=utcnow())

        spl = self.repository.get_by_id(release.spl_id)
        if spl is None:
            return False
        try:
            found = self._find_published_copy(spl, release)
        except (uvlhub.UvlhubError, TypeError, ValueError) as exc:
            logger.warning(
                "Could not look for the DOI of release %s of %s: %s",
                release.version,
                spl.name,
                exc,
            )
            found = None

        if found is None:
            if release.state == RELEASE_RESERVED:
                self._settle(
                    release,
                    RELEASE_UNKNOWN,
                    verification=VERIFICATION_UNKNOWN,
                    detail=_(
                        "The publication did not report back and UVLHub holds "
                        "no DOI for this model yet. The registry keeps looking."
                    ),
                )
            return False

        settled = self._settle(
            release,
            RELEASE_PUBLISHED,
            doi=found["doi"],
            filename=found["file"],
            uvlhub_dataset_id=found["dataset_id"] or release.uvlhub_dataset_id,
            verification=VERIFICATION_MATCH,
            detail=_(
                "Found on UVLHub after the publication stopped listening. "
                "{doi} serves exactly the model that was sent."
            ).format(doi=found["doi"]),
        )
        if settled.state != RELEASE_PUBLISHED or settled.doi != found["doi"]:
            return False
        self._point_line_at(spl, settled, found["file"], found["dataset_id"])
        logger.info(
            "Release %s of %s found on UVLHub as %s.",
            settled.version,
            spl.name,
            found["doi"],
        )
        return True

    def reconcile_all(self, spl: Spl | None = None) -> list[tuple]:
        """Look for every undetermined release, or every one of one line.

        For an administrator, so the once a minute limit does not apply.
        Returns ``(release, settled)`` pairs.
        """
        rows = self.releases.list_undetermined(
            self.stale_after_seconds(), spl.id if spl is not None else None
        )
        return [(row, self.reconcile(row, force=True)) for row in rows]

    def _reconcile_line(self, name: str, user) -> None:
        """Look for every undetermined release of a line its owner publishes to."""
        spl = self.repository.get_by_name(name)
        if spl is None or spl.owner_id != getattr(user, "id", None):
            return
        for release in self.releases.list_undetermined(
            self.stale_after_seconds(), spl.id
        ):
            self.reconcile(release)

    def _find_published_copy(self, spl: Spl, release) -> dict | None:
        """The DOI under which UVLHub serves exactly this release's bytes.

        Looks in the lineage of the dataset the release touched, newest first,
        and only at DOIs no release of this line already holds.
        """
        dataset_id = _as_int(release.uvlhub_dataset_id or spl.uvlhub_dataset_id)
        if not dataset_id and spl.latest_doi:
            dataset_id = _as_int(uvlhub.lookup_doi(spl.latest_doi).get("dataset_id"))
        if not dataset_id:
            # The upload itself never reported back, so UVLHub never said
            # which dataset it made. There is nowhere to look.
            return None

        lineage = uvlhub.versions(dataset_id)
        known = {row.doi for row in self.releases.list_for_spl(spl.id) if row.doi}
        known.add(spl.latest_doi or "")
        candidates = [
            entry
            for entry in reversed(lineage.get("versions") or [])
            if isinstance(entry, dict)
            and str(entry.get("doi") or "").strip()
            and str(entry.get("doi")).strip() not in known
        ]
        for entry in candidates[:RECONCILE_MAX_CANDIDATES]:
            doi = str(entry["doi"]).strip()
            try:
                described = uvlhub.lookup_doi(doi)
                remote_name, raw_url = uvlhub.pick_remote_file(
                    described.get("files"), release.filename
                )
                served = uvlhub.fetch_published(
                    raw_url
                    or uvlhub.raw_url_for(
                        spl.uvl_mirror or DEFAULT_MIRROR, doi, remote_name
                    )
                )
            except uvlhub.UvlhubError as exc:
                logger.info("Could not read %s back from UVLHub: %s", doi, exc)
                continue
            if hashlib.sha256(served).hexdigest() == release.content_sha256:
                return {
                    "doi": doi,
                    "file": remote_name,
                    "dataset_id": _as_int(
                        entry.get("dataset_id") or described.get("dataset_id")
                    ),
                }
        return None

    # ── Authorship, taken server side ─────────────────────────────────

    def author_for(self, user) -> dict:
        """Who a publication is credited to.

        Taken from the publishing developer's own profile, never from the
        request. A free text author on a permanent DOI would let anyone put
        anyone else's name on a model.

        The credit carries a name and nothing else, because a name and nothing
        else is what a SPLENT profile holds. Filling in an affiliation or an
        ORCID from anywhere would be inventing them, and they would be
        inventing them onto a permanent record.
        """
        name = self._profile_name(user)
        # The profile is absent or empty. Credit the marketplace rather than
        # guess at a person, and never fall back to the email address: it would
        # end up on a permanent public record.
        return {"name": name or DEFAULT_AUTHOR}

    def _profile_name(self, user) -> str:
        """The publisher's own name, if the product installs profiles at all.

        The profile feature (splent-io/splent_feature_profile) registers
        ``UserProfileService`` and exposes exactly two methods, of which
        ``get_by_user_id(user_id)`` is the one that reads. The UserProfile it
        returns carries ``name`` and ``surname``, and nothing else about a
        person: there is no display name helper, no affiliation and no ORCID.

        A product need not install profiles, and one that does may have a user
        who never filled the form in, so both are answered with an empty string
        rather than an error.
        """
        user_id = getattr(user, "id", None)
        if user_id is None:
            return ""
        profile_service = self._profile_service()
        if profile_service is None:
            return ""
        try:
            profile = profile_service.get_by_user_id(user_id)
        except Exception:  # noqa: BLE001 - a profile must never break a release
            logger.exception("Could not read the publisher's profile.")
            return ""
        if profile is None:
            return ""
        parts = [
            str(getattr(profile, field, "") or "").strip()
            for field in ("name", "surname")
        ]
        return " ".join(part for part in parts if part)

    @staticmethod
    def _profile_service():
        """The profile feature's service, if the product installs it.

        Resolved through the locator so a refinement can override it, and
        tolerated absent so this feature still works in a product built without
        profiles.
        """
        try:
            return get_service_class(current_app, "UserProfileService")()
        except (KeyError, RuntimeError):
            return None

    # ── Administration ────────────────────────────────────────────────

    def stuck_releases(self, older_than_hours: int = 1):
        """Releases whose outcome nobody knows yet."""
        return self.releases.list_stuck(older_than_hours)

    def releases_to_settle(self, older_than_hours: int = 1) -> list:
        """The stuck releases, and those whose outcome is unknown."""
        return [*self.stuck_releases(older_than_hours), *self.releases.list_unknown()]

    def settle_manually(
        self, release, doi: str = "", note: str = "", dataset_id=None
    ) -> None:
        """Record what an administrator found out about an undetermined release.

        With a DOI the release becomes published and the line's pointer moves
        onto it. Without one it becomes failed, which is what frees the same
        bytes to be published again.

        ``dataset_id`` is the UVLHub dataset the administrator found the DOI
        on. It is optional because it is not always knowable at settling time:
        a create path that timed out at the upload step leaves the release with
        no dataset id at all. When it is left out the line keeps whatever it
        had, and the next publication resolves the dataset from the DOI itself
        rather than starting a new one, which is what ``_adopt_dataset`` is
        for.

        Only a release nobody knows the outcome of can be settled. A release
        that already carries a DOI is a permanent public record, and letting a
        typed argument overwrite it would be the one destructive operation in
        a feature built entirely out of append only ones.
        """
        if release.state not in (RELEASE_RESERVED, RELEASE_UNKNOWN):
            raise RegistryError(
                "already_settled",
                _(
                    "Release {version} already settled as '{state}'. Only a "
                    "release whose outcome is unknown can be settled by hand."
                ).format(version=release.version, state=release.state),
                409,
            )

        doi = (doi or "").strip()
        if doi:
            try:
                dataset_id = int(dataset_id) if dataset_id else None
            except (TypeError, ValueError):
                dataset_id = None
            self.releases.update(
                release.id,
                state=RELEASE_PUBLISHED,
                doi=doi,
                uvlhub_dataset_id=dataset_id or release.uvlhub_dataset_id,
                verification=VERIFICATION_UNKNOWN,
                detail=note or _("Settled by an administrator."),
                completed_at=utcnow(),
            )
            spl = self.repository.get_by_id(release.spl_id)
            if spl is not None and release.version >= (spl.latest_version or 0):
                self.repository.update(
                    spl.id,
                    latest_doi=doi,
                    latest_file=release.filename,
                    latest_version=release.version,
                    uvlhub_dataset_id=dataset_id
                    or release.uvlhub_dataset_id
                    or spl.uvlhub_dataset_id,
                    state=SPL_PUBLISHED,
                )
            return
        self.releases.update(
            release.id,
            state=RELEASE_FAILED,
            verification=VERIFICATION_UNKNOWN,
            detail=note or _("Settled by an administrator. Nothing was minted."),
            completed_at=utcnow(),
        )

    def set_listed(self, spl: Spl, listed: bool) -> Spl:
        """Show a product line in the public index, or withdraw it from it.

        Withdrawing does not delete anything. The releases and their DOIs stay
        exactly where they are, because a DOI is permanent whatever this
        marketplace chooses to advertise.
        """
        return self.repository.update(spl.id, listed=bool(listed)) or spl


def _as_int(value) -> int | None:
    """A dataset id as UVLHub or the database handed it over, or None."""
    try:
        return int(value) if value else None
    except (TypeError, ValueError):
        return None
