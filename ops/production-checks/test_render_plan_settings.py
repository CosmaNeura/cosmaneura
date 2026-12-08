"""Offline tests: the Plan summary names changed settings on the three production apps, never values."""

import copy
import io
import json
import re
import unittest
from unittest.mock import patch

import contract
import render_plan

CATALOG = render_plan.source_catalog(contract.REPO_ROOT / "infra")
APPS = ("app", "worker", "scheduler")
SECRET_PATH = "secret[recall-api-key].value"
CANARIES = (
    "SYNTH-KEY-OLD",
    "SYNTH-KEY-NEW",
    "SYNTH-WEBHOOK-CANARY",
    "SYNTH-IMAGE-CANARY",
)


def settings(key_value, image="img-1", webhook="SYNTH-WEBHOOK-CANARY"):
    return {
        "name": "synthetic-app",
        "template": [
            {
                "container": [
                    {
                        "name": "main",
                        "image": f"synthetic.invalid/{image}",
                        "env": [
                            {"name": "RECALL_API_KEY", "secret_name": "recall-api-key"},
                            {
                                "name": "RECALL_API_BASE",
                                "value": "https://synthetic.invalid",
                            },
                        ],
                    }
                ],
                "min_replicas": 1,
            }
        ],
        "secret": [
            {"name": "recall-api-key", "value": key_value},
            {"name": "recall-webhook-secret", "value": webhook},
        ],
    }


def plan(before=None, after=None, apps=APPS, after_unknown=None):
    before, after = before or settings(""), after or settings("SYNTH-KEY-NEW")
    return {
        "format_version": "1.2",
        "resource_changes": [
            {
                "address": f"azurerm_container_app.{name}",
                "change": {
                    "actions": ["update"],
                    "before": before,
                    "after": after,
                    "after_unknown": after_unknown or {},
                    "before_sensitive": {"secret": True},
                    "after_sensitive": {"secret": True},
                },
            }
            for name in apps
        ],
    }


def evidence(summary):
    """The evidence section as {resource: (changed paths, direction)}; table rows never carry it."""
    section = summary.partition("## Changed setting names")[2]
    found = {}
    for line in section.splitlines():
        match = re.fullmatch(
            r"- `([^`]+)`: (\S+); changed: (.*?)(?:; recall-api-key: (\S+))?", line
        )
        if match:
            paths = tuple(re.findall(r"`([^`]+)`", match[3]))
            found[match[1]] = (match[2], paths, match[4])
    return found


def only_recall_key(summary, direction):
    """What a turn-on (blank_to_filled) or restore (filled_to_blank) check can rely on."""
    found = evidence(summary)
    return set(found) == {f"azurerm_container_app.{n}" for n in APPS} and all(
        v == ("update", (SECRET_PATH,), direction) for v in found.values()
    )


