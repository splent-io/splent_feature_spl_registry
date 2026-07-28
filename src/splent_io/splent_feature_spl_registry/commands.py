"""CLI commands contributed by splent_feature_spl_registry.

Exposed under the ``feature:spl_registry`` group and run inside the active
product's Flask app context::

    splent feature:spl_registry import-catalog
    splent feature:spl_registry list
    splent feature:spl_registry stuck
    splent feature:spl_registry settle <spl> <version> [--doi ...]
    splent feature:spl_registry set-owner <spl> <email>
    splent feature:spl_registry visibility <spl> public|withdrawn
"""

from __future__ import annotations

import hashlib
import os
import tomllib
from pathlib import Path

import click

from splent_io.splent_feature_spl_registry.models import (
    DEFAULT_MIRROR,
    RELEASE_PUBLISHED,
    RELEASE_UNKNOWN,
    SPL_DRAFT,
    SPL_PUBLISHED,
    VERIFICATION_IMPORTED,
    Spl,
    SplRelease,
    utcnow,
)
from splent_io.splent_feature_spl_registry.services import (
    RegistryError,
    SplRegistryService,
)
from splent_io.splent_feature_spl_registry.uvl import (
    UvlSyntaxError,
    parse_uvl_structure,
)
from splent_framework.db import db

DEFAULT_CATALOG = "/workspace/splent_catalog"


def _catalog_path(path: str | None) -> Path:
    """Where the metadata.toml files live, until the day they do not."""
    if path:
        return Path(path)
    return Path(os.getenv("SPLENT_CATALOG_PATH", DEFAULT_CATALOG))


def _read_metadata(metadata_path: Path) -> dict:
    with metadata_path.open("rb") as handle:
        return tomllib.load(handle).get("spl", {})


@click.command("import-catalog")
@click.option(
    "--path",
    default=None,
    help="Directory holding the <spl>/metadata.toml files. Defaults to the "
    "workspace's splent_catalog.",
)
@click.option(
    "--owner",
    default=None,
    help="Email of the developer to record as owner. Left unset, the lines "
    "belong to the marketplace and no developer can publish to them until an "
    "administrator assigns one.",
)
@click.option("--dry-run", is_flag=True, help="Show what would change, change nothing.")
def import_catalog(path, owner, dry_run):
    """Move splent_catalog into the registry.

    splent_catalog is a handful of metadata.toml files, each holding a name, a
    description and a DOI pointer for one product line. That is exactly what
    the Spl table holds, so this reads them and writes the rows, and the
    directory can then be deleted without losing anything.

    Runs as many times as you like. A line that is already registered is
    updated, never duplicated.

    This command reads the directory, so it stops working the day the directory
    goes. What replaces it is `splent db:seed`, whose SplRegistrySeeder carries
    the same three lines as data. Use this one while splent_catalog is still
    there and the seeder afterwards.
    """
    catalog = _catalog_path(path)
    if not catalog.is_dir():
        click.secho(f"  No catalog directory at {catalog}.", fg="red")
        raise SystemExit(1)

    owner_id = _resolve_owner(owner) if owner else None

    metadata_files = sorted(catalog.glob("*/metadata.toml"))
    if not metadata_files:
        click.secho(f"  No metadata.toml files under {catalog}.", fg="yellow")
        return

    service = SplRegistryService()
    created = updated = 0

    for metadata_path in metadata_files:
        name = metadata_path.parent.name
        try:
            meta = _read_metadata(metadata_path)
        except (OSError, tomllib.TOMLDecodeError) as exc:
            click.secho(f"  {name}: could not read metadata.toml ({exc})", fg="red")
            continue

        uvl = meta.get("uvl", {}) or {}
        # The name inside the file wins over the directory name, because that
        # is the one the CLI has been resolving all along.
        name = (meta.get("name") or name).strip()
        pointer = {
            "mirror": (uvl.get("mirror") or DEFAULT_MIRROR).strip(),
            "doi": (uvl.get("doi") or "").strip(),
            "file": (uvl.get("file") or "").strip(),
        }
        description = (meta.get("description") or "").strip()

        existing = service.get_by_name(name)
        click.echo(
            f"  {'update' if existing else 'create':<6} {name:<20} "
            f"doi={pointer['doi'] or '(none)':<26} file={pointer['file'] or '(none)'}"
        )

        local_uvl = metadata_path.parent / pointer["file"]
        if not local_uvl.is_file():
            local_uvl = metadata_path.parent / f"{name}.uvl"
        _warn_about_root(name, local_uvl)

        if dry_run:
            continue

        if existing is None:
            spl = Spl(name=name, owner_id=owner_id)
            db.session.add(spl)
            created += 1
        else:
            spl = existing
            updated += 1
            if owner_id is not None:
                spl.owner_id = owner_id

        spl.description = description or spl.description or ""
        spl.uvl_mirror = pointer["mirror"]
        spl.latest_doi = pointer["doi"]
        spl.latest_file = pointer["file"]
        spl.state = SPL_PUBLISHED if pointer["doi"] else SPL_DRAFT
        spl.listed = True
        if pointer["doi"] and not spl.latest_version:
            spl.latest_version = 1
        db.session.flush()

        if pointer["doi"]:
            _import_release(spl, local_uvl, pointer)

    if dry_run:
        click.secho("  Dry run: nothing was written.", fg="yellow")
        return

    db.session.commit()
    click.secho(f"  Imported {created} product line(s), updated {updated}.", fg="green")
    click.echo(
        "  The registry now holds what splent_catalog held. Local UVL working "
        "copies belong in .splent_cache/spls/<name>/ from here on."
    )


