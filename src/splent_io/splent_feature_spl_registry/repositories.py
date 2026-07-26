"""Persistence for the registry.

Every quota count in here is a SQL ``COUNT``, never a number held in a Python
variable. The marketplace runs several workers, each with its own memory, so an
in-process counter would multiply the real allowance by the worker count and
would reset on every deploy. A COUNT over the append only release table gives
the same answer from every worker.
"""

from __future__ import annotations

from sqlalchemy import func, select

from splent_io.splent_feature_spl_registry.models import (
    RELEASE_PUBLISHED,
    RELEASE_RESERVED,
    Spl,
    SplRelease,
    window_start,
)
from splent_framework.repositories.BaseRepository import BaseRepository


class SplRepository(BaseRepository):
    def __init__(self):
        super().__init__(Spl)

    def get_by_name(self, name: str) -> Spl | None:
        if not name:
            return None
        return self.session.scalars(select(Spl).where(Spl.name == name).limit(1)).first()

    def list_all(self) -> list[Spl]:
        return list(self.session.scalars(select(Spl).order_by(Spl.name.asc())).all())

    def list_for_owner(self, user_id: int) -> list[Spl]:
        return list(
            self.session.scalars(
                select(Spl).where(Spl.owner_id == user_id).order_by(Spl.name.asc())
            ).all()
        )

    def count_for_owner(self, user_id: int) -> int:
        """How many lines a developer already owns. Enforces the per user cap."""
        return (
            self.session.scalar(
                select(func.count()).select_from(Spl).where(Spl.owner_id == user_id)
            )
            or 0
        )


class SplReleaseRepository(BaseRepository):
    def __init__(self):
        super().__init__(SplRelease)

    def list_for_spl(self, spl_id: int) -> list[SplRelease]:
        return list(
            self.session.scalars(
                select(SplRelease)
                .where(SplRelease.spl_id == spl_id)
                .order_by(SplRelease.version.desc(), SplRelease.id.desc())
            ).all()
        )

    def get_by_content(self, spl_id: int, content_sha256: str) -> SplRelease | None:
        """The release that already carries these exact bytes, if there is one.

        This is the idempotency lookup: the same model published twice returns
        the first DOI instead of minting a second permanent one.
        """
        return self.session.scalars(
            select(SplRelease)
            .where(
                SplRelease.spl_id == spl_id,
                SplRelease.content_sha256 == content_sha256,
            )
            .limit(1)
        ).first()

    def get_by_version(self, spl_id: int, version: int) -> SplRelease | None:
        return self.session.scalars(
            select(SplRelease)
            .where(SplRelease.spl_id == spl_id, SplRelease.version == version)
            .limit(1)
        ).first()

    def next_version(self, spl_id: int) -> int:
        """One past the highest version ever reserved for this line.

        Reads the table rather than a counter on the Spl row, so a release that
        failed still burns its version number and two publishers racing cannot
        settle on the same one. The unique constraint decides the race either
        way; this only keeps it rare.
        """
        highest = (
            self.session.scalar(
                select(func.max(SplRelease.version)).where(SplRelease.spl_id == spl_id)
            )
            or 0
        )
        return int(highest) + 1

    def latest_published(self, spl_id: int) -> SplRelease | None:
        return self.session.scalars(
            select(SplRelease)
            .where(
                SplRelease.spl_id == spl_id,
                SplRelease.state == RELEASE_PUBLISHED,
            )
            .order_by(SplRelease.version.desc())
            .limit(1)
        ).first()

    def list_stuck(self, older_than_hours: int = 1) -> list[SplRelease]:
        """Reserved rows old enough that nobody is still working on them.

        Each one is a publication whose outcome nobody knows: a DOI may exist
        for it. They are surfaced rather than cleaned up, because guessing
        would be the exact mistake this design exists to avoid.
        """
        return list(
            self.session.scalars(
                select(SplRelease)
                .where(
                    SplRelease.state == RELEASE_RESERVED,
                    SplRelease.created_at < window_start(older_than_hours),
                )
                .order_by(SplRelease.created_at.asc())
            ).all()
        )

    # ── Quota counts, all in SQL ──────────────────────────────────────

    def count_recent(self, hours: int) -> int:
        """Every release attempt in the window, whoever made it.

        This is the ceiling that bounds the single marketplace key: the most
        the whole world can spend of it in one window.
        """
        return self._count(hours)

    def count_recent_for_user(self, user_id: int, hours: int) -> int:
        return self._count(hours, SplRelease.published_by_id == user_id)

    def count_recent_for_spl(self, spl_id: int, hours: int) -> int:
        return self._count(hours, SplRelease.spl_id == spl_id)

    def _count(self, hours: int, *conditions) -> int:
        # Every row counts, whatever it settled as. A refused release still
        # cost a call on the shared key, so it still spends the allowance;
        # otherwise a broken model could be retried without limit.
        statement = (
            select(func.count())
            .select_from(SplRelease)
            .where(SplRelease.created_at >= window_start(hours), *conditions)
        )
        return self.session.scalar(statement) or 0
