"""The seeder carries the founding product lines as data.

They were published on UVLHub before the registry existed. Each DOI points at
a model that can never be minted again, so the seeder is the record that
rebuilds them on a fresh database, and it must never overwrite what the
registry has learnt since.
"""

import pytest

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

# ── The seeded lines ─────────────────────────────────────────────────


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

    ``splent db:seed`` is a routine command, so it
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
        release = db.session.query(SplRelease).filter_by(spl_id=spl.id, version=1).one()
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
    """The end of the chain: the seeded lines, over HTTP, to anyone."""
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
