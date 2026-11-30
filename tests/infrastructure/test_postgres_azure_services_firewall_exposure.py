"""Spec for the staging and production Postgres Azure-services firewall rule.

The tests build the firewall request the pinned AzureRM provider sends, then
apply the flexible-server firewall decision documented by Microsoft. They fail
while a public server still carries a 0.0.0.0–0.0.0.0 rule, and they pass
when that rule is gone or public network access is turned off.

Provider and SDK behavior reproduced here, at the versions locked in
infra-staging/.terraform.lock.hcl and infra/.terraform.lock.hcl:

- hashicorp/azurerm 4.26.0 copies start_ip_address and end_ip_address into
  FirewallRuleProperties and accepts any net.ParseIP address, including
  0.0.0.0. The rule name must match ^[a-zA-Z0-9-_]+$ and be 1–128 characters.
- go-azure-sdk resource-manager v0.20250314.1213156 JSON-marshals those
  fields as startIpAddress and endIpAddress, and marshals public network
  access and password auth as Enabled or Disabled.
- Microsoft’s flexible-server firewall article: a start and end of 0.0.0.0
  is the “allow public access from any Azure service within Azure” option,
  which includes subscriptions of other customers. Any other rule allows
  only an inclusive IPv4 range. With public access disabled there is no
  public endpoint. Otherwise the firewall denies the source.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import tempfile
from dataclasses import dataclass
from ipaddress import IPv4Address
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]

STACKS = (
    "infra-staging/main.tf",
    "infra/main.tf",
)

# RFC 5737 documentation address. It stands for a public address Azure
# assigned to a virtual machine in a tenant the operator does not control.
# It is not a host this test contacts.
FOREIGN_AZURE_VM = "192.0.2.20"


@dataclass(frozen=True)
class Address:
    literal: str | None
    variable: str | None

    @classmethod
    def parse(cls, expression: str) -> Address:
        quoted = re.fullmatch(r'"([^"]+)"', expression)
        if quoted:
            return cls(quoted.group(1), None)
        variable = re.fullmatch(r"var\.[A-Za-z0-9_]+", expression)
        if variable:
            return cls(None, expression)
        raise AssertionError(f"unsupported firewall address expression: {expression}")


@dataclass(frozen=True)
class FirewallRule:
    name: str
    start: Address
    end: Address
    server_id: str


@dataclass(frozen=True)
class ServerPosture:
    stack: str
    server_name: str
    public_network_access_enabled: bool
    password_auth_enabled: bool
    delegated_subnet_id: str | None
    rules: tuple[FirewallRule, ...]


@dataclass(frozen=True)
class ProviderRule:
    name: str
    start_ip_address: str
    end_ip_address: str
    request_body: dict[str, object]


@dataclass(frozen=True)
class ProviderPayload:
    public_network_access: str
    password_auth: str
    network_body: dict[str, object]
    auth_body: dict[str, object]
    rules: tuple[ProviderRule, ...]


@dataclass(frozen=True)
class LoginDecision:
    allowed: bool
    matched_rule: str | None


def _read(path: str) -> str:
    return (ROOT / path).read_text()


def _hcl_block(source: str, declaration: str) -> str:
    start = source.index(declaration)
    opening_brace = source.index("{", start)
    depth = 0
    for index in range(opening_brace, len(source)):
        if source[index] == "{":
            depth += 1
        elif source[index] == "}":
            depth -= 1
            if depth == 0:
                return source[start : index + 1]
    raise AssertionError(f"unterminated HCL block: {declaration}")


def _assignment(block: str, name: str) -> str | None:
    match = re.search(rf"(?m)^\s*{re.escape(name)}\s*=\s*(.+?)\s*$", block)
    if match is None:
        return None
    return match.group(1)


def _required(block: str, name: str) -> str:
    value = _assignment(block, name)
    if value is None:
        raise AssertionError(f"missing {name}")
    return value


def _literal(expression: str) -> str:
    match = re.fullmatch(r'"([^"]*)"', expression)
    if match is None:
        raise AssertionError(f"expected a quoted literal, got {expression}")
    return match.group(1)


def _server_name(source: str) -> str:
    group = _hcl_block(source, 'resource "azurerm_resource_group" "main"')
    base_name = _literal(_required(group, "name"))
    server = _hcl_block(source, 'resource "azurerm_postgresql_flexible_server" "main"')
    name = _required(server, "name")
    if name != '"${local.base_name}-postgres"':
        raise AssertionError(f"unexpected server name expression: {name}")
    if "base_name = azurerm_resource_group.main.name" not in source:
        raise AssertionError("base_name is not the main resource group name")
    return f"{base_name}-postgres"


def _firewall_rules(source: str) -> tuple[FirewallRule, ...]:
    marker = 'resource "azurerm_postgresql_flexible_server_firewall_rule" "'
    rules: list[FirewallRule] = []
    search = 0
    while True:
        start = source.find(marker, search)
        if start < 0:
            break
        name_end = source.index('"', start + len(marker))
        block = _hcl_block(source, source[start : name_end + 1])
        rules.append(
            FirewallRule(
                name=_literal(_required(block, "name")),
                start=Address.parse(_required(block, "start_ip_address")),
                end=Address.parse(_required(block, "end_ip_address")),
                server_id=_required(block, "server_id"),
            )
        )
        search = name_end
    return tuple(rules)


def load_posture(stack: str) -> ServerPosture:
    source = _read(stack)
    server = _hcl_block(source, 'resource "azurerm_postgresql_flexible_server" "main"')
    public = _required(server, "public_network_access_enabled")
    password = _required(server, "password_auth_enabled")
    if public not in {"true", "false"} or password not in {"true", "false"}:
        raise AssertionError("server auth and network flags must be literals")
    return ServerPosture(
        stack=stack,
        server_name=_server_name(source),
        public_network_access_enabled=public == "true",
        password_auth_enabled=password == "true",
        delegated_subnet_id=_assignment(server, "delegated_subnet_id"),
        rules=_firewall_rules(source),
    )


_GO_PROVIDER = r"""
package main

