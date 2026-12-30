"""Structural validation of a UVL model, before anything permanent happens.

UVLHub parses a model with flamapy and refuses to mint a DOI for one that does
not parse. Running flamapy here would mean pulling the whole parser stack into
the marketplace, so this does the cheap half: it rejects everything that is
provably not a UVL model, so a developer learns about a broken file in
milliseconds instead of after a round trip, and the single marketplace key is
never spent on garbage.

It is deliberately NOT a reimplementation of flamapy. Anything that gets past
here is still parsed on the other side. The rule is one directional, and every
check below is written to respect it: never reject a model flamapy would
accept. When a construct is too rich to judge cheaply (attribute constraints,
arithmetic) the checker steps back and lets UVLHub decide.

The returned shape is taken from ``parse_uvl_structure`` in splent_cli's
``services/marketplace.py``, so the marketplace index keeps reading the same
dictionary, with one difference that matters. That function only records a
feature when it declares a ``package`` attribute::

    if pkg_m:
        features[name] = {...}

so a model with no package attributes anywhere parses to zero features and no
error, and a file of prose parses to zero features and no error too. As a
validator it accepts everything. Here every feature is recorded, whether or not
it names a package, and anything structurally broken raises UvlSyntaxError.
"""

from __future__ import annotations

import re

# Group keywords that introduce children rather than naming a feature.
GROUP_KEYWORDS = ("mandatory", "optional", "alternative", "or")
# Sections and headers allowed at the outermost indentation level.
TOP_LEVEL_KEYWORDS = ("namespace", "imports", "include", "features", "constraints")

# A feature line: an optional type, a name (bare or quoted), an optional
# attribute block and an optional group cardinality.
FEATURE_LINE = re.compile(
    r"""^
    (?:(?:Boolean|String|Integer|Real)\s+)?      # optional feature type
    (?P<name>"[^"]+"|[A-Za-z_][A-Za-z0-9_]*)     # the name
    \s*
    (?P<attrs>\{.*\})?                           # optional attribute block
    \s*
    (?P<card>\[[^\]]*\])?                        # optional group cardinality
    \s*$""",
    re.VERBOSE,
)
# A group given as a cardinality, e.g. [1..*], instead of a keyword.
CARDINALITY_LINE = re.compile(r"^\[\s*\d+\s*\.\.\s*(\d+|\*)\s*\]$")
IDENTIFIER = re.compile(r'"[^"]+"|[A-Za-z_][A-Za-z0-9_]*')

# A constraint this checker is willing to judge: identifiers joined by boolean
# operators, nothing else. Attribute and arithmetic constraints fall outside
# and are left to flamapy rather than risking a false refusal.
SIMPLE_CONSTRAINT = re.compile(r'^[\sA-Za-z0-9_"()&|!<=>]+$')
CONSTRAINT_OPERATORS = re.compile(r"<=>|=>|[&|!()]")
# What is left of <, >, <=, >= and == once the implications are out.
COMPARISON = re.compile(r"[<>=]")
CONSTRAINT_LITERALS = ("true", "false")

PACKAGE_ATTR = re.compile(r"package\s+'([^']+)'")
ORG_ATTR = re.compile(r"org\s+'([^']+)'")

# A model with more features than this is not a product line, it is a payload.
# UVLHub's own guard is the 1 MB cap; this keeps the parse bounded as well.
MAX_FEATURES = 5000
# Guards the brace joining below against a single unterminated "{" swallowing
# the whole file into one logical line.
MAX_JOINED_LINES = 50


class UvlSyntaxError(ValueError):
    """The content is not a UVL model UVLHub would accept."""

    def __init__(self, message: str, line: int | None = None):
        self.line = line
        super().__init__(f"Line {line}: {message}" if line else message)


class _Frame:
    """One level of the feature tree while it is being read."""

    __slots__ = ("indent", "kind", "name", "line", "has_child")

    def __init__(self, indent: int, kind: str, name: str | None, line: int):
        self.indent = indent
        self.kind = kind  # "feature", or the group keyword / cardinality
        self.name = name
        self.line = line
        self.has_child = False

    @property
    def is_feature(self) -> bool:
        return self.kind == "feature"


# ── Lexing ────────────────────────────────────────────────────────────


def _strip_comment(line: str) -> str:
    """Drop a trailing // comment, ignoring the ones inside quotes."""
    in_single = in_double = False
    for index, char in enumerate(line):
        if char == "'" and not in_double:
            in_single = not in_single
        elif char == '"' and not in_single:
            in_double = not in_double
        elif (
            char == "/"
            and not in_single
            and not in_double
            and line[index + 1 : index + 2] == "/"
        ):
            return line[:index]
    return line


def _unquote(name: str) -> str:
    return name[1:-1] if name.startswith('"') and name.endswith('"') else name


