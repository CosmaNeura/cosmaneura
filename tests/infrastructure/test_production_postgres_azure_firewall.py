"""Production Postgres must not accept logins from other Azure tenants.

The production stack declares a flexible server, a database named production,
and firewall rules. hashicorp/azurerm 4.73.0 copies each rule's start and end
addresses into the 2025-08-01 firewall API and turns public network access and
password authentication into Enabled or Disabled. Azure's own firewall then
decides who may open a connection. A rule whose start and end are both
0.0.0.0 is not a one-address range: Microsoft documents it as permission for
every address Azure allocates, including virtual machines in other customers'
subscriptions. These tests apply that decision to the addresses the provider
would send and require a foreign Azure virtual machine to be refused.

They fail while that rule is present. Removing it, or turning public network
access off, makes them pass. The container app's own egress address may stay.
"""

from __future__ import annotations

import ipaddress
import re
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

# Stand-in for the public IPv4 Azure assigns to a virtual machine created in
# another tenant. The 0.0.0.0 sentinel admits that class of address; the octets
# are only compared against ordinary ranges and single-host rules.
FOREIGN_AZURE_VM = ipaddress.IPv4Address("51.104.0.10")
# RFC 5737 documentation address. It is not an Azure-allocated address, so the
# sentinel alone must not admit it. An allow-all range would.
OTHER_INTERNET = ipaddress.IPv4Address("203.0.113.50")
POSTGRES_PORT = 5432


@dataclass(frozen=True)
class Endpoint:
    kind: str
    text: str
    ip: ipaddress.IPv4Address | None = None


@dataclass(frozen=True)
class FirewallRule:
    name: str
    server_id: str
    start: Endpoint
    end: Endpoint
    bound_to_scheduler_egress: bool


@dataclass(frozen=True)
class ServerPosture:
    source: str
    server_name: str
    public_network_access: str
    password_auth: str
    database_name: str
    database_server_id: str
    rules: tuple[FirewallRule, ...]


@dataclass(frozen=True)
class LoginDecision:
    tcp_accepted: bool
    password_login_reachable: bool
    reason: str


def test_azure_sentinel_is_not_a_single_address_range() -> None:
    """Lock the published firewall behavior the product configuration is judged with."""

    posture = _posture_from_rules(
        (
            FirewallRule(
                name="allow-access-from-azure-services",
                server_id="azurerm_postgresql_flexible_server.main.id",
                start=_literal("0.0.0.0"),
                end=_literal("0.0.0.0"),
                bound_to_scheduler_egress=False,
            ),
        ),
        public_network_access="Enabled",
        password_auth="Enabled",
    )
    foreign = _login_decision(posture, FOREIGN_AZURE_VM, azure_allocated=True)
    internet = _login_decision(posture, OTHER_INTERNET, azure_allocated=False)
    assert foreign.tcp_accepted and foreign.password_login_reachable
    assert not internet.tcp_accepted

    narrowed = _posture_from_rules(
        (
            FirewallRule(
                name="aca-prod-egress",
                server_id="azurerm_postgresql_flexible_server.main.id",
                start=Endpoint(
                    "scheduler_egress", "var.production_container_apps_egress_ipv4"
                ),
                end=Endpoint(
                    "scheduler_egress", "var.production_container_apps_egress_ipv4"
                ),
                bound_to_scheduler_egress=True,
            ),
        ),
        public_network_access="Enabled",
        password_auth="Enabled",
    )
    assert not _login_decision(
        narrowed, FOREIGN_AZURE_VM, azure_allocated=True
    ).tcp_accepted

    private = _posture_from_rules(
        posture.rules,
        public_network_access="Disabled",
        password_auth="Enabled",
    )
    assert not _login_decision(
        private, FOREIGN_AZURE_VM, azure_allocated=True
    ).tcp_accepted

    allow_all = _posture_from_rules(
        (
            FirewallRule(
                name="every-address",
                server_id="azurerm_postgresql_flexible_server.main.id",
                start=_literal("0.0.0.0"),
                end=_literal("255.255.255.255"),
                bound_to_scheduler_egress=False,
            ),
        ),
        public_network_access="Enabled",
        password_auth="Enabled",
    )
    assert _login_decision(
        allow_all, OTHER_INTERNET, azure_allocated=False
    ).tcp_accepted
    assert _login_decision(
        allow_all, FOREIGN_AZURE_VM, azure_allocated=True
    ).tcp_accepted


