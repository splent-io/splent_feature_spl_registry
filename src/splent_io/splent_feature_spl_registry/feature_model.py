"""A product line's feature model, in the shape its public page reads.

The registry keeps a pointer to each line's UVL model and nothing of its
content. The marketplace index (built by ``splent marketplace:index`` and served
by the marketplace feature) carries the parsed model of every line, and the
description and released version of every published feature, so the page reads
both from there. This module only reshapes what the index says. It reads no
file, opens no socket and imports nothing from Flask, so it is tested on plain
dictionaries.

The index flattens a model into ``features`` (each with its presence and the
group it belongs to), ``alternative_groups`` and ``constraints`` (``a => b``
pairs). What a developer wants to know is spelled out here:

* the tree, in declaration order, split into what every product has and what a
  product chooses;
* each group's real cardinality, which depends on the group kind AND on where
  the group sits: an ``alternative`` under ``mandatory`` is exactly one, the
  same group under ``optional`` is one at most;
* the rules as "a needs b";
* the optional features every product ends up with anyway, because something
  every product has needs them (theme needs settings, so settings is in every
  product even though the model lists it as optional);
* the features the model names that the index does not publish.
"""

from __future__ import annotations

ALWAYS = "always"
OPTIONAL = "optional"

# A group's cardinality, by its kind and by whether its members sit under
# ``mandatory``. Mirrors how the configurator validates a selection.
EXACTLY_ONE = "exactly_one"
AT_MOST_ONE = "at_most_one"
AT_LEAST_ONE = "at_least_one"
ANY = "any"

GROUP_KINDS = ("alternative", "or")


def group_rule(kind: str, required: bool) -> str:
    """How many members of a group a product may have."""
    if kind == "or":
        return AT_LEAST_ONE if required else ANY
    return EXACTLY_ONE if required else AT_MOST_ONE


def find_line(index, name: str) -> dict | None:
    """The index entry of one line, or None."""
    if not isinstance(index, dict):
        return None
    for spl in index.get("spls") or []:
        if isinstance(spl, dict) and spl.get("name") == name:
            return spl
    return None


def _catalogue(index: dict):
    """The published features, by short name and by package."""
    by_short, by_package = {}, {}
    for feature in index.get("features") or []:
        if not isinstance(feature, dict):
            continue
        if feature.get("short"):
            by_short.setdefault(str(feature["short"]), feature)
        if feature.get("repo"):
            by_package.setdefault(str(feature["repo"]), feature)
    return by_short, by_package


def _version(feature: dict) -> str | None:
    version = feature.get("project_version") or feature.get("version") or ""
    version = str(version).strip().lstrip("vV")
    return version or None


def _groups(model: dict, features: dict) -> dict:
    """Every group of the model, by owner, members in declaration order.

    ``alternative_groups`` is what the configurator reads, so it wins. A member
    that only says which group it is in (an index written before that list
    existed) still lands in its group. A group is required when the index
    says so; an index without that word makes it required when a member is
    mandatory.
    """
    groups: dict[str, dict] = {}
    for group in model.get("alternative_groups") or []:
        if not isinstance(group, dict) or not group.get("owner"):
            continue
        owner = str(group["owner"])
        kind = group.get("kind") if group.get("kind") in GROUP_KINDS else "alternative"
        entry = groups.setdefault(owner, {"kind": kind, "members": []})
        if isinstance(group.get("required"), bool):
            entry["declared"] = group["required"]
        for member in group.get("members") or []:
            if member in features and member not in entry["members"]:
                entry["members"].append(member)
    for short, info in features.items():
        owner = info.get("group")
        if not owner or any(short in g["members"] for g in groups.values()):
            continue
        kind = (
            info.get("group_kind")
            if info.get("group_kind") in GROUP_KINDS
            else "alternative"
        )
        groups.setdefault(str(owner), {"kind": kind, "members": []})["members"].append(
            short
        )
    order = list(features)
    for entry in groups.values():
        entry["members"].sort(key=order.index)
        declared = entry.pop("declared", None)
        entry["required"] = (
            declared
            if declared is not None
            else any(
                features[m].get("presence") == "mandatory" for m in entry["members"]
            )
        )
        entry["rule"] = group_rule(entry["kind"], entry["required"])
    return {owner: g for owner, g in groups.items() if g["members"]}


def _constraints(model: dict) -> list[tuple[str, str]]:
    pairs = []
    for pair in model.get("constraints") or []:
        if (
            isinstance(pair, (list, tuple))
            and len(pair) == 2
            and all(isinstance(side, str) and side for side in pair)
        ):
            pairs.append((pair[0], pair[1]))
    return pairs


def _closure(start: set[str], needs: dict) -> dict[str, str]:
    """Every feature reachable from ``start`` through ``needs``.

    Answers ``{feature: the feature that needs it}``, found breadth first so
    the reason given is the shortest one.
    """
    found: dict[str, str] = {}
    seen = set(start)
    queue = list(start)
    while queue:
        current = queue.pop(0)
        for target in needs.get(current, ()):
            if target not in seen:
                seen.add(target)
                found[target] = current
                queue.append(target)
    return found