import (
	"encoding/json"
	"fmt"
	"net"
	"os"
	"regexp"
)

type inputRule struct {
	Name  string `json:"name"`
	Start string `json:"start"`
	End   string `json:"end"`
}

type input struct {
	PublicNetworkAccessEnabled bool        `json:"public_network_access_enabled"`
	PasswordAuthEnabled        bool        `json:"password_auth_enabled"`
	Rules                      []inputRule `json:"rules"`
}

type firewallRuleProperties struct {
	EndIPAddress   string `json:"endIpAddress"`
	StartIPAddress string `json:"startIpAddress"`
}

type firewallRule struct {
	Properties firewallRuleProperties `json:"properties"`
}

type network struct {
	PublicNetworkAccess string `json:"publicNetworkAccess,omitempty"`
}

type authConfig struct {
	PasswordAuth string `json:"passwordAuth,omitempty"`
}

func nameAccepted(value string) bool {
	if len(value) < 1 || len(value) > 128 {
		return false
	}
	return regexp.MustCompile(`^[a-zA-Z0-9-_]+$`).MatchString(value)
}

func main() {
	var request input
	if err := json.NewDecoder(os.Stdin).Decode(&request); err != nil {
		fmt.Fprintf(os.Stderr, "decode: %v\n", err)
		os.Exit(2)
	}
	public := "Enabled"
	if !request.PublicNetworkAccessEnabled {
		public = "Disabled"
	}
	password := "Disabled"
	if request.PasswordAuthEnabled {
		password = "Enabled"
	}
	networkBody, err := json.Marshal(network{PublicNetworkAccess: public})
	if err != nil {
		fmt.Fprintf(os.Stderr, "network: %v\n", err)
		os.Exit(2)
	}
	authBody, err := json.Marshal(authConfig{PasswordAuth: password})
	if err != nil {
		fmt.Fprintf(os.Stderr, "auth: %v\n", err)
		os.Exit(2)
	}
	rules := make([]map[string]any, 0, len(request.Rules))
	for _, rule := range request.Rules {
		if !nameAccepted(rule.Name) || net.ParseIP(rule.Start) == nil || net.ParseIP(rule.End) == nil {
			fmt.Fprintf(os.Stderr, "provider rejected firewall rule %q\n", rule.Name)
			os.Exit(3)
		}
		body, err := json.Marshal(firewallRule{Properties: firewallRuleProperties{
			EndIPAddress:   rule.End,
			StartIPAddress: rule.Start,
		}})
		if err != nil {
			fmt.Fprintf(os.Stderr, "rule: %v\n", err)
			os.Exit(2)
		}
		var parsed map[string]any
		if err := json.Unmarshal(body, &parsed); err != nil {
			fmt.Fprintf(os.Stderr, "rule json: %v\n", err)
			os.Exit(2)
		}
		rules = append(rules, map[string]any{"name": rule.Name, "body": parsed})
	}
	var networkParsed map[string]any
	var authParsed map[string]any
	if err := json.Unmarshal(networkBody, &networkParsed); err != nil {
		fmt.Fprintf(os.Stderr, "network json: %v\n", err)
		os.Exit(2)
	}
	if err := json.Unmarshal(authBody, &authParsed); err != nil {
		fmt.Fprintf(os.Stderr, "auth json: %v\n", err)
		os.Exit(2)
	}
	encoded, err := json.Marshal(map[string]any{
		"network": networkParsed,
		"auth":    authParsed,
		"rules":   rules,
	})
	if err != nil {
		fmt.Fprintf(os.Stderr, "result: %v\n", err)
		os.Exit(2)
	}
	if _, err := os.Stdout.Write(encoded); err != nil {
		fmt.Fprintf(os.Stderr, "write: %v\n", err)
		os.Exit(2)
	}
}
"""


def provider_payload(posture: ServerPosture) -> ProviderPayload:
    """Run the provider's validation and JSON encoding with the Go stdlib."""
    literal_rules: list[FirewallRule] = []
    for rule in posture.rules:
        if rule.start.literal is None or rule.end.literal is None:
            continue
        literal_rules.append(rule)
    request = {
        "public_network_access_enabled": posture.public_network_access_enabled,
        "password_auth_enabled": posture.password_auth_enabled,
        "rules": [
            {"name": rule.name, "start": rule.start.literal, "end": rule.end.literal}
            for rule in literal_rules
        ],
    }
    with tempfile.TemporaryDirectory(prefix="postgres-firewall-provider-") as directory:
        program = Path(directory) / "provider.go"
        program.write_text(_GO_PROVIDER)
        completed = subprocess.run(
            ["go", "run", str(program)],
            input=json.dumps(request),
            text=True,
            capture_output=True,
            check=False,
            env={**os.environ, "GO111MODULE": "off"},
        )
    if completed.returncode != 0:
        raise AssertionError(completed.stderr.strip() or "provider encoding failed")
    parsed = json.loads(completed.stdout)
    rules = tuple(
        ProviderRule(
            name=item["name"],
            start_ip_address=item["body"]["properties"]["startIpAddress"],
            end_ip_address=item["body"]["properties"]["endIpAddress"],
            request_body=item["body"],
        )
        for item in parsed["rules"]
    )
    return ProviderPayload(
        public_network_access=parsed["network"]["publicNetworkAccess"],
        password_auth=parsed["auth"]["passwordAuth"],
        network_body=parsed["network"],
        auth_body=parsed["auth"],
        rules=rules,
    )