def _brace_delta(text: str) -> int:
    """Net brace depth of a fragment, ignoring braces inside quotes."""
    depth = 0
    in_single = in_double = False
    for char in text:
        if char == "'" and not in_double:
            in_single = not in_single
        elif char == '"' and not in_single:
            in_double = not in_double
        elif not in_single and not in_double:
            if char == "{":
                depth += 1
            elif char == "}":
                depth -= 1
    return depth


def logical_lines(text: str) -> list[tuple[int, int, str]]:
    """(line number, indent, content) for every line that carries meaning.

    An attribute block written across several physical lines is joined back
    into one logical line, because UVL allows it and refusing it would be a
    false rejection.
    """
    result: list[tuple[int, int, str]] = []
    prefixes: list[tuple[int, str]] = []
    pending: str | None = None
    pending_number = 0
    pending_indent = 0
    depth = 0
    joined = 0

    for number, raw in enumerate(text.splitlines(), start=1):
        content = _strip_comment(raw).rstrip()
        if not content.strip():
            continue

        if pending is None:
            prefix = content[: len(content) - len(content.lstrip("\t "))]
            pending = content.strip()
            pending_number = number
            pending_indent = len(prefix)
            prefixes.append((number, prefix))
            depth = _brace_delta(content)
            joined = 0
        else:
            # A continuation line inside an attribute block. Its own leading
            # whitespace is alignment, not nesting, so it is not measured and
            # not held to the indentation style of the model.
            pending = f"{pending} {content.strip()}"
            depth += _brace_delta(content)
            joined += 1
            if joined > MAX_JOINED_LINES:
                raise UvlSyntaxError(
                    "An attribute block is never closed.", pending_number
                )

        if depth <= 0:
            result.append((pending_number, pending_indent, pending))
            pending = None

    if pending is not None:
        raise UvlSyntaxError("An attribute block is never closed.", pending_number)

    _check_indentation_style(prefixes)
    return result


def _check_indentation_style(prefixes: list[tuple[int, str]]) -> None:
    """Refuse a model that indents with tabs somewhere and spaces elsewhere.

    Nesting is the entire structure of a UVL model, so an ambiguous indent is
    an ambiguous model. Guessing which the author meant could silently change
    which feature is a child of which, so it is refused instead.

    Only the lines that OPEN a logical line are measured: the continuation
    lines of a multi line attribute block are aligned by eye and carry no
    nesting, so holding them to this rule would reject valid models.
    """
    styles = set()
    for number, prefix in prefixes:
        if not prefix:
            continue
        if "\t" in prefix and " " in prefix:
            raise UvlSyntaxError("This line indents with both tabs and spaces.", number)
        styles.add("\t" if "\t" in prefix else " ")
    if len(styles) > 1:
        raise UvlSyntaxError(
            "The model indents with tabs on some lines and spaces on others."
        )


# ── Parsing ───────────────────────────────────────────────────────────


