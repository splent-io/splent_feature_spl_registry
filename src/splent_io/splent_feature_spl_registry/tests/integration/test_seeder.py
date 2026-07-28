"""The catalogue survives splent_catalog being deleted.

splent_catalog is three directories, each holding a metadata.toml with a name,
a description and a `{mirror, doi, file}` pointer, and it is going away. The DOI
in each of those files points at a model that is already published on UVLHub
and can never be minted again, so losing them loses something irreplaceable.

Two things carry that data forward, and this file tests both:

``import-catalog``
    Reads the directory. Works only while the directory is there.

``SplRegistrySeeder``
    Holds the same three lines as data. Works afterwards, which is the point.

The test that matters most is the one comparing the two against each other
while both still exist. Once splent_catalog is gone it skips, and the seeder
becomes the record.
"""

import tomllib
from pathlib import Path

import pytest

from splent_io.splent_feature_spl_registry.commands import _catalog_path
from splent_io.splent_feature_spl_registry.models import (
    RELEASE_PUBLISHED,
    SPL_PUBLISHED,
    VERIFICATION_IMPORTED,
    Spl,
    SplRelease,
)
from splent_io.splent_feature_spl_registry.seeders import CATALOG, SplRegistrySeeder
from splent_io.splent_feature_spl_registry.services import SplRegistryService
from splent_framework.db import db

# Every key a metadata.toml carried. Nothing in those files is outside this set,
# so a seeder entry holding all five holds the whole file.
METADATA_KEYS = ("name", "description", "mirror", "doi", "file")


def _catalog_on_disk() -> dict:
    """The three metadata.toml files, flattened, or an empty mapping if gone."""
    catalog = _catalog_path(None)
    if not catalog.is_dir():
        return {}
    found = {}
    for metadata_path in sorted(catalog.glob("*/metadata.toml")):
        with metadata_path.open("rb") as handle:
            spl = tomllib.load(handle).get("spl", {})
        uvl = spl.get("uvl", {}) or {}
        name = (spl.get("name") or metadata_path.parent.name).strip()
        found[name] = {
            "name": name,
            "description": (spl.get("description") or "").strip(),
            "mirror": (uvl.get("mirror") or "").strip(),
            "doi": (uvl.get("doi") or "").strip(),
            "file": (uvl.get("file") or "").strip(),
        }
    return found


# ── The seeder against the files it replaces ─────────────────────────


def test_the_seeder_holds_every_line_the_catalog_holds():
    on_disk = _catalog_on_disk()
    if not on_disk:
        pytest.skip("splent_catalog is gone; the seeder is now the record.")

    assert {entry["name"] for entry in CATALOG} == set(on_disk)


def test_the_seeder_holds_every_value_those_files_hold():
    """Name, description, mirror, DOI and file name, for all three lines.

    A metadata.toml carried exactly these five. If they all survive, deleting
    the directory loses nothing.
    """
    on_disk = _catalog_on_disk()
    if not on_disk:
        pytest.skip("splent_catalog is gone; the seeder is now the record.")

    for entry in CATALOG:
        expected = on_disk[entry["name"]]
        assert {key: entry[key] for key in METADATA_KEYS} == expected


def test_every_seeded_line_carries_a_doi():
    """These lines exist because they are published. A blank DOI loses one."""
    for entry in CATALOG:
        assert entry["doi"].startswith("10.")
        assert entry["file"].endswith(".uvl")
        assert entry["mirror"]


def test_the_published_file_name_is_kept_even_when_it_differs_from_the_line():
    """sample_splent_spl's DOI serves sample_splent_app.uvl, and that is what
    the pointer has to say. Tidying it into sample_splent_spl.uvl would point at
    a file that is not there."""
    sample = next(e for e in CATALOG if e["name"] == "sample_splent_spl")

    assert sample["file"] == "sample_splent_app.uvl"


# ── Running the seeder ───────────────────────────────────────────────


@pytest.fixture
def seeded(test_client):
    with test_client.application.app_context():
        SplRegistrySeeder().run()
        yield SplRegistryService()


def test_seeding_writes_every_line_into_the_registry(seeded):
    names = {spl.name for spl in seeded.list_spls()}

    assert names == {entry["name"] for entry in CATALOG}