def _within_inclusive_range(source: str, start: str, end: str) -> bool:
    address = IPv4Address(source)
    return IPv4Address(start) <= address <= IPv4Address(end)


def login_decision(
    posture: ServerPosture,
    payload: ProviderPayload,
    source_ip: str,
    *,
    azure_service_in_any_tenant: bool,
) -> LoginDecision:
    """Flexible-server public login decision for one source.

    A 0.0.0.0–0.0.0.0 rule allows an Azure service in any tenant. Every other
    literal rule allows only its inclusive IPv4 range. A variable rule is the
    operator-supplied container-app egress address, which this source is not.
    Public network access Disabled has no public endpoint.
    """
    if payload.public_network_access != "Enabled":
        return LoginDecision(False, None)
    if (
        posture.delegated_subnet_id is not None
        and not posture.public_network_access_enabled
    ):
        return LoginDecision(False, None)

    literal_by_name = {rule.name: rule for rule in payload.rules}
    for rule in posture.rules:
        literal = literal_by_name.get(rule.name)
        if literal is not None:
            if (
                literal.start_ip_address == "0.0.0.0"
                and literal.end_ip_address == "0.0.0.0"
            ):
                if azure_service_in_any_tenant:
                    return LoginDecision(True, rule.name)
                continue
            if _within_inclusive_range(
                source_ip, literal.start_ip_address, literal.end_ip_address
            ):
                return LoginDecision(True, rule.name)
            continue
        if rule.start.variable is None or rule.start != rule.end:
            raise AssertionError(f"unresolved firewall rule {rule.name}")
    return LoginDecision(False, None)


