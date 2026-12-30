"""The UVL validator.

The rule it has to keep is one directional: it may only refuse what flamapy
would also refuse, so the "accepted" half of this file matters more than the
"rejected" half. A false rejection here means a developer cannot publish a
perfectly good model and has no way to argue with it.

No app, no database, no network.
"""

import pytest

from splent_io.splent_feature_spl_registry.uvl import (
    UvlSyntaxError,
    parse_uvl_structure,
)

MINIMAL = "features\n\troot\n\t\tmandatory\n\t\t\ta\n"

REAL_MODEL = (
    "features\n"
    "\tmarketplace_spl\n"
    "\t\tmandatory\n"
    "\t\t\ttheme {org 'splent-io', package 'splent_feature_theme'}\n"
    "\t\t\tsession\n"
    "\t\t\t\talternative\n"
    "\t\t\t\t\tsession_filesystem {org 'splent-io', package 'splent_feature_session_filesystem'}\n"
    "\t\t\t\t\tsession_redis {org 'splent-io', package 'splent_feature_session_redis'}\n"
    "\t\toptional\n"
    "\t\t\tredis {org 'splent-io', package 'splent_feature_redis'}\n"
    "constraints\n"
    "\tsession_redis => redis\n"
)


# ── What it must accept ───────────────────────────────────────────────


def test_a_real_catalog_model_parses():
    model = parse_uvl_structure(REAL_MODEL)

    assert model["root"] == "marketplace_spl"
    assert set(model["features"]) == {
        "marketplace_spl",
        "theme",
        "session",
        "session_filesystem",
        "session_redis",
        "redis",
    }
    assert model["constraints"] == [["session_redis", "redis"]]


def test_every_feature_is_recorded_even_without_a_package_attribute():
    """The bug in the CLI's parser, which this one does not have.

    splent_cli's parse_uvl_structure only records a feature inside
    ``if pkg_m:``, so 'session' below, and every feature of a model that
    declares no packages at all, vanishes without an error being raised. That
    makes it useless as a validator, which is the whole job here.
    """
    model = parse_uvl_structure(REAL_MODEL)

    assert "session" in model["features"]
    assert model["features"]["session"]["package"] is None
    assert model["features"]["theme"]["package"] == "splent_feature_theme"


def test_a_model_with_no_package_attributes_anywhere_still_parses():
    model = parse_uvl_structure(MINIMAL)

    assert model["root"] == "root"
    assert set(model["features"]) == {"root", "a"}


def test_presence_and_alternative_groups_are_read():
    model = parse_uvl_structure(REAL_MODEL)

    assert model["features"]["theme"]["presence"] == "mandatory"
    assert model["features"]["redis"]["presence"] == "optional"
    assert model["alternative_groups"] == [
        {
            "owner": "session",
            "kind": "alternative",
            "members": ["session_filesystem", "session_redis"],
        }
    ]


@pytest.mark.parametrize(
    "label, text",
    [
        ("space indentation", "features\n  root\n    mandatory\n      a\n"),
        (
            "a namespace header",
            "namespace Demo\n\nfeatures\n\troot\n\t\tmandatory\n\t\t\ta\n",
        ),
        ("a comment line", "features\n\t// the root\n\troot\n\t\tmandatory\n\t\t\ta\n"),
        (
            "a trailing comment",
            "features\n\troot // the root\n\t\tmandatory\n\t\t\ta\n",
        ),
        ("blank lines", "features\n\n\troot\n\n\t\tmandatory\n\n\t\t\ta\n"),
        ("a cardinality group", "features\n\troot\n\t\t[1..2]\n\t\t\ta\n\t\t\tb\n"),
        ("an or group", "features\n\troot\n\t\tor\n\t\t\ta\n\t\t\tb\n"),
        ("a typed feature", "features\n\troot\n\t\tmandatory\n\t\t\tBoolean a\n"),
        ("a quoted name", 'features\n\troot\n\t\tmandatory\n\t\t\t"my feature"\n'),
        (
            "attributes across lines",
            "features\n\troot\n\t\tmandatory\n\t\t\ta {org 'o',\n\t\t\tpackage 'p'}\n",
        ),
        (
            "a boolean constraint",
            "features\n\troot\n\t\tmandatory\n\t\t\ta\n\t\t\tb\n\t\t\tc\n"
            "constraints\n\t(a | b) => !c\n",
        ),
        (
            "an attribute constraint",
            "features\n\troot\n\t\tmandatory\n\t\t\ta\nconstraints\n\ta.price > 5\n",
        ),
        ("no trailing newline", "features\n\troot\n\t\tmandatory\n\t\t\ta"),
        ("windows line endings", "features\r\n\troot\r\n\t\tmandatory\r\n\t\t\ta\r\n"),
    ],
)
def test_valid_shapes_are_accepted(label, text):
    """Every one of these is a model flamapy takes, so refusing it is a bug."""
    model = parse_uvl_structure(text)

    assert model["root"] == "root", label


