"""Declarative config for vpcctl: read vpcctl.yaml, check it, and work out the steps that make the host match it.

This module never changes the host. It returns a list of steps; vpc.py runs them with the same functions
the CLI commands use. Steps for things that already exist are left out, so `apply` can be re-run safely.

Config format (see vpcctl.yaml):

    interface: eth0                       # optional: host interface for internet access (default: detected)
    vpcs:
      <vpc>:
        cidr: 10.1.0.0/16
        interface: eth0                   # optional, overrides the top-level one
        subnets:
          <subnet>:
            cidr: 10.1.1.0/24
            type: public                  # public | private (default private)
            ip: 10.1.1.10/24              # optional (default: 10th address, or 2nd in very small subnets)
            gateway: 10.1.1.1/24          # optional (default: 1st address)
            webservers: [8080]            # optional: ports to run the test web server on
    peerings:
      - vpcs: [vpc1, vpc2]
        allow:                            # optional per VPC: subnet names or CIDRs (default: the whole VPC)
          vpc1: [public]
          vpc2: [public]
    policies:                             # security group policy files (same JSON format as apply-policy)
      - policies/web_subnet.json
"""

import os
import json
import ipaddress

from vpc_lib import (
    validate_vpc_config,
    SUBNET_NAME_PATTERN,
    listening_tcp_ports,
)

TOP_LEVEL_KEYS = {"interface", "vpcs", "peerings", "policies"}
VPC_KEYS = {"cidr", "interface", "subnets"}
SUBNET_KEYS = {"cidr", "type", "ip", "gateway", "webservers"}
PEERING_KEYS = {"vpcs", "allow"}


# ── loading ──────────────────────────────────────────────────────────────────────────────────────

def load_config_file(path):
    """Parse a .yaml/.yml or .json file. Returns (data, errors)."""
    if not os.path.isfile(path):
        return None, [f"Config file {path} not found."]
    with open(path) as f:
        text = f.read()
    if path.endswith(".json"):
        try:
            return json.loads(text), []
        except json.JSONDecodeError as error:
            return None, [f"{path} is not valid JSON: {error}"]
    try:
        import yaml
    except ImportError:
        return None, ["Reading YAML needs PyYAML: apt-get install -y python3-yaml (or use a .json config with the same layout)."]
    try:
        return yaml.safe_load(text), []
    except yaml.YAMLError as error:
        return None, [f"{path} is not valid YAML: {error}"]


# ── checking and filling in defaults ─────────────────────────────────────────────────────────────

def _network(value, label, errors):
    """A strict IPv4 network, or None (with an error added)."""
    try:
        net = ipaddress.ip_network(str(value), strict=True)
    except ValueError:
        errors.append(f"{label}: {value!r} is not a valid network CIDR (use the network address, e.g. 10.1.1.0/24)")
        return None
    if net.version != 4:
        errors.append(f"{label}: {value} is not an IPv4 CIDR")
        return None
    return net


def _unknown_keys(data, allowed, label, errors):
    for key in sorted(set(data) - allowed):
        errors.append(f"{label}: unknown setting {key!r} (allowed: {', '.join(sorted(allowed))})")


def default_gateway(net):
    return f"{net.network_address + 1}/{net.prefixlen}"


def default_ip(net):
    offset = 10 if net.num_addresses >= 12 else 2      # .10 like the manual commands; small subnets use .2
    return f"{net.network_address + offset}/{net.prefixlen}"


def _check_host_address(value, label, net, errors):
    try:
        interface = ipaddress.ip_interface(str(value))
    except ValueError:
        errors.append(f"{label}: {value!r} is not a valid IP with prefix (e.g. 10.1.1.10/24)")
        return None
    if "/" not in str(value) or interface.network.prefixlen != net.prefixlen:
        errors.append(f"{label}: {value} must carry the subnet's prefix /{net.prefixlen}")
    if interface.ip not in net:
        errors.append(f"{label}: {value} is not inside subnet {net}")
    elif interface.ip in (net.network_address, net.broadcast_address):
        errors.append(f"{label}: {value} is the subnet's network or broadcast address")
    return interface.ip


