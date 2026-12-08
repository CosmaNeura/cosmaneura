"""Only reviewed identifiers and error text may reach production plan logs."""

import json
import unittest

from plan_diagnostics import render


def diagnostic(**fields):
    return json.dumps(
        {"type": "diagnostic", "diagnostic": {"severity": "error", **fields}}
    )


class PlanDiagnosticTests(unittest.TestCase):
    def test_external_error_shows_only_the_reviewed_reference(self):
        event = diagnostic(
            summary="External Program Execution Failed",
            address="data.external.secrets",
            detail="resolving op://private/recall-production-api-key/credential: "
            '"recall-production-api-key" isn\'t an item in a private vault\n::warning::private',
        )
        self.assertEqual(
            render(["private stderr", event, event]),
            [
                "External Program Execution Failed in data.external.secrets"
                " — 1Password item not found for recall-production-api-key/credential"
            ],
        )

    def test_precondition_keeps_source_text_and_drops_provider_values(self):
        message = (
            "Session Prep production activation requires the exact Clerk issuer "
            "and an existing record-grant signing secret"
        )
        event = diagnostic(
            summary="Resource precondition failed",
            address='azurerm_container_app.app["private"]',
            detail="private\n" + message,
            snippet={"values": [{"statement": "private"}]},
        )
        self.assertEqual(
            render([event]),
            [f"Resource precondition failed in azurerm_container_app.app — {message}"],
        )

    def test_unknown_diagnostics_keep_only_a_verified_source_location(self):
        event = diagnostic(
            summary="private",
            detail="private",
            address="private",
            range={"filename": "main.tf", "start": {"line": 1}},
        )
        self.assertEqual(render([event]), ["OpenTofu error (main.tf:1)"])
        self.assertEqual(
            render(["private", "{}", b"\xff"]),
            ["OpenTofu supplied no safely identifiable diagnostic."],
        )

    def test_index_diagnostic_names_only_reviewed_fields(self):
        event = diagnostic(
            summary="Invalid index",
            snippet={
                "values": [
                    {"traversal": "secret.key", "statement": 'is "RECALL_API_KEY"'},
                    {"traversal": "env.key", "statement": 'is "private"'},
                ]
            },
        )
        self.assertEqual(
            render([event]), ["Invalid index — missing field RECALL_API_KEY"]
        )
