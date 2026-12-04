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


def card_first_line(source: dict, *, marker_present: bool | None = None) -> str:
    """BLOCKED while the checkout marker is absent; live-user line once it exists."""

    present = (
        checkout_marker_present(source=source)
        if marker_present is None
        else marker_present
    )
    key = "live_user_line" if present else "blocked_first_line"
    return " ".join(str(source[key]).split())


def render_card(source: dict, *, marker_present: bool | None = None) -> str:
    first_line = card_first_line(source, marker_present=marker_present)
    lines: list[str] = [
        f"# {source['meta']['title']}",
        "",
        first_line,
        "",
        "## What John's one click changes",
        "",
        str(source["one_click"]["summary"]).strip(),
        "",
    ]
    for change in source["one_click"]["changes"]:
        lines.append(
            f"- `{change['setting']}`: `{change['from']}` → `{change['to']}` — "
            f"{str(change['effect']).strip()}"
        )
    lines.extend(["", "Does **not** change:", ""])
    for item in source["one_click"]["does_not_change"]:
        lines.append(f"- {item}")

    lines.extend(["", "## Prices ($60 MCD / $90 public)", ""])
    for price in source["prices"]:
        dollars = price["dollars"]
        lines.append(
            f"- `{price['setting']}` → **${dollars}** per {price['per']} per "
            f"{price['interval']} ({price['audience']}; "
            f"{price['unit_amount_cents']} cents; {price.get('shape', price.get('note', ''))})"
        )

    lines.extend(["", "## Settings and code names", ""])
    for setting in source["settings"]:
        status = setting["status"]
        code = setting.get("code") or "(missing from repository)"
        role = str(setting["role"]).strip()
        if status == "missing":
            lines.append(
                f"- `{setting['name']}` — **missing** from code. {role}. "
                f"{str(setting.get('note', '')).strip()}"
            )
        else:
            extra = ""
            if setting.get("changed_by_one_click"):
                extra = " **Changed by the one click.**"
            elif setting.get("before_turn_on") is not None:
                extra = (
                    f" Before: `{setting['before_turn_on']}`; "
                    f"after click: `{setting['after_one_click']}`."
                )
            note = str(setting.get("note", "")).strip()
            if note:
                extra = f"{extra} {note}".rstrip()
            lines.append(f"- `{setting['name']}` (`{code}`) — {role}.{extra}")

    lines.extend(["", "## Secrets (name only — never paste values)", ""])
    for name in source["secrets_by_name_only"]:
        lines.append(f"- `{name}`")

    lines.extend(["", "## Pre-checks (before the click)", ""])
    for check in source["pre_checks"]:
        lines.append(f"- **{check['id']}:** {str(check['check']).strip()}")

    lines.extend(["", "## The one click", ""])
    lines.append(
        "John alone sets `STRIPE_BILLING_ENABLED` from `false` to `true` in the "
        "environment vault/setting he controls. Agents do not flip this flag, "
        "edit env files, Terraform/OpenTofu variables, or live settings."
    )

    lines.extend(["", "## Post-checks (after the click)", ""])
    for check in source["post_checks"]:
        lines.append(f"- **{check['id']}:** {str(check['check']).strip()}")

    lines.extend(["", "## How to undo", ""])
    lines.append(str(source["undo"]["summary"]).strip())
    lines.append("")
    for step in source["undo"]["steps"]:
        lines.append(f"1. {step}")

    lines.extend(["", "## Gaps found in code (do not invent names)", ""])
    for gap in source["gaps"]:
        lines.append(
            f"- **{gap['id']}** ({gap['severity']}): {str(gap['detail']).strip()}"
        )

    lines.extend(
        [
            "",
            "## Related",
            "",
        ]
    )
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