def _normalize_subnet(vpc_name, vpc_net, subnet_name, data, errors):
    label = f"vpcs.{vpc_name}.subnets.{subnet_name}"
    if not isinstance(data, dict):
        errors.append(f"{label}: must be a mapping with at least 'cidr'")
        return None
    _unknown_keys(data, SUBNET_KEYS, label, errors)
    if not SUBNET_NAME_PATTERN.fullmatch(str(subnet_name)):
        errors.append(f"{label}: subnet name must be 1-40 letters, digits or '-'")
    if "cidr" not in data:
        errors.append(f"{label}: 'cidr' is required")
        return None
    net = _network(data["cidr"], f"{label}.cidr", errors)
    if net is None:
        return None
    if vpc_net and not net.subnet_of(vpc_net):
        errors.append(f"{label}: {net} is not inside VPC {vpc_name} ({vpc_net})")
    if net.prefixlen > 30:
        errors.append(f"{label}: {net} is too small (needs at least /30: a gateway and a host)")
        return None

    subnet_type = data.get("type", "private")
    if subnet_type not in ("public", "private"):
        errors.append(f"{label}.type: must be public or private, not {subnet_type!r}")

    ip = str(data.get("ip", default_ip(net)))
    gateway = str(data.get("gateway", default_gateway(net)))
    ip_addr = _check_host_address(ip, f"{label}.ip", net, errors)
    gw_addr = _check_host_address(gateway, f"{label}.gateway", net, errors)
    if ip_addr is not None and ip_addr == gw_addr:
        errors.append(f"{label}: ip and gateway must be different addresses")

    ports = data.get("webservers", [])
    ports = [ports] if not isinstance(ports, list) else ports
    for port in ports:
        if not isinstance(port, int) or isinstance(port, bool) or not 1 <= port <= 65535:
            errors.append(f"{label}.webservers: {port!r} is not a port between 1 and 65535")

    return {
        "cidr": str(net),
        "type": subnet_type,
        "ip": ip,
        "gateway": gateway,
        "ip_given": "ip" in data,
        "gateway_given": "gateway" in data,
        "webservers": sorted(set(p for p in ports if isinstance(p, int))),
    }


def _resolve_allowed(vpc_name, vpc, entries, label, errors):
    """Subnet names or CIDRs inside the VPC -> list of CIDRs."""
    if not isinstance(entries, list) or not entries:
        errors.append(f"{label}: must be a non-empty list of subnet names or CIDRs")
        return []
    vpc_net = ipaddress.ip_network(vpc["cidr"])
    cidrs = []
    for entry in entries:
        entry = str(entry)
        if entry in vpc["subnets"]:
            cidrs.append(vpc["subnets"][entry]["cidr"])
            continue
        try:
            net = ipaddress.ip_network(entry, strict=True)
        except ValueError:
            errors.append(f"{label}: {entry!r} is neither a subnet of {vpc_name} ({', '.join(vpc['subnets']) or 'none'}) nor a network CIDR")
            continue
        if net:
            if net.subnet_of(vpc_net):
                cidrs.append(str(net))
            else:
                errors.append(f"{label}: {net} is not inside VPC {vpc_name} ({vpc['cidr']})")
    return cidrs