def test_rule_resource_name_does_not_hide_the_azure_sentinel() -> None:
    source = """
    resource "azurerm_postgresql_flexible_server_firewall_rule" "renamed" {
      name             = "not-the-portal-checkbox"
      server_id        = azurerm_postgresql_flexible_server.main.id
      start_ip_address = "0.0.0.0"
      end_ip_address   = "0.0.0.0"
    }
    """
    rules = _firewall_rules(source)
    assert len(rules) == 1
    posture = _posture_from_rules(tuple(rules), "Enabled", "Enabled")
    decision = _login_decision(posture, FOREIGN_AZURE_VM, azure_allocated=True)
    assert decision.tcp_accepted
    assert "not-the-portal-checkbox" in decision.reason


def test_foreign_azure_vm_cannot_reach_production_postgres_password_login() -> None:
    posture = _load_posture("infra/main.tf", expected_database="production")
    _assert_production_records_use_this_server(posture)
    foreign = _login_decision(posture, FOREIGN_AZURE_VM, azure_allocated=True)
    internet = _login_decision(posture, OTHER_INTERNET, azure_allocated=False)
    assert not foreign.tcp_accepted, foreign.reason
    assert not foreign.password_login_reachable, foreign.reason
    assert not internet.tcp_accepted, internet.reason


def test_foreign_azure_vm_cannot_reach_staging_postgres_password_login() -> None:
    posture = _load_posture("infra-staging/main.tf", expected_database="staging")
    foreign = _login_decision(posture, FOREIGN_AZURE_VM, azure_allocated=True)
    internet = _login_decision(posture, OTHER_INTERNET, azure_allocated=False)
    assert not foreign.tcp_accepted, foreign.reason
    assert not foreign.password_login_reachable, foreign.reason
    assert not internet.tcp_accepted, internet.reason


def _assert_production_records_use_this_server(posture: ServerPosture) -> None:
    assert posture.server_name == "cosmaneura-prod-postgres"
    assert posture.database_name == "production"
    assert posture.database_server_id == "azurerm_postgresql_flexible_server.main.id"
    assert all(rule.server_id == posture.database_server_id for rule in posture.rules)

    runner = (ROOT / "ops/production-checks/runner.py").read_text()
    assert 'HOST = "cosmaneura-prod-postgres.postgres.database.azure.com"' in runner
    assert 'r["path"] = p.path == "/production"' in runner
    assert "FROM public.practice" in runner

    database = (ROOT / "app/configuration/database.py").read_text()
    assert 'url = config("DATABASE_URL", cast=str)' in database
    assert "activemodel.init(database_url())" in database

    practice = (ROOT / "app/models/practice.py").read_text()
    appointment = (ROOT / "app/models/appointment.py").read_text()
    note = (ROOT / "app/models/ai_visit_note.py").read_text()
    assert "class Practice(" in practice and "table=True" in practice
    assert "class Appointment(" in appointment and "table=True" in appointment
    assert "class AIVisitNote(" in note and "table=True" in note

    connection = (ROOT / "infra/main.tf").read_text()
    assert ":5432/production?sslmode=verify-full" in connection, (
        "production connection string must target the production database on 5432"
    )


def _load_posture(relative: str, expected_database: str) -> ServerPosture:
    source = (ROOT / relative).read_text()
    server = _resource(source, "azurerm_postgresql_flexible_server", "main")
    server_attrs = _top_level_attributes(server)
    database = _resource(
        source, "azurerm_postgresql_flexible_server_database", "cosmaneura-database"
    )
    database_attrs = _top_level_attributes(database)
    database_name = _resolve_string(source, database_attrs["name"])
    assert database_name == expected_database

    auth = _nested_block(server, "authentication")
    auth_attrs = _top_level_attributes(auth) if auth is not None else {}
    password_auth = _provider_password_auth(
        auth_attrs.get("password_auth_enabled", "true") == "true"
    )
    public_network_access = _provider_public_network_access(
        server_attrs.get("public_network_access_enabled", "true") == "true"
    )
    return ServerPosture(
        source=relative,
        server_name=_server_name(source),
        public_network_access=public_network_access,
        password_auth=password_auth,
        database_name=database_name,
        database_server_id=database_attrs["server_id"],
        rules=tuple(_firewall_rules(source)),
    )


def _posture_from_rules(
    rules: tuple[FirewallRule, ...],
    public_network_access: str,
    password_auth: str,
) -> ServerPosture:
    return ServerPosture(
        source="<synthetic>",
        server_name="synthetic",
        public_network_access=public_network_access,
        password_auth=password_auth,
        database_name="production",
        database_server_id="azurerm_postgresql_flexible_server.main.id",
        rules=rules,
    )


