"""Render plan actions using static addresses from the reviewed Terraform source."""

import collections
import json
import re
import sys

from contract import REPO_ROOT, Stop, require

IDENT = r"[A-Za-z_][A-Za-z0-9_-]*"
# Instance indexes can hold arbitrary user strings. Never render them.
INSTANCE_KEY = r'\[(?:[0-9]+|"(?:[^"\\]|\\.)*")\]'
INDEX = f"(?:{INSTANCE_KEY})?"
ACTIONS = {
    ("no-op",): "unchanged",
    ("read",): "read",
    ("create",): "create",
    ("update",): "update",
    ("delete",): "delete",
    ("delete", "create"): "replace (delete first)",
    ("create", "delete"): "replace (create first)",
    ("forget",): "remove from state",
}
# Setting-name evidence is built for these production apps only. Plain addresses, no instance keys.
EVIDENCE_APPS = frozenset(
    f"azurerm_container_app.{name}" for name in ("app", "worker", "scheduler")
)
EVIDENCE_PATH_LIMIT = 40
SAFE_NAME = re.compile(r"[A-Za-z0-9_.:-]{1,64}")
RECALL_KEY_PATH = "secret[recall-api-key].value"
PLACEHOLDER_VALUES = frozenset(
    {
        "changeme",
        "change-me",
        "placeholder",
        "dummy",
        "todo",
        "tbd",
        "none",
        "null",
        "xxx",
    }
)
UNKNOWN = object()
MISSING = object()
EMPTY = object()


def source_catalog(root):
    """Index literal HCL declarations in the root and declared local modules."""
    declarations = set()
    for source in sorted(root.glob("*.tf")):
        text = source.read_text()
        for match in re.finditer(
            rf'^\s*(resource|data) "({IDENT})" "({IDENT})"\s*{{', text, re.M
        ):
            mode, kind, name = match.groups()
            declarations.add(f"{'data.' if mode == 'data' else ''}{kind}.{name}")
        for match in re.finditer(rf'^\s*output "({IDENT})"\s*{{', text, re.M):
            declarations.add(f"output.{match[1]}")
        for match in re.finditer(
            rf'^module "({IDENT})"\s*{{[^{{}}]*?\bsource\s*=\s*"\./([a-zA-Z0-9_/-]+)"',
            text,
            re.M,
        ):
            declarations.update(
                f"module.{match[1]}.{name}" for name in source_catalog(root / match[2])
            )
    return declarations


def literal_address(address, catalog):
    require(
        re.fullmatch(
            rf"(?:module\.{IDENT}{INDEX}\.)*(?:data\.)?{IDENT}\.{IDENT}{INDEX}", address
        ),
        "plan_address",
    )
    literal = re.sub(INSTANCE_KEY, "", address)
    require(literal in catalog, "plan_unreviewed_address")
    return literal


def _name(text):
    require(isinstance(text, str) and SAFE_NAME.fullmatch(text), "plan_evidence_name")
    return text


def _sub(mask, key):
    if isinstance(mask, dict):
        return mask.get(key)
    if isinstance(mask, list) and isinstance(key, int) and key < len(mask):
        return mask[key]
    return None


def _leaves(node, unknown, sensitive, path, out):
    """Flatten a plan value into {path: value}; values stay in this process and are never rendered."""
    if unknown is True or (sensitive is True and node is None):
        out[path] = UNKNOWN
    elif isinstance(node, dict | list) and not node and path:
        out[path] = EMPTY
    elif isinstance(node, dict):
        hidden = unknown.keys() if isinstance(unknown, dict) else ()
        for key in sorted(node.keys() | {k for k in hidden if unknown[k]}):
            _leaves(
                node.get(key),
                _sub(unknown, key),
                _sub(sensitive, key),
                f"{path}.{_name(key)}" if path else _name(key),
                out,
            )
    elif isinstance(node, list):
        named = all(
            isinstance(i, dict) and isinstance(i.get("name"), str) for i in node
        ) and len({i["name"] for i in node}) == len(node)
        for index, item in enumerate(node):
            part = f"[{_name(item['name'])}]" if named else f"[{index}]"
            _leaves(
                item, _sub(unknown, index), _sub(sensitive, index), path + part, out
            )
    else:
        out[path] = node