def normalize_config(data, base_dir="."):
    """Check the whole config and fill in defaults. Returns (config, errors); config is None if there are errors."""
    errors = []
    if not isinstance(data, dict):
        return None, ["The config must be a mapping with a 'vpcs' section."]
    _unknown_keys(data, TOP_LEVEL_KEYS, "config", errors)

    vpcs_data = data.get("vpcs")
    if not isinstance(vpcs_data, dict) or not vpcs_data:
        return None, errors + ["'vpcs' is required and must map VPC names to their settings."]

    default_interface = data.get("interface")
    vpcs = {}
    for vpc_name, vpc_data in vpcs_data.items():
        vpc_name = str(vpc_name)
        label = f"vpcs.{vpc_name}"
        if not isinstance(vpc_data, dict) or "cidr" not in vpc_data:
            errors.append(f"{label}: must be a mapping with at least 'cidr'")
            continue
        _unknown_keys(vpc_data, VPC_KEYS, label, errors)
        errors.extend(f"{label}: {e}" for e in validate_vpc_config(vpc_name, str(vpc_data["cidr"])))
        try:
            vpc_net = ipaddress.ip_network(str(vpc_data["cidr"]), strict=True)
        except ValueError:
            vpc_net = None

        subnets = {}
        subnets_data = vpc_data.get("subnets") or {}
        if not isinstance(subnets_data, dict):
            errors.append(f"{label}.subnets: must map subnet names to their settings")
            subnets_data = {}
        for subnet_name, subnet_data in subnets_data.items():
            subnet = _normalize_subnet(vpc_name, vpc_net, str(subnet_name), subnet_data, errors)
            if subnet is None:
                continue
            for other_name, other in subnets.items():
                if ipaddress.ip_network(subnet["cidr"]).overlaps(ipaddress.ip_network(other["cidr"])):
                    errors.append(f"{label}.subnets.{subnet_name}: {subnet['cidr']} overlaps subnet {other_name} ({other['cidr']})")
            subnets[str(subnet_name)] = subnet

        vpcs[vpc_name] = {
            "cidr": str(vpc_net) if vpc_net else str(vpc_data["cidr"]),
            "interface": vpc_data.get("interface", default_interface),
            "subnets": subnets,
        }

    names = list(vpcs)
    for i, a in enumerate(names):
        for b in names[i + 1:]:
            try:
                if ipaddress.ip_network(vpcs[a]["cidr"]).overlaps(ipaddress.ip_network(vpcs[b]["cidr"])):
                    errors.append(f"VPCs {a} ({vpcs[a]['cidr']}) and {b} ({vpcs[b]['cidr']}) overlap. VPCs must not overlap.")
            except ValueError:
                pass   # already reported

    peerings, seen_pairs = [], set()
    for i, peering in enumerate(data.get("peerings") or [], start=1):
        label = f"peerings[{i}]"
        if not isinstance(peering, dict):
            errors.append(f"{label}: must be a mapping with 'vpcs'")
            continue
        _unknown_keys(peering, PEERING_KEYS, label, errors)
        pair = peering.get("vpcs")
        if not isinstance(pair, list) or len(pair) != 2:
            errors.append(f"{label}.vpcs: must list exactly two VPC names")
            continue
        a, b = str(pair[0]), str(pair[1])
        if a == b:
            errors.append(f"{label}: a VPC cannot be peered with itself")
            continue
        missing = [n for n in (a, b) if n not in vpcs]
        if missing:
            errors.append(f"{label}: VPC {', '.join(missing)} is not defined under 'vpcs'")
            continue
        if frozenset((a, b)) in seen_pairs:
            errors.append(f"{label}: {a} and {b} are already peered earlier in the file")
            continue
        seen_pairs.add(frozenset((a, b)))
        allow = peering.get("allow") or {}
        if not isinstance(allow, dict):
            errors.append(f"{label}.allow: must map VPC names to subnet names or CIDRs")
            continue
        for key in allow:
            if str(key) not in (a, b):
                errors.append(f"{label}.allow: {key} is not one of the peered VPCs ({a}, {b})")
        allowed = {
            name: (_resolve_allowed(name, vpcs[name], allow[name], f"{label}.allow.{name}", errors)
                   if name in allow else [vpcs[name]["cidr"]])
            for name in (a, b)
        }
        peerings.append({"vpcs": [a, b], "allowed": allowed})

    subnet_cidrs = {s["cidr"] for v in vpcs.values() for s in v["subnets"].values()}
    policies, seen_policy_subnets = [], set()
    for i, policy_path in enumerate(data.get("policies") or [], start=1):
        label = f"policies[{i}]"
        full_path = os.path.normpath(os.path.join(base_dir, str(policy_path)))
        try:
            with open(full_path) as f:
                policy_data = json.load(f)
        except FileNotFoundError:
            errors.append(f"{label}: policy file {full_path} not found")
            continue
        except json.JSONDecodeError as error:
            errors.append(f"{label}: {full_path} is not valid JSON: {error}")
            continue
        entries = policy_data if isinstance(policy_data, list) else [policy_data]
        for entry in entries:
            subnet = entry.get("subnet") if isinstance(entry, dict) else None
            if subnet not in subnet_cidrs:
                errors.append(f"{label}: {full_path} targets {subnet!r}, which is not the CIDR of a subnet in this config")
            elif subnet in seen_policy_subnets:
                errors.append(f"{label}: subnet {subnet} already has a policy from another file")
            seen_policy_subnets.add(subnet)
        policies.append({"path": full_path, "policies": entries})

    if errors:
        return None, errors
    return {"vpcs": vpcs, "peerings": peerings, "policies": policies}, []