def _warn_about_root(name: str, local_uvl: Path) -> None:
    """Say so when the local model's root feature is not the line's name.

    The registry requires the two to match on every publication, so a line
    that already disagrees will be refused the next time it is published. That
    is worth knowing now rather than then.
    """
    if not local_uvl.is_file():
        return
    try:
        root = parse_uvl_structure(local_uvl.read_text(encoding="utf-8"))["root"]
    except (OSError, UnicodeDecodeError, UvlSyntaxError) as exc:
        click.secho(f"         local model unreadable: {exc}", fg="yellow")
        return
    if root != name:
        click.secho(
            f"         the local model's root feature is '{root}', not '{name}'. "
            "Publishing will be refused until they match.",
            fg="yellow",
        )


def _import_release(spl: Spl, local_uvl: Path, pointer: dict) -> None:
    """Record the already published model as release 1, once.

    Marked as imported rather than verified: this content was published before
    the registry existed and nothing here checked it against the DOI. Calling
    it verified would be a claim nobody made.

    The digest is left EMPTY, and that is the part worth being careful about.
    ``content_sha256`` is the idempotency key: a release carrying one is the
    registry promising that these exact bytes are what that DOI serves, and
    answering a later publication of them with this DOI instead of minting a
    new one. Nothing here has downloaded the DOI to check. Worse, the local
    working copy need not even be the published artifact: sample_splent_spl
    points at ``sample_splent_app.uvl`` while the file on disk beside it is
    ``sample_splent_spl.uvl``. Recording that file's digest would let a
    developer publish genuinely different content and be handed this DOI for
    it. The local digest is written into ``detail`` instead, where it informs
    without deciding anything, and an empty digest is 0 characters where a real
    one is 64, so it can never collide with a real payload.
    """
    if SplRelease.query.filter_by(spl_id=spl.id, version=1).first():
        return

    note = "Imported from splent_catalog/metadata.toml."
    size = 0
    if local_uvl.is_file():
        content = local_uvl.read_bytes()
        size = len(content)
        note += (
            f" The local working copy {local_uvl.name} was "
            f"sha256 {hashlib.sha256(content).hexdigest()}, unverified against "
            "the DOI."
        )

    db.session.add(
        SplRelease(
            spl_id=spl.id,
            version=1,
            doi=pointer["doi"],
            content_sha256="",
            size_bytes=size,
            filename=pointer["file"],
            state=RELEASE_PUBLISHED,
            verification=VERIFICATION_IMPORTED,
            detail=note,
            attempts=1,
            completed_at=utcnow(),
        )
    )


def _resolve_owner(email: str) -> int:
    from splent_io.splent_feature_auth.models import User

    user = User.query.filter_by(email=email).first()
    if user is None:
        click.secho(f"  No account with the address {email}.", fg="red")
        raise SystemExit(1)
    return user.id


@click.command("list")
def list_spls():
    """Every product line in the registry, with its pointer.

    Shows the withdrawn ones too, which is why it is a command and not the API.
    """
    service = SplRegistryService()
    spls = service.list_spls()
    if not spls:
        click.secho("  The registry is empty.", fg="yellow")
        return
    for spl in spls:
        owner = service.publisher_label(spl.owner) or "the marketplace"
        visibility = "listed" if spl.is_listed else "withdrawn"
        click.echo(
            f"  {spl.name:<20} v{spl.latest_version:<4} {spl.state:<10} "
            f"{visibility:<10} {spl.latest_doi or '(no doi)':<26} owner={owner}"
        )