def parse_uvl_structure(text: str) -> dict:
    """Parse a UVL model, raising UvlSyntaxError on anything malformed.

    Returns ``{"root": str, "features": {name: {...}},
    "alternative_groups": [...], "constraints": [[a, b], ...]}`` — the shape the
    marketplace index already consumes, with ``root`` added because the registry
    has to check the root feature name against the SPL name.
    """
    if "\x00" in text:
        raise UvlSyntaxError("The model contains a null byte.")
    if text.startswith("﻿"):
        raise UvlSyntaxError(
            "The model starts with a byte order mark. Save it as plain UTF-8."
        )

    lines = logical_lines(text)
    if not lines:
        raise UvlSyntaxError("The model is empty.")

    features: dict[str, dict] = {}
    alt_groups: list[dict] = []
    constraints: list[list[str]] = []
    constraint_names: set[str] = set()
    root: str | None = None

    section: str | None = None
    seen_features_section = False
    stack: list[_Frame] = []

    for number, indent, content in lines:
        keyword = content.split(" ", 1)[0].split("{", 1)[0].strip()

        if indent == 0 and keyword in TOP_LEVEL_KEYWORDS:
            _unwind(stack, 0)
            if keyword == "features":
                if seen_features_section:
                    raise UvlSyntaxError("Duplicate features section.", number)
                seen_features_section = True
            section = keyword
            continue

        if section is None:
            raise UvlSyntaxError(
                f"'{content}' is outside any section. A UVL model starts with "
                "'features' or 'namespace'.",
                number,
            )

        if section in ("namespace", "imports", "include"):
            # Header sections carry names, not structure. Nothing to check here
            # that flamapy would not check better.
            continue

        if section == "constraints":
            pair, names = parse_constraint(content, number)
            constraints.extend(pair)
            constraint_names |= names
            continue

        # ── features section ──────────────────────────────────────────
        _unwind(stack, indent)

        if content in GROUP_KEYWORDS or CARDINALITY_LINE.match(content):
            if not stack:
                raise UvlSyntaxError(
                    f"'{content}' has no parent feature to group.", number
                )
            if not stack[-1].is_feature:
                raise UvlSyntaxError(
                    f"'{content}' sits inside '{stack[-1].kind}'. A group holds "
                    "features, not another group.",
                    number,
                )
            stack[-1].has_child = True
            stack.append(_Frame(indent, content, None, number))
            continue

        match = FEATURE_LINE.match(content)
        if not match:
            raise UvlSyntaxError(f"'{content}' is not a feature declaration.", number)

        name = _unquote(match.group("name"))
        if name in features:
            raise UvlSyntaxError(f"Feature '{name}' is declared twice.", number)
        if len(features) >= MAX_FEATURES:
            raise UvlSyntaxError(
                f"The model declares more than {MAX_FEATURES} features."
            )

        if not stack:
            if root is not None:
                raise UvlSyntaxError(
                    f"'{name}' is a second root feature. A UVL model has exactly one.",
                    number,
                )
            root = name
        elif stack[-1].is_feature:
            raise UvlSyntaxError(
                f"'{name}' hangs directly off '{stack[-1].name}'. Children need "
                "a group such as mandatory or optional.",
                number,
            )
        else:
            stack[-1].has_child = True

        attrs = match.group("attrs") or ""
        group_kinds = [frame.kind for frame in stack if not frame.is_feature]
        parent_features = [frame.name for frame in stack if frame.is_feature]
        nearest_group = group_kinds[-1] if group_kinds else None
        in_choice = nearest_group in ("alternative", "or")

        package = PACKAGE_ATTR.search(attrs)
        org = ORG_ATTR.search(attrs)
        # Recorded whether or not it names a package: an abstract grouping node
        # and a feature that forgot its attributes are both parts of the model.
        features[name] = {
            "org": org.group(1) if org else None,
            "package": package.group(1) if package else None,
            "presence": "mandatory" if "mandatory" in group_kinds else "optional",
            "group": parent_features[-1] if in_choice and parent_features else None,
            "group_kind": nearest_group if in_choice else None,
        }

        if in_choice and parent_features:
            owner = parent_features[-1]
            group = next((g for g in alt_groups if g["owner"] == owner), None)
            if group is None:
                group = {"owner": owner, "kind": nearest_group, "members": []}
                alt_groups.append(group)
            group["members"].append(name)

        stack.append(_Frame(indent, "feature", name, number))

    _unwind(stack, 0)

    if not seen_features_section:
        raise UvlSyntaxError("The model has no features section.")
    if root is None:
        raise UvlSyntaxError("The features section declares no root feature.")

    unknown = sorted(constraint_names - set(features) - set(CONSTRAINT_LITERALS))
    if unknown:
        raise UvlSyntaxError(
            f"The constraints mention '{unknown[0]}', which is not a feature of "
            "this model."
        )

    return {
        "root": root,
        "features": features,
        "alternative_groups": alt_groups,
        "constraints": constraints,
    }


def _unwind(stack: list[_Frame], indent: int) -> None:
    """Close every frame this indentation level has left behind.

    A group frame that never received a feature is an error: flamapy rejects an
    empty group, and so does this.
    """
    while stack and stack[-1].indent >= indent:
        frame = stack.pop()
        if not frame.is_feature and not frame.has_child:
            raise UvlSyntaxError(
                f"The '{frame.kind}' group has no features in it.", frame.line
            )


def parse_constraint(content: str, number: int) -> tuple[list[list[str]], set[str]]:
    """Validate one constraint line.

    Returns ``(implication pairs, referenced feature names)``. Only a plain
    ``a => b`` becomes a pair, matching what the marketplace index consumes.
    A constraint richer than plain booleans (an attribute comparison, an
    arithmetic expression) is accepted without inspection rather than risking
    a refusal of something flamapy would take.
    """
    if not content:
        return [], set()
    if content.count("(") != content.count(")"):
        raise UvlSyntaxError("Unbalanced parentheses in the constraint.", number)
    if not SIMPLE_CONSTRAINT.match(content):
        return [], set()

    bare = CONSTRAINT_OPERATORS.sub(" ", content)
    if COMPARISON.search(bare):
        return [], set()  # It compares numbers: UVLHub judges it.
    tokens = bare.split()
    for token in tokens:
        if not IDENTIFIER.fullmatch(token):
            raise UvlSyntaxError(f"'{token}' is not valid in a constraint.", number)
    names = {_unquote(t) for t in tokens} - set(CONSTRAINT_LITERALS)

    if "=>" in content and "<=>" not in content:
        left, _sep, right = content.partition("=>")
        left, right = left.strip(), right.strip()
        if not left or not right:
            raise UvlSyntaxError("The implication has an empty side.", number)
        if IDENTIFIER.fullmatch(left) and IDENTIFIER.fullmatch(right):
            return [[_unquote(left), _unquote(right)]], names
    return [], names
