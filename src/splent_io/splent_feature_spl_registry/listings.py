"""Feature listings: which third party feature repositories the index reads.

A developer lists a feature with the same token that publishes product lines,
and ``splent feature:release`` does it for them when they are logged in. The
marketplace never fetches anything from the repository. It records the
reference, and the index builder reads the feature's contract from its forge
like it reads every other one, reporting a repository it cannot read instead
of indexing it. That keeps this endpoint free of outbound requests to hosts a
caller chose.
"""

from __future__ import annotations

import re

from flask import current_app
from sqlalchemy.exc import IntegrityError

from splent_io.splent_feature_spl_registry.gate import GateBusy, publishing_gate
from splent_io.splent_feature_spl_registry.i18n import translate as _
from splent_io.splent_feature_spl_registry.models import FeatureListing
from splent_io.splent_feature_spl_registry.repositories import (
    FeatureListingRepository,
)
from splent_io.splent_feature_spl_registry.services import RegistryError
from splent_framework.services.BaseService import BaseService

FEATURE_PREFIX = "splent_feature_"

_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
FEATURE_REPOSITORY = re.compile(
    rf"^(?P<host>{_LABEL}(?:\.{_LABEL})+(?::\d{{1,5}})?)"
    rf"/(?P<org>[a-z0-9][a-z0-9._-]{{0,99}})"
    rf"/(?P<name>{FEATURE_PREFIX}[a-z0-9_]{{1,100}})$"
)


def normalise_repository(raw) -> str | None:
    """``host/org/splent_feature_name`` in lower case, or None if it is not one.

    Takes what a person would paste as well, a URL with its scheme or a
    trailing ``.git``, and keeps one spelling of each repository, so the same
    feature cannot be listed twice under two forms.
    """
    if not isinstance(raw, str):
        return None
    value = raw.strip().lower()
    for scheme in ("https://", "http://"):
        value = value.removeprefix(scheme)
    value = value.rstrip("/").removesuffix(".git")
    if len(value) > 255 or not FEATURE_REPOSITORY.fullmatch(value):
        return None
    return value


class FeatureListingService(BaseService):
    def __init__(self):
        super().__init__(FeatureListingRepository())

    def index_payload(self) -> dict:
        listings = self.repository.list_listed()
        return {
            "total": len(listings),
            "repositories": [listing.to_dict() for listing in listings],
        }

    def list_all(self) -> list[FeatureListing]:
        return self.repository.list_all()

    def get(self, repository) -> FeatureListing | None:
        value = normalise_repository(repository)
        return self.repository.get_by_repository(value) if value else None

    def list_feature(self, raw, user) -> tuple[dict, bool]:
        """List a repository. Returns the listing and whether it is new.

        Listing a repository that is already listed is not an error, whoever
        listed it, so a release run twice gets the same answer twice.
        """
        repository = normalise_repository(raw)
        if repository is None:
            raise RegistryError(
                "invalid_repository",
                _(
                    "Send the repository as host/org/name, for example "
                    "git.splent.io/acme/splent_feature_notes. The name has to "
                    "start with splent_feature_."
                ),
                400,
            )
        existing = self.repository.get_by_repository(repository)
        if existing is not None:
            return self._existing(existing), False
        try:
            with publishing_gate(self.repository.session, self._gate_timeout()):
                existing = self.repository.get_by_repository(repository)
                if existing is not None:
                    return self._existing(existing), False
                self._check_quota(user)
                listing = self.repository.create(
                    repository=repository, listed_by_id=user.id
                )
        except GateBusy as exc:
            raise RegistryError(
                "registry_busy",
                _("The marketplace is busy right now. Try again in a moment."),
                503,
                retry_after=5,
            ) from exc
        except IntegrityError:
            # Listed by someone else between the read and the insert.
            self.repository.session.rollback()
            existing = self.repository.get_by_repository(repository)
            if existing is None:  # pragma: no cover - the constraint said it exists
                raise
            return self._existing(existing), False
        return listing.to_dict(), True

    def set_listed(self, listing: FeatureListing, listed: bool) -> FeatureListing:
        return self.repository.update(listing.id, listed=bool(listed)) or listing

    def _existing(self, listing: FeatureListing) -> dict:
        if not listing.listed:
            raise RegistryError(
                "listing_withdrawn",
                _("An administrator took {repository} out of this marketplace.").format(
                    repository=listing.repository
                ),
                403,
            )
        return listing.to_dict()

    def _check_quota(self, user) -> None:
        listed = self.repository.count_for_user(user.id)
        ceiling = int(current_app.config.get("SPL_REGISTRY_MAX_FEATURES_PER_USER", 50))
        if listed >= ceiling:
            raise RegistryError(
                "quota_exceeded",
                _("You have listed {listed} features, which is the limit.").format(
                    listed=listed
                ),
                429,
            )

    @staticmethod
    def _gate_timeout() -> int:
        return int(current_app.config.get("SPL_REGISTRY_GATE_TIMEOUT_SECONDS", 10))
