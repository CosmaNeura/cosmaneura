"""Render failed plan events using only reviewed source text and fixed labels."""

import json
import re
import sys
from pathlib import Path

from contract import Stop
from render_plan import literal_address, source_catalog

INFRA = Path(__file__).resolve().parents[2] / "infra"
SUMMARIES = {
    "External Program Execution Failed",
    "Unexpected External Program Results",
    "Resource precondition failed",
    "Invalid index",
    "Invalid function argument",
    "Invalid value for input variable",
    "Error acquiring the state lock",
    "Failed to load plugin schemas",
    "Invalid provider configuration",
    "Plugin did not respond",
}


def render(stream, infra=INFRA):
    sources = {p.name: p.read_text().splitlines() for p in infra.glob("*.tf")}
    messages = set()
    addresses = source_catalog(infra)
    for lines in sources.values():
        for line in lines:
            message = re.fullmatch(r'\s*error_message\s*=\s*"([^"$%\\]+)"\s*', line)
            if message:
                messages.add(message[1])

    # Only item/field names already present in the reviewed production template.
    template = (infra.parent / ".env.production.backend").read_text()
    fields = set(re.findall(r"^export ([A-Z][A-Z0-9_]*)=", template, re.M))
    refs = set(re.findall(r"op://\$\{OP_PROD_VAULT_UID\}/([\w-]+/[\w-]+)", template))
    result = set()
    for raw in stream:
        try:
            event = json.loads(raw)
        except (ValueError, RecursionError):
            continue  # Plain stderr and malformed events can contain arbitrary values.
        if not isinstance(event, dict) or event.get("type") != "diagnostic":
            continue
        diag = event.get("diagnostic")
        if not isinstance(diag, dict) or diag.get("severity") != "error":
            continue
        summary = diag.get("summary")
        label = (
            summary
            if isinstance(summary, str) and summary in SUMMARIES
            else "OpenTofu error"
        )
        address = diag.get("address")
        if isinstance(address, str):
            try:
                label += " in " + literal_address(address, addresses)
            except Stop:
                pass
        region = diag.get("range") or {}
        filename = region.get("filename")
        line = (region.get("start") or {}).get("line")
        if (
            filename in sources
            and type(line) is int
            and 1 <= line <= len(sources[filename])
        ):
            label += f" ({filename}:{line})"
        detail = diag.get("detail", "")
        if not isinstance(detail, str):
            detail = ""
        explanations = sorted(m for m in messages if m in detail)
        if summary == "Invalid index":
            for value in (diag.get("snippet") or {}).get("values", []):
                if value.get("traversal") in ("env.key", "secret.key"):
                    for field in fields:
                        if value.get("statement") == f'is "{field}"':
                            explanations.append(f"missing field {field}")
        if (
            summary == "External Program Execution Failed"
            or address == "data.external.secrets"
        ):
            for ref in sorted(refs):
                item, field = ref.split("/")
                for error_line in detail.splitlines():
                    if f"/{ref}" not in error_line and f'"{item}"' not in error_line:
                        continue
                    reason = "1Password reference"
                    if "isn't an item" in error_line:
                        reason = "1Password item not found for"
                    elif "isn't a field" in error_line:
                        reason = "1Password field not found for"
                    explanations.append(f"{reason} {item}/{field}")
                    break
        result.add(" — ".join([label, *explanations]))
    return sorted(result) or ["OpenTofu supplied no safely identifiable diagnostic."]


if __name__ == "__main__":
    # The workflow suppresses this process's stdout and stderr. Only this
    # explicit report can reach either GitHub output surface.
    Path(sys.argv[1]).write_text("\n".join(render(sys.stdin.buffer)) + "\n")