class SettingNameTests(unittest.TestCase):
    def render(self, **kwargs):
        summary = render_plan.render(plan(**kwargs), CATALOG)
        for canary in CANARIES + ("recall-api-key-value",):
            self.assertNotIn(canary, summary)
        return summary

    def test_intended_turn_on_change_is_the_only_change(self):
        summary = self.render()
        self.assertTrue(only_recall_key(summary, "blank_to_filled"))
        self.assertFalse(only_recall_key(summary, "filled_to_blank"))
        self.assertEqual(summary.count("| update | 1 |"), 3)

    def test_intended_restore_change_direction(self):
        summary = self.render(before=settings("SYNTH-KEY-OLD"), after=settings(""))
        self.assertTrue(only_recall_key(summary, "filled_to_blank"))
        self.assertFalse(only_recall_key(summary, "blank_to_filled"))

    def test_placeholder_unknown_and_filled_directions(self):
        cases = [
            (
                settings("Placeholder"),
                settings("SYNTH-KEY-NEW"),
                "placeholder_to_filled",
            ),
            (settings("   "), settings("SYNTH-KEY-NEW"), "blank_to_filled"),
            (settings("SYNTH-KEY-OLD"), settings("SYNTH-KEY-NEW"), "filled_to_filled"),
            (settings(""), settings(None), "blank_to_blank"),
            (settings(""), settings(5), "unknown"),
        ]
        for before, after, want in cases:
            with self.subTest(want=want):
                found = evidence(self.render(before=before, after=after))
                self.assertEqual({v[2] for v in found.values()}, {want})
        unknown = self.render(
            after_unknown={"secret": [{"value": True}, {}]},
        )
        self.assertEqual({v[2] for v in evidence(unknown).values()}, {"unknown"})

    def test_every_extra_change_is_named_and_stops_the_intended_check(self):
        extra = {
            "image": (settings("", image="img-2"), "template[0].container[main].image"),
            "webhook secret": (
                settings("", webhook="SYNTH-OTHER"),
                "secret[recall-webhook-secret].value",
            ),
        }
        for label, (before, path) in extra.items():
            with self.subTest(label):
                after = copy.deepcopy(before)
                after["secret"][0]["value"] = "SYNTH-KEY-NEW"
                if label == "image":
                    after["template"][0]["container"][0]["image"] = (
                        "synthetic.invalid/img-3"
                    )
                else:
                    after["secret"][1]["value"] = "SYNTH-WEBHOOK-NEW"
                summary = self.render(before=before, after=after)
                self.assertFalse(only_recall_key(summary, "blank_to_filled"))
                self.assertTrue(all(path in v[1] for v in evidence(summary).values()))
        after = settings("SYNTH-KEY-NEW")
        after["template"][0]["container"][0]["env"].append(
            {"name": "SYNTH_EXTRA", "value": "v"}
        )
        after["template"][0]["min_replicas"] = 2
        paths = evidence(self.render(after=after))["azurerm_container_app.app"][1]
        self.assertIn("template[0].container[main].env[SYNTH_EXTRA].name", paths)
        self.assertIn("template[0].min_replicas", paths)

    def test_missing_resource_fourth_row_and_replace_are_visible(self):
        two = self.render(apps=("app", "worker"))
        self.assertFalse(only_recall_key(two, "blank_to_filled"))
        extra = plan()
        extra["resource_changes"].append(
            {
                "address": "azurerm_container_app.worker",
                "change": {"actions": ["delete", "create"]},
            }
        )
        summary = render_plan.render(extra, CATALOG)
        self.assertIn(
            "| Plan | `azurerm_container_app.worker` | replace (delete first) | 1 |",
            summary,
        )

    def test_legacy_summary_is_unchanged_without_app_changes(self):
        self.assertEqual(
            render_plan.render({"format_version": "1.2"}, CATALOG),
            "## Protected Terraform Plan\n\nReview actions by source address. Instance keys, attribute names and values are omitted.\n"
            "Stop if this detail is insufficient to approve the change.\n\nNo resource or output changes or drift.\n",
        )
        summary = self.render()
        table = summary.partition("\n## Changed setting names")[0]
        self.assertTrue(table.startswith("## Protected Terraform Plan"))
        self.assertEqual(
            [line for line in summary.splitlines() if line.startswith("|")],
            [line for line in table.splitlines() if line.startswith("|")],
        )

    def test_unsafe_setting_name_refuses_without_output(self):
        after = settings("SYNTH-KEY-NEW")
        after["secret"].append({"name": "SYNTH-IMAGE-CANARY value=x", "value": "v"})
        output, diagnostics = io.StringIO(), io.StringIO()
        with (
            patch("sys.stdin", io.StringIO(json.dumps(plan(after=after)))),
            patch("sys.stdout", output),
            patch("sys.stderr", diagnostics),
        ):
            self.assertEqual(render_plan.main(), 1)
        self.assertEqual(output.getvalue(), "")
        self.assertEqual(
            diagnostics.getvalue(), "OpenTofu plan could not be rendered safely.\n"
        )

    def test_instance_keyed_and_drift_rows_get_no_setting_evidence(self):
        keyed = plan()
        keyed["resource_changes"][0]["address"] = (
            'azurerm_container_app.app["SYNTH-KEY-NEW"]'
        )
        self.assertNotIn(
            "azurerm_container_app.app`: update; changed",
            render_plan.render(keyed, CATALOG),
        )


if __name__ == "__main__":
    unittest.main()
