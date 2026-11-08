"""The registry of software product lines.

Which SPLs exist, who owns each one, and where its published UVL model
lives. The registry stores a POINTER to the
model (mirror, DOI, file name) and never the UVL content itself, so the
permanent record stays with UVLHub and this database keeps only the index.

Three tables, with three different lifetimes:

``Spl``
    Mutable. One row per product line, carrying the current pointer.

``SplRelease``
    Append only. One row per publication attempt, written BEFORE the
    irreversible call to UVLHub and settled afterwards. It is the only place
    that can answer "did a DOI get minted for these bytes", which is the whole
    reason it is written first.

``SplKeyCall``
    Append only, and never updated. One row per invocation of the marketplace's
    single UVLHub key. Releases cannot do this job: a model that is refused and
    sent again RE-ARMS its release row rather than inserting a second one, so
    counting release rows says one call was made where ten were. That table
    answers "what does this line hold"; this one answers "how much of the
    shared key has been spent", which is the question the quotas exist to
    bound.
"""

from datetime import datetime, timedelta, timezone

from splent_framework.db import db

# ── Release states ────────────────────────────────────────────────────
# A release is reserved before UVLHub is called and settled after. The three
# terminal states are deliberately distinct: only FAILED is safe to retry.

# Row written, UVLHub not called yet or the call is still in flight. A row left
# in this state for longer than any call could take means the process died mid
# publication, so the outcome is unknown until the registry looks.
RELEASE_RESERVED = "reserved"
# UVLHub minted a DOI and it is recorded here.
RELEASE_PUBLISHED = "published"
# UVLHub answered with a refusal. Nothing was minted, so the same bytes may be
# sent again once the cause is fixed.
RELEASE_FAILED = "failed"
# UVLHub could not be reached, timed out, or answered something unreadable
# after the irreversible call started. A DOI may or may not exist. Retrying
# blindly could mint a second permanent DOI for the same model, so it never
# happens. The registry looks instead: a DOI that UVLHub serves these exact
# bytes under settles the release as published, and nothing else settles it.
RELEASE_UNKNOWN = "unknown"

TERMINAL_STATES = (RELEASE_PUBLISHED, RELEASE_FAILED, RELEASE_UNKNOWN)

# Which states each settlement may overwrite. Two parties can settle the same
# release: the publication itself, when UVLHub finally answers, and the
# registry looking for its DOI because it took too long. Whichever arrives
# second must not erase what the first one learned.
#
# A DOI from UVLHub is the strongest evidence there is, so it lands over
# anything that is not already a DOI. A refusal lands over a guess. "Nobody
# knows" only ever lands on a row nobody has settled yet.
SETTLES_FROM = {
    RELEASE_PUBLISHED: (RELEASE_RESERVED, RELEASE_UNKNOWN, RELEASE_FAILED),
    RELEASE_FAILED: (RELEASE_RESERVED, RELEASE_UNKNOWN),
    RELEASE_UNKNOWN: (RELEASE_RESERVED,),
}

# ── Verification outcomes ─────────────────────────────────────────────
# After publishing, the raw file is downloaded from UVLHub and compared with
# what was sent, exactly as `splent spl:publish` did.

VERIFICATION_PENDING = "pending"
# The bytes served by UVLHub are identical to the bytes received here.
VERIFICATION_MATCH = "match"
# UVLHub serves something else. The DOI exists and is recorded, but the content
# behind it is not what the developer sent.
VERIFICATION_MISMATCH = "mismatch"
# The download failed. Says nothing about the content either way.
VERIFICATION_UNKNOWN = "unknown"
# Row seeded for a line published before this registry existed. Never claims
# the content was checked.
VERIFICATION_IMPORTED = "imported"

# ── SPL states ────────────────────────────────────────────────────────

# Registered, no DOI yet.
SPL_DRAFT = "draft"
# At least one release carries a DOI.
SPL_PUBLISHED = "published"
# An administrator stopped this line from accepting releases.
SPL_BLOCKED = "blocked"

# An SPL name is also the UVL root feature name and a directory name, so it is
# restricted to what is safe in all three places.
MAX_NAME_LENGTH = 100
DEFAULT_MIRROR = "uvlhub.io"