def test_a_seeded_line_carries_the_pointer_verbatim(seeded):
    for entry in CATALOG:
        spl = seeded.get_by_name(entry["name"])
        assert spl.description == entry["description"]
        assert spl.uvl_pointer() == {
            "mirror": entry["mirror"],
            "doi": entry["doi"],
            "file": entry["file"],
        }
        assert spl.state == SPL_PUBLISHED
        assert spl.is_listed is True


def test_a_seeded_line_has_no_owner(seeded):
    """Published before anyone held a token, so there is nobody to credit.

    No owner is also what stops the first developer to guess the name from
    publishing a new version of a line they had nothing to do with.
    """
    for entry in CATALOG:
        assert seeded.get_by_name(entry["name"]).owner_id is None


def test_a_seeded_release_never_claims_its_content_was_checked(seeded):
    for entry in CATALOG:
        spl = seeded.get_by_name(entry["name"])
        release = seeded.releases.get_by_version(spl.id, 1)
        assert release.state == RELEASE_PUBLISHED
        assert release.verification == VERIFICATION_IMPORTED
        assert release.doi == entry["doi"]


def test_a_seeded_release_carries_no_digest(seeded):
    """The digest is the idempotency key, and this content was never compared.

    Recording one would be the registry promising that these exact bytes are
    what the DOI serves, and answering a later publication of them with this
    DOI instead of minting a new one. Nothing has verified that.
    """
    for entry in CATALOG:
        spl = seeded.get_by_name(entry["name"])
        assert seeded.releases.get_by_version(spl.id, 1).content_sha256 == ""


def test_seeding_twice_changes_nothing(test_client, seeded):
    """Seeding is run on every fresh database, so it has to be repeatable."""
    with test_client.application.app_context():
        SplRegistrySeeder().run()

        assert db.session.query(Spl).count() == len(CATALOG)
        assert db.session.query(SplRelease).count() == len(CATALOG)


def test_seeding_never_puts_a_withdrawn_line_back_in_the_public_index(
    test_client, seeded
):
    """The one moderation control in the feature, against a routine command.

    ``splent db:seed`` is the documented successor to import-catalog, so it
    runs on a fresh environment, on a redeploy, in CI. It used to write
    ``listed = True`` unconditionally, which meant an administrator who took a
    model down with `visibility <spl> withdrawn` got it back in the public
    index at the next seed, silently, and the publishing endpoint went back to
    admitting the name is taken.
    """
    entry = CATALOG[0]
    with test_client.application.app_context():
        spl = db.session.query(Spl).filter_by(name=entry["name"]).one()
        spl.listed = False
        db.session.commit()

        SplRegistrySeeder().run()

        refreshed = db.session.query(Spl).filter_by(name=entry["name"]).one()
        assert refreshed.listed is False
        assert refreshed.is_listed is False

    body = test_client.get("/api/v1/spls").get_json()
    assert entry["name"] not in {row["name"] for row in body["spls"]}


def test_seeding_never_rolls_a_published_line_back_to_the_seed_pointer(
    test_client, seeded
):
    """A line that has moved on since the import owns its own pointer now.

    Rewriting latest_doi and latest_file while leaving latest_version alone
    made the registry advertise version 3 pointing at version 1's DOI, which is
    a lie about a permanent record.
    """
    entry = CATALOG[0]
    with test_client.application.app_context():
        spl = db.session.query(Spl).filter_by(name=entry["name"]).one()
        spl.latest_doi = "10.5281/zenodo.999"
        spl.latest_file = "later.uvl"
        spl.latest_version = 3
        db.session.commit()

        SplRegistrySeeder().run()

        refreshed = db.session.query(Spl).filter_by(name=entry["name"]).one()
        assert refreshed.latest_doi == "10.5281/zenodo.999"
        assert refreshed.latest_file == "later.uvl"
        assert refreshed.latest_version == 3


def test_seeding_never_rewrites_an_existing_release_row(test_client, seeded):
    """Release 1 is a permanent record, not something a seeder revises."""
    entry = CATALOG[0]
    with test_client.application.app_context():
        spl = db.session.query(Spl).filter_by(name=entry["name"]).one()
        release = (
            db.session.query(SplRelease).filter_by(spl_id=spl.id, version=1).one()
        )
        release.doi = "10.5281/zenodo.999"
        release.detail = "corrected by an administrator"
        db.session.commit()

        SplRegistrySeeder().run()

        refreshed = (
            db.session.query(SplRelease).filter_by(spl_id=spl.id, version=1).one()
        )
        assert refreshed.doi == "10.5281/zenodo.999"
        assert refreshed.detail == "corrected by an administrator"


