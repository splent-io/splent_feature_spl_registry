"""Persistence for the registry.

Every quota count in here is a SQL ``COUNT``, never a number held in a Python
variable. The marketplace runs several workers, each with its own memory, so an
in-process counter would multiply the real allowance by the worker count and
would reset on every deploy. A COUNT in SQL gives the same answer from every
worker.

WHAT is counted matters as much as where. The quotas bound the marketplace's
single UVLHub key, so they count ``SplKeyCall`` rows, one of which is written
each time that key is about to be used. They used to count ``SplRelease`` rows,
which is a different question with a different answer: a model UVLHub refuses
is re-armed in place when it is sent again, exactly one row exists however many
times the relay ran, and every ceiling stayed frozen at 1. Counting the calls
counts the calls.

Being in SQL is also not the same as being safe under concurrency. A COUNT is a
snapshot read and the row that would change it is written later, so the two are
serialised by :mod:`splent_io.splent_feature_spl_registry.gate` rather than by
hope.
"""

from __future__ import annotations

from datetime import timedelta

from sqlalchemy import func, or_, select, update

from splent_io.splent_feature_auth.models import User
from splent_io.splent_feature_spl_registry.models import (
    RELEASE_PUBLISHED,
    RELEASE_RESERVED,
    RELEASE_UNKNOWN,
    FeatureListing,
    Spl,
    SplKeyCall,
    SplRelease,
    utcnow,
    window_start,
)
from splent_framework.repositories.BaseRepository import BaseRepository


class SplRepository(BaseRepository):
    def __init__(self):
        super().__init__(Spl)

    def get_by_name(self, name: str) -> Spl | None:
        if not name:
            return None
        return self.session.scalars(
            select(Spl).where(Spl.name == name).limit(1)
        ).first()

    def list_all(self) -> list[Spl]:
        """Every row, listed or not. For administrators only."""
        return list(self.session.scalars(select(Spl).order_by(Spl.name.asc())).all())

    def list_listed(self) -> list[Spl]:
        """The public index. The only listing an unauthenticated caller sees."""
        return list(
            self.session.scalars(
                select(Spl).where(Spl.listed.is_(True)).order_by(Spl.name.asc())
            ).all()
        )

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

    def settle(self, release_id: int, from_states, **fields) -> SplRelease | None:
        """Write a settlement, but only over a row still in one of ``from_states``.

        One UPDATE with the state in its WHERE clause, so the check and the
        write cannot be split by another worker settling the same row in
        between. Returns the row as it now stands, or None when it had already
        moved on and nothing was written.
        """
        result = self.session.execute(
            update(SplRelease)
            .where(SplRelease.id == release_id, SplRelease.state.in_(from_states))
            .values(**fields)
            .execution_options(synchronize_session=False)
        )
        self.session.commit()
        if result.rowcount != 1:
            return None
        release = self.session.get(SplRelease, release_id)
        if release is not None:
            self.session.refresh(release)
        return release

    def in_flight_for_spl(self, spl_id: int, stale_after_seconds: int):
        """A reserved release of this line that may still be publishing.

        Older than ``stale_after_seconds`` it cannot be: every call it makes is
        bounded by a timeout, so whoever was working on it is gone.
        """
        cutoff = (utcnow() - timedelta(seconds=stale_after_seconds)).replace(
            tzinfo=None
        )
        return self.session.scalars(
            select(SplRelease)
            .where(
                SplRelease.spl_id == spl_id,
                SplRelease.state == RELEASE_RESERVED,
                SplRelease.created_at >= cutoff,
            )
            .limit(1)
        ).first()

    def list_undetermined(
        self, stale_after_seconds: int, spl_id: int | None = None
    ) -> list[SplRelease]:
        """Releases nobody knows the outcome of: unknown, or reserved too long.

        A reserved row younger than ``stale_after_seconds`` is left out, since
        its publication may still be running and will answer for itself.
        """
        cutoff = (utcnow() - timedelta(seconds=stale_after_seconds)).replace(
            tzinfo=None
        )
        statement = select(SplRelease).where(
            or_(
                SplRelease.state == RELEASE_UNKNOWN,
                (SplRelease.state == RELEASE_RESERVED)
                & (SplRelease.created_at < cutoff),
            )
        )
        if spl_id is not None:
            statement = statement.where(SplRelease.spl_id == spl_id)
        return list(
            self.session.scalars(statement.order_by(SplRelease.created_at.asc())).all()
        )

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

    def list_unknown(self) -> list[SplRelease]:
        return SplRelease.query.filter_by(state=RELEASE_UNKNOWN).all()


class SplKeyCallRepository(BaseRepository):
    """The ledger of what has been spent of the one shared UVLHub key.

    Written once per relay invocation and never touched again, so every count
    below is the number of calls actually made in the window, whatever they
    settled as and however many of them share a release row.
    """

    def __init__(self):
        super().__init__(SplKeyCall)

    def record(self, spl_id: int, release_id, user_id) -> SplKeyCall:
        """Write down that the key is about to be used. Never conditional."""
        return self.create(
            spl_id=spl_id,
            release_id=release_id,
            user_id=user_id,
            commit=False,
        )

    # ── Quota counts, all in SQL ──────────────────────────────────────

    def count_recent(self, hours: int) -> int:
        """Every call made on the key in the window, by anybody.

        This is the ceiling that bounds the single marketplace key: the most
        the whole world can spend of it in one window.
        """
        return self._count(hours)

    def count_recent_for_user(self, user_id: int, hours: int) -> int:
        return self._count(hours, SplKeyCall.user_id == user_id)

    def count_recent_for_spl(self, spl_id: int, hours: int) -> int:
        return self._count(hours, SplKeyCall.spl_id == spl_id)

    def _count(self, hours: int, *conditions) -> int:
        # Every call counts, whatever came of it. A refused upload still spent
        # a call on the shared key, so it still spends the allowance;
        # otherwise a broken model could be retried without limit.
        statement = (
            select(func.count())
            .select_from(SplKeyCall)
            .where(SplKeyCall.created_at >= window_start(hours), *conditions)
        )
        return self.session.scalar(statement) or 0


class FeatureListingRepository(BaseRepository):
    def __init__(self):
        super().__init__(FeatureListing)

    def get_by_repository(self, repository: str) -> FeatureListing | None:
        return self.session.scalars(
            select(FeatureListing)
            .where(FeatureListing.repository == repository)
            .limit(1)
        ).first()

    def list_listed(self) -> list[FeatureListing]:
        """What the index builder reads. Withdrawn rows are left out."""
        return list(
            self.session.scalars(
                select(FeatureListing)
                .where(FeatureListing.listed.is_(True))
                .order_by(FeatureListing.repository.asc())
            ).all()
        )

    def list_all(self) -> list[FeatureListing]:
        """Every row, withdrawn ones too. For administrators only."""
        return list(
            self.session.scalars(
                select(FeatureListing).order_by(FeatureListing.repository.asc())
            ).all()
        )

    def count_for_user(self, user_id: int) -> int:
        """How many listings a developer made. Enforces the per user cap."""
        return (
            self.session.scalar(
                select(func.count())
                .select_from(FeatureListing)
                .where(FeatureListing.listed_by_id == user_id)
            )
            or 0
        )


class AccountRepository(BaseRepository):
    def __init__(self):
        super().__init__(User)

    def at(self, email: str) -> User | None:
        return User.query.filter_by(email=email).first()