def _state(value):
    if not isinstance(value, str | None):
        return None
    text = (value or "").strip()
    return (
        "blank"
        if not text
        else "placeholder"
        if text.lower() in PLACEHOLDER_VALUES
        else "filled"
    )


def _evidence(address, change):
    """Names and actions only: changed attribute paths, plus a sanitized direction flag for the Recall key."""
    before, after = {}, {}
    if change.get("before") is not None:
        _leaves(change["before"], None, change.get("before_sensitive"), "", before)
    if change.get("after") is not None:
        _leaves(
            change["after"],
            change.get("after_unknown"),
            change.get("after_sensitive"),
            "",
            after,
        )
    changed = sorted(
        p
        for p in before.keys() | after.keys()
        if after.get(p, MISSING) is UNKNOWN
        or before.get(p, MISSING) != after.get(p, MISSING)
    )
    require(all(p for p in changed), "plan_evidence_shape")
    shown = (
        "; ".join(f"`{p}`" for p in changed)
        if len(changed) <= EVIDENCE_PATH_LIMIT
        else f"more than {EVIDENCE_PATH_LIMIT} paths (list withheld)"
    )
    line = f"- `{address}`: {ACTIONS[tuple(change['actions'])]}; changed: {shown or 'none visible'}"
    if RECALL_KEY_PATH in changed:
        was, now = (
            _state(before.get(RECALL_KEY_PATH)),
            _state(after.get(RECALL_KEY_PATH)),
        )
        line += f"; recall-api-key: {f'{was}_to_{now}' if was and now else 'unknown'}"
    return line


def render(plan, catalog):
    require(
        plan["format_version"] == "1.2"
        and plan.get("errored") is not True
        and plan.get("complete") is not False
        and not plan.get("deferred_changes")
        and not plan.get("action_invocations"),
        "plan_format_or_incomplete",
    )
    rows = collections.Counter()
    evidence = []
    for key, category in (("resource_changes", "Plan"), ("resource_drift", "Drift")):
        for resource in plan.get(key, []):
            address = literal_address(resource["address"], catalog)
            change = resource["change"]
            action = ACTIONS[tuple(change["actions"])]
            require(
                "importing" not in change
                and "previous_address" not in resource
                and "deposed" not in resource,
                "plan_unsupported_operation",
            )
            if action != "unchanged":
                rows[category, address, action] += 1
                if (
                    category == "Plan"
                    and address in EVIDENCE_APPS
                    and resource["address"] == address
                ):
                    evidence.append(_evidence(address, change))
    for name, change in plan.get("output_changes", {}).items():
        address = f"output.{name}"
        require(address in catalog, "plan_unreviewed_output")
        action = ACTIONS[tuple(change["actions"])]
        if action != "unchanged":
            rows["Output", address, action] += 1
    require(len(rows) <= 250, "plan_summary_size")
    result = [
        "## Protected Terraform Plan",
        "",
        "Review actions by source address. Instance keys, attribute names and values are omitted.",
        "Stop if this detail is insufficient to approve the change.",
        "",
    ]
    if rows:
        result.extend(
            [
                "| Section | Source address | Action | Count |",
                "| --- | --- | --- | ---: |",
            ]
        )
        result.extend(
            f"| {category} | `{address}` | {action} | {count} |"
            for (category, address, action), count in sorted(rows.items())
        )
    else:
        result.append("No resource or output changes or drift.")
    if evidence:
        result.extend(
            [
                "",
                "## Changed setting names (names only, no values)",
                "",
                *sorted(evidence),
            ]
        )
    return "\n".join(result) + "\n"


def main():
    try:
        summary = render(json.load(sys.stdin), source_catalog(REPO_ROOT / "infra"))
        # Build all output in memory so refusal cannot emit a partial review.
        sys.stdout.write(summary)
    except (Stop, OSError, TypeError, ValueError, KeyError, AttributeError):
        print("OpenTofu plan could not be rendered safely.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
