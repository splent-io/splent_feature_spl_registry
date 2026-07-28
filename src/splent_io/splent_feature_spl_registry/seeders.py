"""The product lines splent_catalog used to hold, as data rather than files.

``splent db:seed`` runs this. It exists because splent_catalog is going away,
and a seeder that reads the directory would go away with it. Everything the
three metadata.toml files carried is written out below instead, verbatim, so
the registry can be rebuilt from an empty database on a machine where that
directory never existed.

A metadata.toml held exactly five values::

    [spl]
    name = "cms_spl"
    description = "..."

    [spl.uvl]
    mirror = "uvlhub.io"
    doi = "10.5281/zenodo.21610307"
    file = "cms_spl.uvl"

All five are here, and the DOI is the one that matters: it is the permanent
pointer to a model that is already published on UVLHub, and nothing can mint it
again.

Three things this seeder deliberately does not do.

It never touches a line that is already registered. Not its visibility, not its
state, not its pointer, not its releases. See ``SplRegistrySeeder``.

It leaves every line WITHOUT an owner. These were published before the registry
existed and before anyone held a splent token, so there is no developer to
credit. No owner also means no developer can publish to them, which is what
stops the first person to guess the name from taking over a published line.
``splent feature:spl_registry set-owner <spl> <email>`` hands one over.

It records the imported release with an EMPTY content digest. The digest is the
idempotency key, and returning "already published, here is your DOI" on the
strength of it is a promise about what that DOI serves. Nothing here has
compared these bytes with what UVLHub serves, so there is no such promise to
make, and inventing one would mean a later publication of genuinely different
content could be answered with this DOI. An empty digest is 0 characters where
a real one is 64, so it can never collide with a real payload.
"""

from splent_io.splent_feature_spl_registry.models import (
    RELEASE_PUBLISHED,
    SPL_PUBLISHED,
    VERIFICATION_IMPORTED,
    Spl,
    SplRelease,
    utcnow,
)
from splent_framework.seeders.BaseSeeder import BaseSeeder

# Copied from splent_catalog/<name>/metadata.toml, one entry per file, before
# that directory was deleted. Adding a line here is how a product line that
# predates the registry gets into it.
CATALOG = (
    {
        "name": "cms_spl",
        "description": (
            "Websites assembled from real content features (theme, team, "
            "events, news, projects and more) with a public shell and an admin "
            "back-office"
        ),
        "mirror": "uvlhub.io",
        "doi": "10.5281/zenodo.21610307",
        "file": "cms_spl.uvl",
    },
    {
        "name": "marketplace_spl",
        "description": "",
        "mirror": "uvlhub.io",
        "doi": "10.5281/zenodo.21610309",
        "file": "marketplace_spl.uvl",
    },
    {
        "name": "sample_splent_spl",
        "description": (
            "Sample SPL with authentication, profile, mail, and session "
            "management features"
        ),
        "mirror": "uvlhub.io",
        # The published file is named after the app, not after the product
        # line. Kept as it is, because it is what the DOI actually serves.
        "doi": "10.5281/zenodo.20837624",
        "file": "sample_splent_app.uvl",
    },
)

IMPORTED_NOTE = "Published before the registry existed. Recorded from metadata.toml."


class SplRegistrySeeder(BaseSeeder):
    """Write the catalogue into the registry, as many times as you like.

    Idempotent on the SPL name, and idempotent in the way that matters: a line
    that is already in the registry is LEFT ALONE. Only a line that is missing
    is written.

    It used to refresh each line on every run, which sounded harmless and was
    not. ``splent db:seed`` is the documented successor to import-catalog, so
    it is a routine command: a fresh environment, a redeploy, a step in CI.
    Every one of those runs reverted the one moderation control the whole
    403/404 design rests on, because ``spl.listed = True`` was written
    unconditionally. An administrator who took a model down with
    ``splent feature:spl_registry visibility cms_spl withdrawn`` got it back in
    the public index at the next seed, with no warning. The same write rolled
    the public pointer back to a 2026 constant while leaving ``latest_version``
    alone, so a line on release 3 advertised version 3 pointing at release 1's
    DOI.

    A seeder's job is to make an empty database usable. Deciding what an
    administrator may withdraw, or where a line that has since been published
    points, is not a seeder's job.
    """

    def run(self):
        for entry in CATALOG:
            spl = self._ensure_spl(entry)
            if spl is not None:
                self._ensure_release(spl, entry)
        self.db.session.commit()

    def _ensure_spl(self, entry: dict) -> Spl | None:
        """Create the line if the registry has never heard of it.

        Returns None when it already exists, which is also the signal not to
        touch its releases.
        """
        existing = (
            self.db.session.query(Spl).filter_by(name=entry["name"]).one_or_none()
        )
        if existing is not None:
            return None

        spl = Spl(
            name=entry["name"],
            description=entry["description"],
            uvl_mirror=entry["mirror"],
            latest_doi=entry["doi"],
            latest_file=entry["file"],
            latest_version=1,
            state=SPL_PUBLISHED,
            listed=True,
        )
        self.db.session.add(spl)
        self.db.session.flush()
        return spl

    def _ensure_release(self, spl: Spl, entry: dict) -> None:
        release = (
            self.db.session.query(SplRelease)
            .filter_by(spl_id=spl.id, version=1)
            .one_or_none()
        )
        if release is not None:
            return

        self.db.session.add(
            SplRelease(
                spl_id=spl.id,
                version=1,
                content_sha256="",
                doi=entry["doi"],
                filename=entry["file"],
                state=RELEASE_PUBLISHED,
                verification=VERIFICATION_IMPORTED,
                detail=IMPORTED_NOTE,
                attempts=1,
                completed_at=utcnow(),
            )
        )
        self.db.session.flush()