def check_against_state(config, state):
    """Things in the config that conflict with what already exists (phase 2 only creates and updates).
    Also adopts the IP/gateway of an existing subnet when the config left them out."""
    errors = []
    existing_vpcs = state.get("vpcs", {})
    for vpc_name, vpc in config["vpcs"].items():
        net = ipaddress.ip_network(vpc["cidr"])
        for other_name, other in existing_vpcs.items():
            if other_name != vpc_name and net.overlaps(ipaddress.ip_network(other["cidr"], strict=False)):
                errors.append(f"VPC {vpc_name} ({vpc['cidr']}) overlaps existing VPC {other_name} ({other['cidr']}), which is not in this config.")
        current = existing_vpcs.get(vpc_name)
        if current is None:
            continue
        if current["cidr"] != vpc["cidr"]:
            errors.append(f"VPC {vpc_name} already exists with CIDR {current['cidr']} (config says {vpc['cidr']}) — delete it first to change it.")
            continue
        if vpc["interface"] and current.get("interface") and current["interface"] != vpc["interface"]:
            errors.append(f"VPC {vpc_name} already uses interface {current['interface']} (config says {vpc['interface']}) — delete it first to change it.")
        for subnet_name, subnet in vpc["subnets"].items():
            have = current["subnets"].get(subnet_name)
            if have is None:
                for other_name, other in current["subnets"].items():
                    if ipaddress.ip_network(subnet["cidr"]).overlaps(ipaddress.ip_network(other["cidr"])):
                        errors.append(f"Subnet {vpc_name}/{subnet_name} ({subnet['cidr']}) overlaps existing subnet {other_name} ({other['cidr']}).")
                continue
            if have["cidr"] == subnet["cidr"]:
                if not subnet["ip_given"]:
                    subnet["ip"] = have["ip"]
                if not subnet["gateway_given"]:
                    subnet["gateway"] = have["gateway"]
            if (have["cidr"], have["ip"], have["gateway"]) != (subnet["cidr"], subnet["ip"], subnet["gateway"]):
                errors.append(f"Subnet {vpc_name}/{subnet_name} already exists as {have['cidr']}, IP {have['ip']}, gateway {have['gateway']} "
                              f"(config: {subnet['cidr']}, IP {subnet['ip']}, gateway {subnet['gateway']}) — delete it first to change it.")

    for peering in config["peerings"]:
        a, b = peering["vpcs"]
        current = next((p for p in state.get("peerings", []) if set(p["vpcs"]) == {a, b}), None)
        if current and not _same_allowed(current["allowed"], peering["allowed"]):
            errors.append(f"VPCs {a} and {b} are already peered with {current['allowed']} — run unpeer-vpc first to change it.")
    return errors


def _same_allowed(x, y):
    return {k: sorted(v) for k, v in x.items()} == {k: sorted(v) for k, v in y.items()}


def load_config(path, state):
    """Read, check and fill in a config file. Returns (config, errors)."""
    data, errors = load_config_file(path)
    if errors:
        return None, errors
    config, errors = normalize_config(data, base_dir=os.path.dirname(os.path.abspath(path)))
    if errors:
        return None, errors
    errors = check_against_state(config, state)
    return (None, errors) if errors else (config, [])


# ── planning ─────────────────────────────────────────────────────────────────────────────────────

def plan(config, state, listening_ports=listening_tcp_ports):
    """Ordered steps (kind, args, description) that make the host match the config.
    Order: VPCs, subnets, public/private, peerings, web servers, security groups."""
    existing = state.get("vpcs", {})
    steps = {"vpc": [], "subnet": [], "type": [], "peer": [], "web": [], "policy": []}

    for vpc_name, vpc in config["vpcs"].items():
        current = existing.get(vpc_name)
        if current is None:
            steps["vpc"].append(("create_vpc", (vpc_name, vpc["cidr"], vpc["interface"]), f"create VPC {vpc_name} ({vpc['cidr']})"))
        for subnet_name, subnet in vpc["subnets"].items():
            have = current["subnets"].get(subnet_name) if current else None
            where = f"{vpc_name}/{subnet_name}"
            if have is None:
                steps["subnet"].append(("create_subnet", (vpc_name, subnet_name, subnet["cidr"], subnet["ip"], subnet["gateway"]),
                                        f"create subnet {where} ({subnet['cidr']}, host {subnet['ip']})"))
            current_type = have["type"] if have else "private"   # new subnets start private
            if subnet["type"] != current_type:
                kind = "enable_public" if subnet["type"] == "public" else "enable_private"
                steps["type"].append((kind, (subnet["cidr"],), f"make {where} {subnet['type']}"))
            running = listening_ports(have["namespace"]) if have else set()
            for port in subnet["webservers"]:
                if port not in running:
                    steps["web"].append(("deploy_webserver", (vpc_name, subnet_name, port), f"start web server in {where} on port {port}"))

    for peering in config["peerings"]:
        a, b = peering["vpcs"]
        if not any(set(p["vpcs"]) == {a, b} for p in state.get("peerings", [])):
            allowed = peering["allowed"]
            steps["peer"].append(("peer", (a, b, allowed[a], allowed[b]),
                                  f"peer {a} <-> {b} ({', '.join(allowed[a])} <-> {', '.join(allowed[b])})"))

    current_groups = {s["cidr"]: s.get("security_group") for v in existing.values() for s in v["subnets"].values()}
    for policy_file in config["policies"]:
        wanted = {p["subnet"]: {"default": p.get("default", "allow"), "ingress": p.get("ingress")} for p in policy_file["policies"]}
        if any(current_groups.get(cidr) != group for cidr, group in wanted.items()):
            steps["policy"].append(("apply_policy", (policy_file["path"],),
                                    f"apply security groups from {os.path.relpath(policy_file['path'])} to {', '.join(wanted)}"))

    return [step for group in ("vpc", "subnet", "type", "peer", "web", "policy") for step in steps[group]]