def test_an_attribute_constraint_is_not_judged():
    """Richer constraints are left to flamapy rather than guessed at.

    ``a.price`` is not a feature name and must not be reported as an unknown
    feature: refusing it here would refuse a model UVLHub accepts.
    """
    model = parse_uvl_structure(
        "features\n\troot\n\t\tmandatory\n\t\t\ta\nconstraints\n\ta.price > 5\n"
    )

    assert model["constraints"] == []


@pytest.mark.parametrize(
    "rule", ["a >= b", "a <= b", "a == b", "(c & d) => (a >= b)", "c => a < b"]
)
def test_a_rule_that_compares_numbers_is_not_judged(rule):
    """What spl:release writes between two features of a line."""
    model = parse_uvl_structure(
        "features\n\troot\n\t\tmandatory\n\t\t\tInteger a\n\t\t\tInteger b\n"
        f"\t\t\tc\n\t\t\td\nconstraints\n\t{rule}\n\tc => d\n"
    )

    assert model["constraints"] == [["c", "d"]]


# ── What it must refuse ───────────────────────────────────────────────


@pytest.mark.parametrize(
    "label, text, fragment",
    [
        ("prose", "This is a README about my product line.\n", "outside any section"),
        ("empty", "", "empty"),
        ("whitespace only", "   \n\n\t\n", "empty"),
        ("no features section", "constraints\n\ta => b\n", "no features section"),
        ("an empty group", "features\n\troot\n\t\tmandatory\n", "has no features"),
        ("two roots", "features\n\ta\n\tb\n", "second root feature"),
        (
            "a repeated feature",
            "features\n\troot\n\t\tmandatory\n\t\t\ta\n\t\t\ta\n",
            "declared twice",
        ),
        ("a child with no group", "features\n\troot\n\t\ta\n", "hangs directly off"),
        (
            "a group inside a group",
            "features\n\troot\n\t\tmandatory\n\t\t\toptional\n\t\t\t\ta\n",
            "A group holds features",
        ),
        (
            "a constraint on an unknown feature",
            "features\n\troot\n\t\tmandatory\n\t\t\ta\nconstraints\n\ta => ghost\n",
            "not a feature of this model",
        ),
        (
            "mixed indentation",
            "features\n\troot\n\t\tmandatory\n            a\n",
            "tabs on some lines and spaces on others",
        ),
        ("a null byte", "features\n\troot\x00\n", "null byte"),
        ("a byte order mark", "﻿features\n\troot\n", "byte order mark"),
        (
            "an unclosed attribute block",
            "features\n\troot {org 'x'\n",
            "never closed",
        ),
        (
            "a duplicate features section",
            "features\n\troot\n\t\tmandatory\n\t\t\ta\nfeatures\n\tb\n",
            "Duplicate features",
        ),
        (
            "unbalanced parentheses",
            "features\n\troot\n\t\tmandatory\n\t\t\ta\nconstraints\n\t(a => a\n",
            "Unbalanced parentheses",
        ),
        (
            "a group with no parent",
            "features\n\tmandatory\n\t\ta\n",
            "no parent feature",
        ),
    ],
)
def test_malformed_models_are_refused(label, text, fragment):
    with pytest.raises(UvlSyntaxError) as caught:
        parse_uvl_structure(text)

    assert fragment in str(caught.value), f"{label}: {caught.value}"


def test_the_refusal_names_the_line():
    with pytest.raises(UvlSyntaxError) as caught:
        parse_uvl_structure("features\n\troot\n\t\tmandatory\n\t\t\ta\n\t\t\ta\n")

    assert caught.value.line == 5
    assert "Line 5" in str(caught.value)


def test_a_model_that_is_only_a_root_is_accepted():
    """A single feature is a valid, if pointless, product line."""
    model = parse_uvl_structure("features\n\troot\n")

    assert model["root"] == "root"
    assert list(model["features"]) == ["root"]


def test_an_unterminated_brace_does_not_swallow_the_whole_file():
    """A single stray brace must not turn a large file into one logical line."""
    text = "features\n\troot {\n" + "\ta\n" * 200

    with pytest.raises(UvlSyntaxError) as caught:
        parse_uvl_structure(text)

    assert "never closed" in str(caught.value)