def utcnow() -> datetime:
    """Timezone aware now, so every comparison in this feature is in UTC."""
    return datetime.now(timezone.utc)


def as_utc(value):
    """Reattach UTC to a value read back from the database.

    MySQL DATETIME columns carry no offset, so a timestamp written as aware
    comes back naive. Comparing that against an aware now() raises TypeError,
    which is why every read of a stored timestamp goes through here.
    """
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def window_start(hours: int) -> datetime:
    """The naive UTC lower bound of a rolling window, for SQL comparison.

    Quota counts run in SQL against DATETIME columns holding naive UTC, so the
    bound handed to the query has to be naive too.
    """
    return (utcnow() - timedelta(hours=hours)).replace(tzinfo=None)


class Spl(db.Model):
    """One software product line."""

    __tablename__ = "spl"

    id = db.Column(db.Integer, primary_key=True)

    # Equal to the UVL root feature name. Unique across the marketplace, which
    # is what makes /api/v1/spls/<name> unambiguous.
    name = db.Column(
        db.String(MAX_NAME_LENGTH), nullable=False, unique=True, index=True
    )
    description = db.Column(db.Text, nullable=False, default="")

    # The developer allowed to publish releases. NULL means the line belongs to
    # the marketplace itself (the seeded founding lines), and no
    # developer can publish to it until an administrator assigns an owner.
    owner_id = db.Column(
        db.Integer, db.ForeignKey("user.id"), nullable=True, index=True
    )

    # The UVLHub dataset every release of this line versions. Written only from
    # UVLHub's own response, NEVER from a request field: the marketplace key
    # satisfies UVLHub's ownership check for every dataset it owns, so a client
    # supplied id would let one developer push a version onto another's model.
    uvlhub_dataset_id = db.Column(db.Integer, nullable=True)

    # The pointer, one to one with the [spl.uvl] table of a metadata.toml.
    uvl_mirror = db.Column(db.String(100), nullable=False, default=DEFAULT_MIRROR)
    latest_doi = db.Column(db.String(128), nullable=False, default="")
    latest_file = db.Column(db.String(255), nullable=False, default="")
    latest_version = db.Column(db.Integer, nullable=False, default=0)

    state = db.Column(db.String(20), nullable=False, default=SPL_DRAFT)

    # Whether this line appears in the public index. True for everything a
    # developer registers, so the registry stays a complete public catalogue.
    #
    # An administrator can turn it off, and that is the ONLY thing that makes
    # the publishing endpoint answer 404 instead of 403 for a line that is not
    # yours. The two have to move together: a 403 says "this name is taken",
    # which is free to say about a line anybody can already read in
    # GET /api/v1/spls, and is a disclosure about one they cannot. So the
    # listing and the refusal read the same flag, and there is exactly one of
    # it.
    #
    # What that buys, stated honestly rather than optimistically. A withdrawn
    # line answers a stranger exactly what an unregistered name answers, and
    # BEFORE it answers, it is measured against the same quotas an attempt to
    # claim a free name would meet. So a caller who cannot claim gets the same
    # 429 for both, and the "own five lines, then probe for ever, for free"
    # walk is closed. What is left is that a caller who CAN claim learns the
    # difference by claiming: a free name answers 201 and a withdrawn one 404.
    # That costs one of the few product lines they are allowed to own, leaves a
    # permanent publicly listed line with their name on it, and stops entirely
    # at their ceiling. Bounded and audited rather than impossible, which is
    # what a registry of unique names can actually promise.
    listed = db.Column(db.Boolean, nullable=False, default=True)

    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)
    updated_at = db.Column(db.DateTime, nullable=False, default=utcnow, onupdate=utcnow)

    # One directional on purpose: a backref would mean editing auth's User
    # model, and shared features are never modified.
    owner = db.relationship("User", foreign_keys=[owner_id])

    releases = db.relationship(
        "SplRelease",
        back_populates="spl",
        order_by="SplRelease.version.desc()",
        cascade="all, delete-orphan",
    )

    @property
    def is_published(self) -> bool:
        return bool(self.latest_doi)

    @property
    def is_listed(self) -> bool:
        """Whether the world can see this line exists.

        Read by the public index, by the public page and by the publishing
        endpoint when it decides between 403 and 404. One flag, three readers,
        so they cannot drift apart and turn the write path into an oracle for
        names the read path hides.
        """
        return bool(self.listed)

    @property
    def accepts_releases(self) -> bool:
        return self.state != SPL_BLOCKED

    def uvl_pointer(self) -> dict:
        """The pointer in the exact shape metadata.toml's [spl.uvl] carries."""
        return {
            "mirror": self.uvl_mirror or DEFAULT_MIRROR,
            "doi": self.latest_doi or "",
            "file": self.latest_file or "",
        }

    def to_summary(self) -> dict:
        """The line's pointer plus the registry state.

        This is what the splent CLI and the marketplace index builder read, so
        it has to be complete on its own.
        """
        return {
            "name": self.name,
            "description": self.description or "",
            "uvl": self.uvl_pointer(),
            "version": self.latest_version,
            "state": self.state,
            "published": self.is_published,
            "created_at": _iso(self.created_at),
            "updated_at": _iso(self.updated_at),
        }

    def __repr__(self):
        return f"Spl<{self.name}>"