def _assert_rule_targets_main_server(posture: ServerPosture) -> None:
    for rule in posture.rules:
        if rule.server_id != "azurerm_postgresql_flexible_server.main.id":
            raise AssertionError(
                f"{rule.name} is not attached to the application server"
            )


@pytest.mark.parametrize("stack", STACKS)
def test_foreign_azure_vm_cannot_reach_flexible_server_login(stack: str) -> None:
    posture = load_posture(stack)
    _assert_rule_targets_main_server(posture)
    payload = provider_payload(posture)
    decision = login_decision(
        posture,
        payload,
        FOREIGN_AZURE_VM,
        azure_service_in_any_tenant=True,
    )
    assert decision.allowed is False, (
        f"{posture.server_name} accepts a password login from an Azure VM in "
        f"another tenant via firewall rule {decision.matched_rule}; "
        f"publicNetworkAccess={payload.public_network_access}; "
        f"passwordAuth={payload.password_auth}; "
        f"rules={[rule.request_body for rule in payload.rules]}"
    )


@pytest.mark.parametrize("stack", STACKS)
def test_same_address_outside_azure_is_not_granted_by_the_services_pair(
    stack: str,
) -> None:
    posture = load_posture(stack)
    payload = provider_payload(posture)
    decision = login_decision(
        posture,
        payload,
        FOREIGN_AZURE_VM,
        azure_service_in_any_tenant=False,
    )
    assert decision.allowed is False


@pytest.mark.parametrize("stack", STACKS)
def test_provider_accepts_a_present_azure_services_pair(stack: str) -> None:
    posture = load_posture(stack)
    magic = [
        rule
        for rule in posture.rules
        if rule.start.literal == "0.0.0.0" and rule.end.literal == "0.0.0.0"
    ]
    if not magic:
        return
    payload = provider_payload(posture)
    accepted = {rule.name: rule for rule in payload.rules}
    for rule in magic:
        encoded = accepted[rule.name]
        assert encoded.request_body == {
            "properties": {"endIpAddress": "0.0.0.0", "startIpAddress": "0.0.0.0"}
        }


@pytest.mark.parametrize("stack", STACKS)
def test_deleting_the_azure_services_rule_stops_the_foreign_vm(stack: str) -> None:
    posture = load_posture(stack)
    narrowed = ServerPosture(
        stack=posture.stack,
        server_name=posture.server_name,
        public_network_access_enabled=posture.public_network_access_enabled,
        password_auth_enabled=posture.password_auth_enabled,
        delegated_subnet_id=posture.delegated_subnet_id,
        rules=tuple(
            rule
            for rule in posture.rules
            if not (rule.start.literal == "0.0.0.0" and rule.end.literal == "0.0.0.0")
        ),
    )
    payload = provider_payload(narrowed)
    decision = login_decision(
        narrowed,
        payload,
        FOREIGN_AZURE_VM,
        azure_service_in_any_tenant=True,
    )
    assert decision.allowed is False


@pytest.mark.parametrize("stack", STACKS)
def test_disabling_public_network_access_stops_the_foreign_vm(stack: str) -> None:
    posture = load_posture(stack)
    private = ServerPosture(
        stack=posture.stack,
        server_name=posture.server_name,
        public_network_access_enabled=False,
        password_auth_enabled=posture.password_auth_enabled,
        delegated_subnet_id=posture.delegated_subnet_id,
        rules=posture.rules,
    )
    payload = provider_payload(private)
    assert payload.public_network_access == "Disabled"
    decision = login_decision(
        private,
        payload,
        FOREIGN_AZURE_VM,
        azure_service_in_any_tenant=True,
    )
    assert decision.allowed is False
