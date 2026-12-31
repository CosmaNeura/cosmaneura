#!/usr/bin/env python3
"""Render docs/billing-turn-on/CARD.md from docs/billing-turn-on/source.yaml.

The card is never hand-edited. Change the YAML source and re-run this script.
Exits 0 after writing (or after a dry check with --check).
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "docs" / "billing-turn-on" / "source.yaml"
CARD = ROOT / "docs" / "billing-turn-on" / "CARD.md"
CHECKOUT_MARKER_NAME = "checkout_required_at"


def load_source(path: Path = SOURCE) -> dict:
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise SystemExit("billing turn-on source must be a mapping")
    return data


def checkout_marker_name(source: dict | None = None) -> str:
    data = source if source is not None else load_source()
    configured = data.get("checkout_marker", {}).get("name")
    if isinstance(configured, str) and configured.strip():
        return configured.strip()
    return CHECKOUT_MARKER_NAME


def checkout_marker_present(root: Path = ROOT, *, source: dict | None = None) -> bool:
    """True once the checkout marker exists under app/ (not docs/scripts)."""

    marker = checkout_marker_name(source)
    app_root = root / "app"
    if not app_root.is_dir():
        return False
    for path in app_root.rglob("*.py"):
        if marker in path.read_text(encoding="utf-8"):
            return True
    return False


def _flat(value: object) -> str:
    return " ".join(str(value).split())


def card_first_line(source: dict) -> str:
    """Always the existing-live-user line."""

    return _flat(source["live_user_line"])


def card_applies_line(source: dict, *, marker_present: bool | None = None) -> str:
    """Pending-#1079 line while the marker is absent under app/; else present line."""

    present = (
        checkout_marker_present(source=source)
        if marker_present is None
        else marker_present
    )
    key = "applies_present_line" if present else "applies_pending_line"
    return _flat(source[key])


def render_card(source: dict, *, marker_present: bool | None = None) -> str:
    present = (
        checkout_marker_present(source=source)
        if marker_present is None
        else marker_present
    )
    mechanism = source["mechanism"]
    lines: list[str] = [
        f"# {source['meta']['title']}",
        "",
        card_first_line(source),
        "",
        card_applies_line(source, marker_present=present),
        "",
        _flat(source["trial_comp_line"]),
        "",
        _flat(source["ship_order_line"]),
        "",
        "## How a production flag changes",
        "",
        _flat(mechanism["summary"]),
        "",
    ]
    for fact in mechanism["facts"]:
        lines.append(f"- `{fact['file']}:{fact['line']}` — `{fact['text']}`")
    lines.append(f"- Plan: `{mechanism['plan_workflow']}`")
    lines.append(
        f"- Apply: `{mechanism['apply_workflow']}` (inputs: "
        + ", ".join(f"`{name}`" for name in mechanism["apply_inputs"])
        + ")"
    )

    lines.extend(
        ["", "## Preconditions", "", _flat(source["preconditions_heading"]), ""]
    )
    for item in source["preconditions"]:
        who = {"john": "John", "team": "Team", "cos": "Team (CoS)"}[item["who"]]
        lines.append(f"- [ ] **{item['id']}** ({who}): {_flat(item['check'])}")

    lines.extend(["", "## John's steps (same three for each stage)", ""])
    for step in source["john_steps_per_stage"]:
        lines.append(f"1. {_flat(step)}")

    for stage in source["stages"]:
        lines.extend(["", f"## {stage['title']}", ""])
        if stage.get("after"):
            lines.append(f"- **When:** {_flat(stage['after'])}")
        lines.append(f"- **PR change:** {_flat(stage['pr_change'])}")
        lines.append(f"- **Live users:** {_flat(stage['live_users'])}")
        lines.append(f"- **Undo:** {_flat(stage['undo'])}")

    public_dollars = next(
        price["dollars"]
        for price in source["prices"]
        if price["setting"] == "STRIPE_PRICE_ID"
    )
    lines.extend(["", f"## Prices ($60 MCD / ${public_dollars} public)", ""])
    for price in source["prices"]:
        dollars = price["dollars"]
        accepted = price.get("accepted_unit_amount_cents")
        amount_note = (
            f"{price['unit_amount_cents']} cents"
            if not accepted
            else (
                f"{price['unit_amount_cents']} cents list; accepts "
                + "/".join(str(value) for value in accepted)
            )
        )
        lines.append(
            f"- `{price['setting']}` → **${dollars}** per {price['per']} per "
            f"{price['interval']} ({price['audience']}; "
            f"{amount_note}; {price.get('shape', price.get('note', ''))})"
        )

    lines.extend(["", "## Settings and code names", ""])
    for setting in source["settings"]:
        role = _flat(setting["role"])
        code = setting.get("code") or "(missing from repository)"
        status = setting["status"]
        if status == "pending" and not present:
            head = f"- `{setting['name']}` (`{code}`, **pending #1079**) — {role}."
        else:
            head = f"- `{setting['name']}` (`{code}`) — {role}."
        extra = ""
        if setting.get("prod_line"):
            extra += f" Production line: `{setting['prod_line']}`."
        if setting.get("before_turn_on") is not None:
            extra += f" Production today: `{setting['before_turn_on']}`."
        if setting.get("changed_in_stage"):
            extra += f" **Changed in Stage {setting['changed_in_stage']}.**"
        note = _flat(setting.get("note", ""))
        if note:
            extra += f" {note}"
        lines.append(f"{head}{extra}")

    lines.extend(["", "## Secrets (name only — never paste values)", ""])
    for name in source["secrets_by_name_only"]:
        lines.append(f"- `{name}`")

    lines.extend(["", "## Post-checks", ""])
    for check in source["post_checks"]:
        lines.append(f"- **{check['id']}:** {_flat(check['check'])}")

    lines.extend(["", "## Gaps found in code (do not invent names)", ""])
    for gap in source["gaps"]:
        lines.append(f"- **{gap['id']}** ({gap['severity']}): {_flat(gap['detail'])}")

    lines.extend(["", "## Related", ""])
    for path in source["meta"]["related_docs"]:
        lines.append(f"- `{path}`")
    lines.append("")
    lines.append(
        "<!-- Generated by scripts/render_billing_turn_on_card.py from "
        "docs/billing-turn-on/source.yaml. Do not hand-edit. -->"
    )
    lines.append("")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--check",
        action="store_true",
        help="exit 1 if CARD.md differs from a fresh render (no write)",
    )
    parser.add_argument(
        "--source",
        type=Path,
        default=SOURCE,
        help="path to source.yaml",
    )
    parser.add_argument(
        "--out",
        type=Path,
        default=CARD,
        help="path to CARD.md",
    )
    args = parser.parse_args(argv)
    rendered = render_card(load_source(args.source))
    if args.check:
        existing = args.out.read_text(encoding="utf-8") if args.out.exists() else ""
        if existing != rendered:
            print("CARD.md is out of date; re-run the renderer", file=sys.stderr)
            return 1
        print("CARD.md matches source.yaml")
        return 0
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(rendered, encoding="utf-8")
    print(f"wrote {args.out.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