def _login_decision(
    posture: ServerPosture,
    source: ipaddress.IPv4Address,
    azure_allocated: bool,
) -> LoginDecision:
    """Apply the firewall decision to the API body azurerm 4.73.0 would PUT.

    Public access Disabled means there is no public endpoint, so the TCP
    connection is refused before a rule is consulted. Otherwise a client is
    admitted only when a rule's inclusive start/end range contains the source,
    or when both addresses are 0.0.0.0 and the source is an address Azure
    allocated. Password login is reachable only after that admission and only
    when password authentication is Enabled.
    """

    if posture.public_network_access != "Enabled":
        return LoginDecision(
            False,
            False,
            f"{posture.source}: publicNetworkAccess={posture.public_network_access}",
        )

    matched: list[str] = []
    for rule in posture.rules:
        body = _firewall_put_body(rule)
        if rule.server_id != posture.database_server_id:
            continue
        if _rule_admits(body, rule, source, azure_allocated):
            matched.append(
                f"{rule.name} {body['properties']['startIpAddress']}..{body['properties']['endIpAddress']}"
            )

    tcp_accepted = bool(matched)
    password_login_reachable = tcp_accepted and posture.password_auth == "Enabled"
    reason = (
        f"{posture.source}: server {posture.server_name} database {posture.database_name} "
        f"port {POSTGRES_PORT} publicNetworkAccess={posture.public_network_access} "
        f"passwordAuth={posture.password_auth} source {source} "
        f"azure_allocated={azure_allocated} admitted_by={matched or 'none'}"
    )
    return LoginDecision(tcp_accepted, password_login_reachable, reason)


def _rule_admits(
    body: dict[str, dict[str, str]],
    rule: FirewallRule,
    source: ipaddress.IPv4Address,
    azure_allocated: bool,
) -> bool:
    start_text = body["properties"]["startIpAddress"]
    end_text = body["properties"]["endIpAddress"]
    if start_text == "0.0.0.0" and end_text == "0.0.0.0":
        return azure_allocated
    if rule.start.kind == "literal" and rule.end.kind == "literal":
        assert rule.start.ip is not None and rule.end.ip is not None
        return rule.start.ip <= source <= rule.end.ip
    if (
        rule.start.kind == "scheduler_egress"
        and rule.end.kind == "scheduler_egress"
        and rule.start.text == rule.end.text
        and rule.bound_to_scheduler_egress
    ):
        return False
    return True


def _firewall_put_body(rule: FirewallRule) -> dict[str, dict[str, str]]:
    """JSON object encoding/json writes for firewallrules.FirewallRule.

    azurerm 4.73.0 sets StartIPAddress and EndIPAddress from the resource, and
    go-azure-sdk v0.20260417.1195006 tags those fields startIpAddress and
    endIpAddress under properties. A scheduler-egress reference is one IPv4
    chosen for the container app, not the foreign virtual machine.
    """

    return {
        "properties": {
            "startIpAddress": _wire_address(rule.start),
            "endIpAddress": _wire_address(rule.end),
        }
    }


def _wire_address(endpoint: Endpoint) -> str:
    if endpoint.kind == "literal":
        assert endpoint.ip is not None
        return str(endpoint.ip)
    if endpoint.kind == "scheduler_egress":
        return "scheduler-egress"
    return endpoint.text


def _provider_public_network_access(enabled: bool) -> str:
    # servers.ServerPublicNetworkAccessStateEnabled / Disabled in the provider.
    return "Enabled" if enabled else "Disabled"


def _provider_password_auth(enabled: bool) -> str:
    # servers.PasswordBasedAuthEnabled / Disabled. The schema default is true.
    return "Enabled" if enabled else "Disabled"


def _firewall_rules(source: str) -> list[FirewallRule]:
    rules: list[FirewallRule] = []
    for name, block in _resources(
        source, "azurerm_postgresql_flexible_server_firewall_rule"
    ):
        attrs = _top_level_attributes(block)
        rules.append(
            FirewallRule(
                name=_resolve_string(source, attrs["name"]),
                server_id=attrs["server_id"],
                start=_endpoint(source, attrs["start_ip_address"], block),
                end=_endpoint(source, attrs["end_ip_address"], block),
                bound_to_scheduler_egress=(
                    "one(azurerm_container_app.scheduler.outbound_ip_addresses)"
                    in block
                ),
            )
        )
    return rules


def _endpoint(source: str, expression: str, rule_block: str) -> Endpoint:
    if expression.startswith('"') and expression.endswith('"'):
        return _literal(expression[1:-1])
    if expression.startswith("var.") and _variable_is_one_ipv4(
        source, expression.removeprefix("var.")
    ):
        if (
            "one(azurerm_container_app.scheduler.outbound_ip_addresses)" in rule_block
            and (f"== {expression}" in rule_block or f"=={expression}" in rule_block)
        ):
            return Endpoint("scheduler_egress", expression)
    return Endpoint("unresolved", expression)


def _literal(text: str) -> Endpoint:
    return Endpoint("literal", text, ipaddress.IPv4Address(text))