def test_seeding_still_writes_a_line_that_is_missing(test_client, seeded):
    """Leaving existing rows alone must not stop it rebuilding an empty one."""
    entry = CATALOG[0]
    with test_client.application.app_context():
        spl = db.session.query(Spl).filter_by(name=entry["name"]).one()
        db.session.query(SplRelease).filter_by(spl_id=spl.id).delete()
        db.session.delete(spl)
        db.session.commit()

        SplRegistrySeeder().run()

        restored = db.session.query(Spl).filter_by(name=entry["name"]).one()
        assert restored.latest_doi == entry["doi"]
        assert restored.listed is True


def test_a_seeded_line_is_served_by_the_public_index(test_client, seeded):
    """The end of the chain: what splent_catalog held, over HTTP, to anyone."""
    response = test_client.get("/api/v1/spls")
    body = response.get_json()

    assert response.status_code == 200
    assert body["total"] == len(CATALOG)
    served = {spl["name"]: spl for spl in body["spls"]}
    for entry in CATALOG:
        assert served[entry["name"]]["uvl"] == {
            "mirror": entry["mirror"],
            "doi": entry["doi"],
            "file": entry["file"],
        }
        assert served[entry["name"]]["description"] == entry["description"]


# ── import-catalog, while the directory is still there ───────────────


def _write_catalog(root: Path) -> None:
    (root / "demo_spl").mkdir(parents=True)
    (root / "demo_spl" / "metadata.toml").write_text(
        "[spl]\n"
        'name = "demo_spl"\n'
        'description = "A line with a pointer"\n\n'
        "[spl.uvl]\n"
        'mirror = "uvlhub.io"\n'
        'doi = "10.5281/zenodo.4242"\n'
        'file = "demo_spl.uvl"\n',
        encoding="utf-8",
    )


def test_importing_a_catalog_directory_writes_the_pointer(test_client, tmp_path):
    from click.testing import CliRunner

    from splent_io.splent_feature_spl_registry.commands import import_catalog

    _write_catalog(tmp_path)
    with test_client.application.app_context():
        result = CliRunner().invoke(import_catalog, ["--path", str(tmp_path)])
        assert result.exit_code == 0, result.output

        spl = SplRegistryService().get_by_name("demo_spl")
        assert spl.uvl_pointer() == {
            "mirror": "uvlhub.io",
            "doi": "10.5281/zenodo.4242",
            "file": "demo_spl.uvl",
        }
        assert spl.description == "A line with a pointer"
        assert spl.owner_id is None


def test_importing_twice_does_not_duplicate_a_line(test_client, tmp_path):
    from click.testing import CliRunner

    from splent_io.splent_feature_spl_registry.commands import import_catalog

    _write_catalog(tmp_path)
    with test_client.application.app_context():
        CliRunner().invoke(import_catalog, ["--path", str(tmp_path)])
        CliRunner().invoke(import_catalog, ["--path", str(tmp_path)])

        assert db.session.query(Spl).count() == 1
        assert db.session.query(SplRelease).count() == 1


def test_a_dry_run_writes_nothing(test_client, tmp_path):
    from click.testing import CliRunner

    from splent_io.splent_feature_spl_registry.commands import import_catalog

    _write_catalog(tmp_path)
    with test_client.application.app_context():
        result = CliRunner().invoke(
            import_catalog, ["--path", str(tmp_path), "--dry-run"]
        )

        assert result.exit_code == 0, result.output
        assert db.session.query(Spl).count() == 0


def test_an_imported_release_carries_no_digest_either(test_client, tmp_path):
    """Same reason as the seeder. Nothing here compared anything with a DOI."""
    from click.testing import CliRunner

    from splent_io.splent_feature_spl_registry.commands import import_catalog

    _write_catalog(tmp_path)
    (tmp_path / "demo_spl" / "demo_spl.uvl").write_text(
        "features\n\tdemo_spl\n", encoding="utf-8"
    )
    with test_client.application.app_context():
        CliRunner().invoke(import_catalog, ["--path", str(tmp_path)])

        release = db.session.query(SplRelease).one()
        assert release.content_sha256 == ""
        # The local digest is recorded as a note, where it informs without
        # deciding whether a later publication is a republication.
        assert "unverified" in release.detail