def _forced(features: dict, groups: dict, needs: dict, always: list[str]) -> dict:
    """The features every product has without the model saying so.

    Starts from what every product has, follows the rules, and then asks each
    group a product must choose from whether every one of its choices needs
    the same thing, which then every product has as well. Repeats until
    nothing changes, since one group's answer can settle another's.
    Answers ``{feature: {"by": feature} or {"group": owner}}``.
    """
    included = set(always)
    reasons: dict[str, dict] = {}

    def follow():
        for target, source in _closure(included, needs).items():
            if target not in included:
                included.add(target)
                reasons[target] = {"by": source}

    follow()
    changed = True
    while changed:
        changed = False
        for owner, group in groups.items():
            members = group["members"]
            if not group["required"] or any(m in included for m in members):
                continue
            common = None
            for member in members:
                reach = set(_closure({member}, needs))
                common = reach if common is None else common & reach
            for target in sorted(common or (), key=list(features).index):
                if target not in included:
                    included.add(target)
                    reasons[target] = {"group": owner}
                    changed = True
        if changed:
            follow()
    return reasons


def describe(spl: dict, index: dict, link=None) -> dict | None:
    """The readable feature model of one line, or None when it has none.

    ``spl`` is the line's index entry and ``index`` the whole index, which
    carries the published features. ``link`` turns a short name into the URL of
    its marketplace page, or is None when the product has no such page.
    """
    model = spl.get("model") if isinstance(spl, dict) else None
    features = model.get("features") if isinstance(model, dict) else None
    if not isinstance(features, dict) or not features:
        return None
    features = {
        str(short): info if isinstance(info, dict) else {}
        for short, info in features.items()
    }
    order = list(features)
    by_short, by_package = _catalogue(index if isinstance(index, dict) else {})
    groups = _groups(model, features)
    grouped = {m for g in groups.values() for m in g["members"]}
    always = [
        s
        for s, info in features.items()
        if s not in grouped and info.get("presence") == "mandatory"
    ]

    pairs = _constraints(model)
    needs: dict[str, list[str]] = {}
    for source, target in pairs:
        if source in features and target in features:
            needs.setdefault(source, [])
            if target not in needs[source]:
                needs[source].append(target)
    forced = _forced(features, groups, needs, always)

    def entry(short: str) -> dict:
        info = features[short]
        published = by_short.get(short) or by_package.get(
            str(info.get("package") or "")
        )
        reason = forced.get(short) or {}
        return {
            "short": short,
            "org": info.get("org") or "",
            "package": info.get("package") or "",
            "description": (published or {}).get("description") or "",
            "version": _version(published) if published else None,
            "published": published is not None,
            "url": link(short) if (published is not None and link) else None,
            "forced_by": reason.get("by"),
            "forced_group": reason.get("group"),
        }

    branches = {ALWAYS: [], OPTIONAL: []}
    placed: set[str] = set()
    for short in order:
        owner = next((o for o, g in groups.items() if short in g["members"]), None)
        if owner is None:
            branch = ALWAYS if short in always else OPTIONAL
            branches[branch].append({"kind": "feature", "feature": entry(short)})
            continue
        if owner in placed:
            continue
        placed.add(owner)
        group = groups[owner]
        branches[ALWAYS if group["required"] else OPTIONAL].append(
            {
                "kind": "group",
                "owner": owner,
                "group_kind": group["kind"],
                "required": group["required"],
                "rule": group["rule"],
                "members": [entry(m) for m in group["members"]],
            }
        )

    rules: dict[str, list[str]] = {}
    for source, target in pairs:
        targets = rules.setdefault(source, [])
        if target not in targets:
            targets.append(target)

    def position(short):
        return order.index(short) if short in order else len(order)

    uvl = spl.get("uvl") if isinstance(spl.get("uvl"), dict) else {}
    return {
        "doi": str(uvl.get("doi") or ""),
        "version": str(uvl.get("version") or ""),
        "branches": [
            {"key": key, "items": branches[key]}
            for key in (ALWAYS, OPTIONAL)
            if branches[key]
        ],
        "counts": {
            "features": len(features),
            "always": len(always),
            "optional": sum(
                1 for item in branches[OPTIONAL] if item["kind"] == "feature"
            ),
            "groups": len(groups),
        },
        "rules": [
            {"feature": source, "needs": targets}
            for source, targets in sorted(
                rules.items(), key=lambda item: position(item[0])
            )
        ],
        "forced": [
            {"short": short, **forced[short]} for short in order if short in forced
        ],
        "unpublished": [
            short
            for short in order
            if not (
                by_short.get(short)
                or by_package.get(str(features[short].get("package") or ""))
            )
        ],
    }
