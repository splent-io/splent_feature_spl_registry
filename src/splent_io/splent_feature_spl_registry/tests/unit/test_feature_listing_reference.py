"""Which spellings of a feature repository a listing accepts, and how it keeps them."""

import pytest

from splent_io.splent_feature_spl_registry.listings import normalise_repository


@pytest.mark.parametrize(
    "raw",
    [
        "git.splent.io/acme/splent_feature_notes",
        "Git.Splent.io/Acme/splent_feature_notes",
        "https://git.splent.io/acme/splent_feature_notes",
        "https://git.splent.io/acme/splent_feature_notes.git",
        "  git.splent.io/acme/splent_feature_notes/  ",
    ],
)
def test_every_spelling_of_one_repository_is_kept_as_one(raw):
    assert normalise_repository(raw) == "git.splent.io/acme/splent_feature_notes"


def test_a_host_with_a_port_is_kept():
    assert (
        normalise_repository("forge.example.org:3000/lab/splent_feature_x")
        == "forge.example.org:3000/lab/splent_feature_x"
    )


@pytest.mark.parametrize(
    "raw",
    [
        None,
        42,
        "",
        "acme/splent_feature_notes",
        "git.splent.io/acme/notes",
        "git.splent.io/acme/splent_feature_",
        "git.splent.io/splent_feature_notes",
        "git.splent.io/acme/sub/splent_feature_notes",
        "localhost/acme/splent_feature_notes",
        "git.splent.io/acme/splent_feature_notes?x=1",
        "git.splent.io/../splent_feature_notes",
        "git.splent.io/acme/splent_feature_" + "a" * 300,
    ],
)
def test_anything_else_is_refused(raw):
    assert normalise_repository(raw) is None