@click.command("visibility")
@click.argument("spl_name")
@click.argument("value", type=click.Choice(["public", "withdrawn"]))
def visibility(spl_name, value):
    """Show a product line in the public index, or withdraw it from it.

    A withdrawn line disappears from GET /api/v1/spls, from its own public page
    and from GET /api/v1/spls/<name>, and the publishing endpoint stops
    admitting that the name is taken: it answers a stranger the same 404 as a
    name nobody ever registered, so the write path cannot be walked to find the
    names the read path is hiding.

    Nothing is deleted. Every release and every DOI stays where it is, because
    a DOI is permanent whatever this marketplace advertises.
    """
    service = SplRegistryService()
    spl = service.get_by_name(spl_name)
    if spl is None:
        click.secho(f"  No product line called {spl_name}.", fg="red")
        raise SystemExit(1)
    service.set_listed(spl, value == "public")
    click.secho(
        f"  {spl_name} is now {'in' if value == 'public' else 'out of'} the "
        "public index.",
        fg="green",
    )


@click.command("stuck")
@click.option(
    "--hours", default=1, show_default=True, help="How old a reserved row has to be."
)
def stuck(hours):
    """Releases whose outcome nobody knows.

    A row reserved long ago is a publication that was sent to UVLHub and never
    reported back. A DOI may exist for it. Nothing here guesses: check the
    dataset on UVLHub, then record the answer with `settle`.
    """
    service = SplRegistryService()
    rows = list(service.stuck_releases(hours))
    known_ids = {row.id for row in rows}
    rows += [
        row
        for row in SplRelease.query.filter_by(state=RELEASE_UNKNOWN).all()
        if row.id not in known_ids
    ]

    if not rows:
        click.secho("  Nothing is undetermined.", fg="green")
        return
    click.secho(f"  {len(rows)} release(s) need a human answer.", fg="yellow")
    for release in rows:
        spl = db.session.get(Spl, release.spl_id)
        click.echo(
            f"  {(spl.name if spl else release.spl_id):<20} v{release.version:<4} "
            f"{release.state:<10} dataset={release.uvlhub_dataset_id or '(none)'} "
            f"{release.created_at}"
        )
        if release.detail:
            click.echo(f"       {release.detail}")


@click.command("settle")
@click.argument("spl_name")
@click.argument("version", type=int)
@click.option(
    "--doi",
    default="",
    help="The DOI UVLHub actually minted. Leave it out when nothing was minted, "
    "which frees the same model to be published again.",
)
@click.option("--note", default="", help="What was found, for the record.")
def settle(spl_name, version, doi, note):
    """Record what an administrator found out about an undetermined release."""
    service = SplRegistryService()
    spl = service.get_by_name(spl_name)
    if spl is None:
        click.secho(f"  No product line called {spl_name}.", fg="red")
        raise SystemExit(1)
    release = service.releases.get_by_version(spl.id, version)
    if release is None:
        click.secho(f"  {spl_name} has no release {version}.", fg="red")
        raise SystemExit(1)

    try:
        service.settle_manually(release, doi=doi, note=note)
    except RegistryError as exc:
        click.secho(f"  {exc.message}", fg="red")
        raise SystemExit(1) from exc
    if doi:
        click.secho(
            f"  {spl_name} v{version} recorded as published ({doi}).", fg="green"
        )
    else:
        click.secho(
            f"  {spl_name} v{version} recorded as minting nothing. The same "
            "model can be published again.",
            fg="green",
        )


@click.command("set-owner")
@click.argument("spl_name")
@click.argument("email")
def set_owner(spl_name, email):
    """Hand a product line to a developer, so they can publish releases of it.

    The lines imported from splent_catalog arrive without an owner, which is
    what keeps any authenticated developer from publishing to them.
    """
    service = SplRegistryService()
    spl = service.get_by_name(spl_name)
    if spl is None:
        click.secho(f"  No product line called {spl_name}.", fg="red")
        raise SystemExit(1)
    service.repository.update(spl.id, owner_id=_resolve_owner(email))
    click.secho(f"  {spl_name} now belongs to {email}.", fg="green")


cli_commands = [import_catalog, list_spls, stuck, settle, set_owner, visibility]