def _variable_is_one_ipv4(source: str, name: str) -> bool:
    block = _variable(source, name)
    if block is None:
        return False
    attrs = _top_level_attributes(block)
    if "default" in attrs:
        return False
    return "cidrhost(" in block and "/32" in block


def _server_name(source: str) -> str:
    server = _top_level_attributes(
        _resource(source, "azurerm_postgresql_flexible_server", "main")
    )
    group = _top_level_attributes(_resource(source, "azurerm_resource_group", "main"))
    if server["name"] != '"${local.base_name}-postgres"':
        raise AssertionError(f"unexpected server name expression: {server['name']}")
    if _local(source, "base_name") != "azurerm_resource_group.main.name":
        raise AssertionError("base_name is not the production resource group name")
    return f"{_resolve_string(source, group['name'])}-postgres"


def _resolve_string(source: str, expression: str) -> str:
    if expression.startswith('"') and expression.endswith('"'):
        return expression[1:-1]
    if expression.startswith("local."):
        return _resolve_string(
            source, _local(source, expression.removeprefix("local."))
        )
    raise AssertionError(f"unsupported string expression: {expression}")


def _local(source: str, name: str) -> str:
    for block in _blocks(source, "locals"):
        attrs = _top_level_attributes(block)
        if name in attrs:
            return attrs[name]
    raise AssertionError(f"local {name} was not found")


def _resource(source: str, resource_type: str, name: str) -> str:
    found = [
        block
        for found_name, block in _resources(source, resource_type)
        if found_name == name
    ]
    if len(found) != 1:
        raise AssertionError(f"{resource_type}.{name} count is {len(found)}")
    return found[0]


def _resources(source: str, resource_type: str) -> list[tuple[str, str]]:
    needle = f'resource "{resource_type}" "'
    found: list[tuple[str, str]] = []
    start = 0
    while True:
        index = source.find(needle, start)
        if index < 0:
            return found
        name_start = index + len(needle)
        name_end = source.index('"', name_start)
        found.append(
            (
                source[name_start:name_end],
                _balanced(source, source.index("{", name_end)),
            )
        )
        start = name_end


def _variable(source: str, name: str) -> str | None:
    needle = f'variable "{name}"'
    for text in (
        source,
        (ROOT / "infra/variables.tf").read_text(),
        (ROOT / "infra-staging/variables.tf").read_text(),
    ):
        index = text.find(needle)
        if index >= 0:
            return _balanced(text, text.index("{", index))
    return None


def _blocks(source: str, keyword: str) -> list[str]:
    found: list[str] = []
    start = 0
    token = f"{keyword} "
    while True:
        index = source.find(token, start)
        if index < 0:
            return found
        brace = source.find("{", index)
        if brace < 0:
            return found
        found.append(_balanced(source, brace))
        start = brace + 1


def _nested_block(block: str, name: str) -> str | None:
    token = f"{name} "
    index = block.find(token)
    if index < 0:
        token = f"{name}{{"
        index = block.find(token)
        if index < 0:
            return None
    brace = block.find("{", index)
    return _balanced(block, brace)


def _balanced(source: str, opening: int) -> str:
    depth = 0
    in_string = False
    escaped = False
    for index in range(opening, len(source)):
        char = source[index]
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
        elif char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return source[opening : index + 1]
    raise AssertionError("unterminated block")


def _code_and_brace_delta(line: str) -> tuple[str, int]:
    """Drop comments, and ignore braces and comment marks that sit inside strings."""

    code: list[str] = []
    delta = 0
    in_string = False
    index = 0
    while index < len(line):
        char = line[index]
        if in_string:
            code.append(char)
            if char == "\\" and index + 1 < len(line):
                code.append(line[index + 1])
                index += 2
                continue
            if char == '"':
                in_string = False
            index += 1
            continue
        if char == '"':
            in_string = True
            code.append(char)
        elif char == "#" or (
            char == "/" and index + 1 < len(line) and line[index + 1] == "/"
        ):
            break
        elif char == "{":
            delta += 1
            code.append(char)
        elif char == "}":
            delta -= 1
            code.append(char)
        else:
            code.append(char)
        index += 1
    return "".join(code), delta


def _top_level_attributes(block: str) -> dict[str, str]:
    attrs: dict[str, str] = {}
    depth = 0
    for line in block.splitlines():
        code, delta = _code_and_brace_delta(line)
        if depth == 1 and "{" not in re.sub(r'"(?:\\.|[^"\\])*"', '""', code):
            match = re.match(r"\s*([A-Za-z0-9_]+)\s*=\s*(.+?)\s*$", code)
            if match:
                attrs[match.group(1)] = match.group(2).strip()
        depth += delta
    return attrs