class SplRelease(db.Model):
    """One publication attempt for one SPL. Append only.

    The row exists before UVLHub is called. If the process dies between the
    call and the update, the row is still here in the reserved state, which is
    how the marketplace knows a DOI may have been minted and refuses to tell
    the developer that retrying is safe.

    "Append only" here means: a release row is never deleted, and never comes
    to stand for different bytes than the ones it was created for. The single
    exception is a row that settled as FAILED, which by definition minted
    nothing: sending the same bytes again re-arms that row rather than
    inserting a second one, because the unique constraint on
    (spl_id, content_sha256) is what makes republication idempotent in the
    first place. The retry takes a fresh version number so versions stay in
    publication order, and ``attempts`` records that it happened.
    """

    __tablename__ = "spl_release"
    __table_args__ = (
        # One row per version of a line.
        db.UniqueConstraint("spl_id", "version", name="uq_spl_release_version"),
        # Republishing identical bytes is idempotent: the second attempt hits
        # this constraint and is answered with the DOI the first one minted,
        # instead of minting a second permanent DOI for the same model.
        db.UniqueConstraint("spl_id", "content_sha256", name="uq_spl_release_content"),
    )

    id = db.Column(db.Integer, primary_key=True)
    spl_id = db.Column(db.Integer, db.ForeignKey("spl.id"), nullable=False, index=True)

    version = db.Column(db.Integer, nullable=False)
    doi = db.Column(db.String(128), nullable=False, default="")

    # sha256 of the exact bytes received, hex encoded. Also the idempotency key.
    content_sha256 = db.Column(db.String(64), nullable=False)
    size_bytes = db.Column(db.Integer, nullable=False, default=0)
    filename = db.Column(db.String(255), nullable=False, default="")

    # The UVLHub dataset this attempt touched, written as soon as UVLHub hands
    # it over and BEFORE the publish call. If publishing then times out, this
    # is the only thread back to whatever may have been minted.
    uvlhub_dataset_id = db.Column(db.Integer, nullable=True)
    # How many times these bytes have been sent. Only ever bumped for a release
    # that settled as failed, which by definition minted nothing.
    attempts = db.Column(db.Integer, nullable=False, default=0)

    # The developer whose token was presented. NULL for seeded rows, which
    # predate any developer account.
    published_by_id = db.Column(
        db.Integer, db.ForeignKey("user.id"), nullable=True, index=True
    )
    # Frozen at publication time: the profile it was taken from may change
    # later, but the attribution attached to a permanent DOI must not drift.
    author_name = db.Column(db.String(200), nullable=False, default="")

    state = db.Column(
        db.String(20), nullable=False, default=RELEASE_RESERVED, index=True
    )
    verification = db.Column(
        db.String(20), nullable=False, default=VERIFICATION_PENDING
    )
    # Human readable outcome, shown on the public page and returned to the CLI.
    detail = db.Column(db.Text, nullable=False, default="")

    created_at = db.Column(db.DateTime, nullable=False, default=utcnow, index=True)
    completed_at = db.Column(db.DateTime)
    # The last time the registry asked UVLHub whether this release minted a
    # DOI. Only an undetermined release is ever asked about, and never more
    # than once a minute, however often its publisher polls.
    checked_at = db.Column(db.DateTime, nullable=True)

    spl = db.relationship("Spl", back_populates="releases")
    published_by = db.relationship("User", foreign_keys=[published_by_id])

    @property
    def is_settled(self) -> bool:
        return self.state in TERMINAL_STATES

    @property
    def is_published(self) -> bool:
        return self.state == RELEASE_PUBLISHED

    def to_dict(self, publisher_label: str = "") -> dict:
        return {
            "version": self.version,
            "doi": self.doi or "",
            "state": self.state,
            "verification": self.verification,
            "content_sha256": self.content_sha256,
            "size_bytes": self.size_bytes,
            "file": self.filename or "",
            "attempts": self.attempts,
            "author": self.author_name or "",
            "published_by": publisher_label,
            "created_at": _iso(self.created_at),
            "completed_at": _iso(self.completed_at),
        }

    def __repr__(self):
        return f"SplRelease<spl={self.spl_id} v{self.version} {self.state}>"


