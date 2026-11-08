"""CLI commands contributed by splent_feature_spl_registry.

Exposed under the ``feature:spl_registry`` group and run inside the active
product's Flask app context::

    splent feature:spl_registry list
    splent feature:spl_registry stuck
    splent feature:spl_registry reconcile [<spl>]
    splent feature:spl_registry settle <spl> <version> [--doi ...]
    splent feature:spl_registry set-owner <spl> <email>
    splent feature:spl_registry visibility <spl> public|withdrawn
    splent feature:spl_registry features
    splent feature:spl_registry feature-visibility <repository> public|withdrawn
"""

from __future__ import annotations

import click

from splent_io.splent_feature_spl_registry.listings import FeatureListingService
from splent_io.splent_feature_spl_registry.models import (
    RELEASE_UNKNOWN,
    Spl,
    SplRelease,
)
from splent_io.splent_feature_spl_registry.services import (
    RegistryError,
    SplRegistryService,
)
from splent_framework.db import db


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
    reported back. A DOI may exist for it. Nothing here guesses: `reconcile`
    looks for it on UVLHub, and `settle` records what a person found.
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


@click.command("reconcile")
@click.argument("spl_name", required=False)
def reconcile(spl_name):
    """Look on UVLHub for the DOI of every release whose outcome is unknown.

    A release is settled only when UVLHub serves exactly its bytes under a DOI
    the line does not hold yet. Anything else stays as it is, for `settle`.
    """
    service = SplRegistryService()
    spl = None
    if spl_name:
        spl = service.get_by_name(spl_name)
        if spl is None:
            click.secho(f"  No product line called {spl_name}.", fg="red")
            raise SystemExit(1)

    outcomes = service.reconcile_all(spl)
    if not outcomes:
        click.secho("  Nothing is undetermined.", fg="green")
        return
    for release, settled in outcomes:
        line = db.session.get(Spl, release.spl_id)
        label = f"{(line.name if line else release.spl_id)} v{release.version}"
        if settled:
            release = db.session.get(SplRelease, release.id) or release
            click.secho(f"  {label} found on UVLHub as {release.doi}.", fg="green")
        else:
            click.secho(
                f"  {label} is still unknown. No DOI on UVLHub holds its bytes, or UVLHub could not be asked.",
                fg="yellow",
            )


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

    The seeded founding lines arrive without an owner, which is
    what keeps any authenticated developer from publishing to them.
    """
    service = SplRegistryService()
    spl = service.get_by_name(spl_name)
    if spl is None:
        click.secho(f"  No product line called {spl_name}.", fg="red")
        raise SystemExit(1)
    service.repository.update(spl.id, owner_id=_resolve_owner(email))
    click.secho(f"  {spl_name} now belongs to {email}.", fg="green")


@click.command("features")
def list_features():
    """Every feature repository developers listed, withdrawn ones too."""
    listings = FeatureListingService().list_all()
    if not listings:
        click.secho("  No feature has been listed yet.", fg="yellow")
        return
    for listing in listings:
        state = "listed" if listing.listed else "withdrawn"
        who = getattr(listing.listed_by, "email", None) or "-"
        click.echo(f"  {listing.repository:<60} {state:<10} by={who}")


@click.command("feature-visibility")
@click.argument("repository")
@click.argument("value", type=click.Choice(["public", "withdrawn"]))
def feature_visibility(repository, value):
    """Put a listed feature back in the index, or take it out.

    A withdrawn listing stays in the table, so listing it again is refused
    instead of bringing it back. Features in the curated registry.toml are
    not affected; those are taken out by editing that file.
    """
    service = FeatureListingService()
    listing = service.get(repository)
    if listing is None:
        click.secho(f"  {repository} is not listed.", fg="red")
        raise SystemExit(1)
    service.set_listed(listing, value == "public")
    click.secho(
        f"  {listing.repository} is now {'in' if value == 'public' else 'out of'} "
        "the index.",
        fg="green",
    )


cli_commands = [
    list_spls,
    stuck,
    reconcile,
    settle,
    set_owner,
    visibility,
    list_features,
    feature_visibility,
]