class SplKeyCall(db.Model):
    """One invocation of the marketplace's single UVLHub key. Append only.

    The marketplace holds ONE key for everybody, and every call on it is either
    irreversible or a cost somebody else now cannot spend. The quotas exist to
    bound that, and until this table existed they were counting the wrong
    thing: a COUNT of release rows, where a release row is re-armed rather than
    duplicated when the same bytes are sent again. A developer whose model
    UVLHub refuses could therefore retry for ever, because every retry updated
    row 1 and every ceiling kept reading "1 of 10".

    So the ledger is separate from the releases, and the rule is one line long:
    a row is written here immediately before the key is used, in the same
    committed transaction as the reservation, and nothing ever updates or
    deletes it.

    It carries no foreign keys on purpose. It is an audit record of what was
    spent, and it has to survive the deletion of the line or the release it
    describes rather than be deleted with them.
    """

    __tablename__ = "spl_key_call"

    id = db.Column(db.Integer, primary_key=True)

    # Which line and which attempt this call was made for. Plain integers, not
    # references: see the class docstring.
    spl_id = db.Column(db.Integer, nullable=False, index=True)
    release_id = db.Column(db.Integer, nullable=True)
    # The developer whose token was presented. NULL only for a call made by an
    # administrative path with no developer behind it.
    user_id = db.Column(db.Integer, nullable=True, index=True)

    created_at = db.Column(db.DateTime, nullable=False, default=utcnow, index=True)

    def __repr__(self):
        return f"SplKeyCall<spl={self.spl_id} release={self.release_id}>"


class FeatureListing(db.Model):
    """One feature repository a developer asked the marketplace to list.

    The index builder reads every listed row alongside the orgs and repos of
    its curated registry.toml, and builds each entry from the repository's
    own contract at its latest released tag. So this table holds where to
    look and nothing else: no description, no version, nothing a listing
    could get wrong about the feature.

    Listing is not ownership. A second developer listing the same repository
    is told it is already listed, and the row keeps whoever listed it first,
    which is what the per developer ceiling counts.
    """

    __tablename__ = "feature_listing"

    id = db.Column(db.Integer, primary_key=True)

    # ``host/org/splent_feature_name``, lower case. Always with its host, so
    # the index never has to guess which forge a bare ``org/name`` meant.
    repository = db.Column(db.String(255), nullable=False, unique=True, index=True)

    listed_by_id = db.Column(
        db.Integer, db.ForeignKey("user.id"), nullable=True, index=True
    )

    # An administrator can withdraw a listing. The row stays, so listing the
    # repository again is refused instead of quietly bringing it back.
    listed = db.Column(db.Boolean, nullable=False, default=True)

    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)

    listed_by = db.relationship("User", foreign_keys=[listed_by_id])

    def to_dict(self) -> dict:
        return {"repository": self.repository, "listed_at": _iso(self.created_at)}

    def __repr__(self):
        return f"FeatureListing<{self.repository}>"


def _iso(value):
    value = as_utc(value)
    return value.isoformat() if value is not None else None
