#!/usr/bin/env python3

import sys
import subprocess
import argparse
import ipaddress
from colors import GREEN, RED, YELLOW, CYAN, BOLD, RESET, WHITE, MAGENTA, BLUE
import vpc_config


from vpc_lib import (
    create_bridge,
    pin_bridge_mac,
    add_cidr_to_bridge,
    bring_bridge_up,
    create_namespace,
    create_veth_pair,
    connect_veth_to_bridge,
    bring_veth_peer_connected_to_bridge_up,
    connect_veth_peer_to_namespace,
    bring_veth_peer_ns_up,
    assign_ip_to_veth_peer_ns,
    configure_default_route,
    add_default_route_to_bridge,
    allow_intra_bridge_forwarding,
    isolate_vpc,
    test_vpc_isolation,
    configure_ip_masquerading,
    enable_forwarding_between_bridge_and_external_interface,
    disable_ip_masquerading,
    allow_subnet_internet,
    block_subnet_internet,
    enable_ip_forwarding,
    load_policy_file,
    apply_security_group,
    remove_security_group,
    set_subnet_security_group,
    test_port_access,
    print_vpc_list,
    print_vpc_details,
    block_host_access,
    allow_host_access,
    test_connectivity_between_subnets,
    test_public_subnet_connectivity,
    test_private_subnet_connectivity,
    deploy_webserver,
    create_vpcs_veth_peer,
    attach_veth_to_bridges,
    add_static_routes,
    enable_forwarding_between_bridges,
    remove_static_routes,
    remove_peering_rules,
    peering_veth_names,
    get_peering,
    list_peerings_for_vpc,
    add_peering_to_state,
    remove_peering_from_state,
    setup_logging,
    add_vpc_to_state,
    add_subnet_to_state,
    get_vpc_from_state,
    find_overlapping_vpc,
    set_subnet_type,
    find_subnet_by_cidr,
    remove_vpc_from_state,
    remove_subnet_from_state,
    load_state,
    subnet_veth_names,
    validate_vpc_config,
    validate_subnet_config,
    identify_host_internet_facing_interface,
    remove_vpc_iptables_rules,
    purge_leftover_iptables_rules,
    namespace_exists,
    list_vpc_namespaces,
    list_vpcctl_bridges,
    list_peering_veths,
    link_exists,
    delete_namespace,
    delete_link,
    remove_gateway_from_bridge,
    delete_bridge,
    get_bridge_cidr,
)

def _print_errors(errors):
    for error in errors:
        print(f"{RED}{error}{RESET}")
    return False   # so `return _print_errors(...)` reports failure

def create_vpc(name, cidr, interface=None):
    print(f"\n{BOLD}{WHITE}── Creating VPC: {name} ({cidr}) ──{RESET}")
    errors = validate_vpc_config(name, cidr)
    if errors:
        return _print_errors(errors)
    existing = get_vpc_from_state(name)
    if existing and existing["cidr"] != cidr:
        return _print_errors([f"VPC {name} already exists with CIDR {existing['cidr']} — delete it first to change it."])
    if existing and interface and existing.get("interface") and existing["interface"] != interface:
        return _print_errors([f"VPC {name} already uses interface {existing['interface']} — delete it first to change it."])
    overlapping = find_overlapping_vpc(name, cidr)
    if overlapping:
        return _print_errors([f"CIDR {cidr} overlaps VPC {overlapping} ({get_vpc_from_state(overlapping)['cidr']}). VPCs must not overlap."])
    if interface and not link_exists(interface):
        return _print_errors([f"Interface {interface} does not exist on this host (see: ip -br link)."])
    if not interface:
        interface = (existing or {}).get("interface") or identify_host_internet_facing_interface()

    enable_ip_forwarding()
    if not create_bridge(name):
        return _print_errors([f"VPC {name} was not created."])
    pin_bridge_mac(name)
    add_vpc_to_state(name, cidr, interface)
    add_cidr_to_bridge(name, cidr)
    bring_bridge_up(name)
    allow_intra_bridge_forwarding(name)
    isolate_vpc(name, cidr)
    enable_forwarding_between_bridge_and_external_interface(name)
    print(f"{BOLD}{MAGENTA}── VPC {name} ready (internet via {interface or 'none'}) ──{RESET}\n")
    return True

def create_subnet(vpc_name, subnet_name, cidr, first_usable_ip, gateway_cidr):
    print(f"\n── Creating subnet: {subnet_name} ({cidr}) in VPC {vpc_name} ──")
    errors = validate_subnet_config(vpc_name, subnet_name, cidr, first_usable_ip, gateway_cidr)
    if errors:
        return _print_errors(errors)

    steps = [
        lambda: create_namespace(vpc_name, subnet_name, cidr),
        lambda: create_veth_pair(vpc_name, subnet_name),
        lambda: connect_veth_to_bridge(vpc_name, subnet_name),
        lambda: bring_veth_peer_connected_to_bridge_up(vpc_name, subnet_name),
        lambda: connect_veth_peer_to_namespace(vpc_name, subnet_name),
        lambda: bring_veth_peer_ns_up(vpc_name, subnet_name),
        lambda: assign_ip_to_veth_peer_ns(vpc_name, subnet_name, first_usable_ip),
        lambda: add_default_route_to_bridge(vpc_name, gateway_cidr),
        lambda: configure_default_route(vpc_name, subnet_name, gateway_cidr),
    ]
    for step in steps:
        if not step():
            # nothing is recorded, so a half-built subnet never looks finished; delete cleans up what was made
            return _print_errors([f"Subnet {subnet_name} was not created. Clean up any partial resources with: delete --vpc {vpc_name} --subnet {subnet_name}"])

    add_subnet_to_state(vpc_name, subnet_name, cidr, first_usable_ip, gateway_cidr)
    # new subnets are private: the host cannot open connections into them until enable-public-subnet
    # (re-running create-subnet on a subnet that was made public leaves it public)
    if get_vpc_from_state(vpc_name)["subnets"][subnet_name]["type"] == "private":
        block_host_access(cidr)
    print(f"── Subnet {vpc_name}_ns_{subnet_name} ready ──\n")
    return True

def delete_subnet(vpc_name, subnet_name):
    print(f"\n{BOLD}{WHITE}── Deleting subnet: {subnet_name} in VPC {vpc_name} ──{RESET}")
    vpc = get_vpc_from_state(vpc_name)
    subnet = vpc["subnets"].get(subnet_name) if vpc else None

    # fall back to the naming convention if the subnet was created before state tracking
    ns_name = subnet["namespace"] if subnet else f"{vpc_name}_ns_{subnet_name}"
    veth_br = subnet["veth_br"] if subnet else subnet_veth_names(vpc_name, subnet_name)[0]

    if subnet is None and not namespace_exists(ns_name):
        print(f"{YELLOW}Subnet {subnet_name} does not exist in VPC {vpc_name} — nothing to delete.{RESET}")
        return

    if subnet:
        remove_vpc_iptables_rules(vpc_name, only_cidr=subnet["cidr"])
        purge_leftover_iptables_rules(cidr=subnet["cidr"])
    delete_namespace(ns_name)
    delete_link(veth_br)
    if subnet:
        remove_gateway_from_bridge(vpc_name, subnet["gateway"])
        remove_subnet_from_state(vpc_name, subnet_name)
    print(f"{BOLD}{MAGENTA}── Subnet {subnet_name} deleted ──{RESET}\n")

def delete_vpc(vpc_name):
    print(f"\n{BOLD}{WHITE}── Deleting VPC: {vpc_name} ──{RESET}")
    vpc = get_vpc_from_state(vpc_name)
    if vpc is None and not link_exists(f"br_{vpc_name}") and not list_vpc_namespaces(vpc_name):
        print(f"{YELLOW}VPC {vpc_name} does not exist — nothing to delete.{RESET}")
        return

    # 0. peerings with other VPCs (rules, routes, peering veth)
    for peering in list_peerings_for_vpc(vpc_name):
        vpc_unpeering(*peering["vpcs"])

    # 1. subnets recorded in state (namespaces, web servers, veths, NAT rules, gateway IPs)
    for subnet_name in list(vpc["subnets"]) if vpc else []:
        delete_subnet(vpc_name, subnet_name)

    # 2. leftover namespaces that follow the naming convention but are not in state
    for ns_name in list_vpc_namespaces(vpc_name):
        delete_namespace(ns_name)

    # 3. VPC-level iptables rules (recorded ones, then any unrecorded leftovers)
    vpc_cidr = vpc["cidr"] if vpc else get_bridge_cidr(vpc_name)
    remove_vpc_iptables_rules(vpc_name)
    purge_leftover_iptables_rules(bridge_name=f"br_{vpc_name}", cidr=vpc_cidr)

    # 4. the bridge itself (takes its IPs and routes with it)
    delete_bridge(vpc_name)

    if vpc:
        remove_vpc_from_state(vpc_name)
    print(f"{BOLD}{MAGENTA}── VPC {vpc_name} deleted ──{RESET}\n")

def delete_all_vpcs():
    print(f"\n{BOLD}{WHITE}── Deleting ALL VPCs ──{RESET}")
    for vpc_name in list(load_state()["vpcs"]):
        delete_vpc(vpc_name)

    # anything vpcctl-named that is not in state (br_<vpc> bridges and <vpc>_ns_<subnet> namespaces)
    for br_name in list_vpcctl_bridges():
        delete_vpc(br_name[len("br_"):])
    result = subprocess.run(["ip", "netns", "list"], capture_output=True, text=True)
    for line in result.stdout.splitlines():
        if line.strip() and "_ns_" in line.split()[0]:
            delete_namespace(line.split()[0])
    for veth in list_peering_veths():
        delete_link(veth)
    print(f"{BOLD}{MAGENTA}── All VPCs deleted ──{RESET}\n")

def test_isolation(from_subnet, target_ip):
    print(f"\n── Testing VPC isolation: {from_subnet} → {target_ip} (expected: blocked) ──")
    test_vpc_isolation(from_subnet, target_ip)
    print(f"── Isolation test completed ──\n")

def test_subnet_connectivity(subnet1, subnet2, test_ip):
    print(f"\n── Testing connectivity between subnets {subnet1} and {subnet2} ──")
    test_connectivity_between_subnets(subnet1, subnet2, test_ip)
    print(f"── Connectivity test between subnets {subnet1} and {subnet2} completed ──\n")

def enable_public_subnet(public_subnet_cidr, subnet_name=None, test_ip=None):
    print(f"\n── Enabling public subnet with CIDR {public_subnet_cidr} ──")
    if find_subnet_by_cidr(public_subnet_cidr)[0] is None:
        print(f"{RED}There is no subnet with CIDR {public_subnet_cidr} — create it first with create-subnet.{RESET}")
        return False
    allow_subnet_internet(public_subnet_cidr)       # forwarding to the internet
    allow_host_access(public_subnet_cidr)           # the host can reach apps in it
    configure_ip_masquerading(public_subnet_cidr)   # NAT behind the host's IP
    set_subnet_type(public_subnet_cidr, "public")
    if subnet_name and test_ip:
        test_public_subnet_connectivity(subnet_name, test_ip)
    print(f"── Public subnet with CIDR {public_subnet_cidr} enabled ──\n")
    return True

def enable_private_subnet(private_subnet_cidr, subnet_name=None, test_ip=None):
    print(f"\n── Enabling private subnet with CIDR {private_subnet_cidr} ──")
    if find_subnet_by_cidr(private_subnet_cidr)[0] is None:
        print(f"{RED}There is no subnet with CIDR {private_subnet_cidr} — create it first with create-subnet.{RESET}")
        return False
    block_subnet_internet(private_subnet_cidr)
    block_host_access(private_subnet_cidr)          # the host cannot open connections into it
    disable_ip_masquerading(private_subnet_cidr)
    set_subnet_type(private_subnet_cidr, "private")
    if subnet_name and test_ip:
        test_private_subnet_connectivity(subnet_name, test_ip)
    print(f"── Private subnet with CIDR {private_subnet_cidr} enabled ──\n")
    return True

def apply_policy(policy_file):
    print(f"\n{BOLD}{WHITE}── Applying security group policy file {policy_file} ──{RESET}")
    policies = load_policy_file(policy_file)   # validates everything first: a bad file changes nothing
    if policies is None:
        return False
    state = load_state()
    all_applied = True
    for policy in policies:
        vpc_name, subnet_name = find_subnet_by_cidr(policy["subnet"])
        ns_name = state["vpcs"][vpc_name]["subnets"][subnet_name]["namespace"]
        print(f"{CYAN}Security group for {subnet_name} ({policy['subnet']}) in VPC {vpc_name}:{RESET}")
        if apply_security_group(ns_name, policy):
            set_subnet_security_group(policy["subnet"], policy)
        else:
            all_applied = False
    print(f"{BOLD}{MAGENTA}── Policy applied to {len(policies)} subnet(s) ──{RESET}\n")
    return all_applied

def remove_policy(cidr):
    print(f"\n{BOLD}{WHITE}── Removing security group from subnet {cidr} ──{RESET}")
    vpc_name, subnet_name = find_subnet_by_cidr(cidr)
    if vpc_name is None:
        print(f"{RED}There is no subnet with CIDR {cidr}.{RESET}")
        return
    remove_security_group(get_vpc_from_state(vpc_name)["subnets"][subnet_name]["namespace"])
    set_subnet_security_group(cidr, None)
    print(f"{BOLD}{MAGENTA}── Done ──{RESET}\n")

def test_port(from_subnet, target_ip, port, expect=None):
    print(f"\n── Testing TCP port {port}: {from_subnet} → {target_ip} ──")
    test_port_access(from_subnet, target_ip, port, expect)
    print(f"── Port test completed ──\n")

def list_vpcs():
    print_vpc_list()

def show_vpcs(vpc_name=None):
    for name in [vpc_name] if vpc_name else list(load_state()["vpcs"]):
        print_vpc_details(name)
    if not vpc_name and not load_state()["vpcs"]:
        print("No VPCs.")

def automating_server_deployment(vpc_name, subnet_name, port):
    deploy_webserver(vpc_name, subnet_name, port)

def _validate_allowed_cidrs(vpc_name, vpc, cidrs):
    """Every allowed CIDR must be a valid network inside the VPC's own range."""
    vpc_net = ipaddress.ip_network(vpc["cidr"], strict=False)
    for cidr in cidrs:
        try:
            net = ipaddress.ip_network(cidr, strict=True)
        except ValueError:
            print(f"{RED}{cidr} is not a valid network CIDR (use the network address, e.g. 10.1.1.0/24).{RESET}")
            return False
        if not net.subnet_of(vpc_net):
            print(f"{RED}{cidr} is not inside VPC {vpc_name} ({vpc['cidr']}).{RESET}")
            return False
    return True

def vpc_peering(vpc1_name, vpc2_name, vpc1_allow=None, vpc2_allow=None):
    print(f"\n{BOLD}{WHITE}── Peering VPC {vpc1_name} <-> {vpc2_name} ──{RESET}")
    vpc1, vpc2 = get_vpc_from_state(vpc1_name), get_vpc_from_state(vpc2_name)
    if vpc1_name == vpc2_name:
        print(f"{RED}A VPC cannot be peered with itself.{RESET}")
        return False
    for name, vpc in ((vpc1_name, vpc1), (vpc2_name, vpc2)):
        if vpc is None:
            print(f"{RED}VPC {name} does not exist. Create it first with create-vpc.{RESET}")
            return False
    if ipaddress.ip_network(vpc1["cidr"], strict=False).overlaps(ipaddress.ip_network(vpc2["cidr"], strict=False)):
        print(f"{RED}VPC CIDRs overlap ({vpc1['cidr']} / {vpc2['cidr']}) — they cannot be peered.{RESET}")
        return False

    # default: the whole VPC range; otherwise only the CIDRs given
    vpc1_cidrs = vpc1_allow or [vpc1["cidr"]]
    vpc2_cidrs = vpc2_allow or [vpc2["cidr"]]
    if not _validate_allowed_cidrs(vpc1_name, vpc1, vpc1_cidrs) or not _validate_allowed_cidrs(vpc2_name, vpc2, vpc2_cidrs):
        return False

    existing = get_peering(vpc1_name, vpc2_name)
    if existing:
        same = {vpc1_name: sorted(vpc1_cidrs), vpc2_name: sorted(vpc2_cidrs)} == {k: sorted(v) for k, v in existing["allowed"].items()}
        if same:
            print(f"{YELLOW}VPCs {vpc1_name} and {vpc2_name} are already peered with these CIDRs.{RESET}")
            return True
        print(f"{YELLOW}VPCs {vpc1_name} and {vpc2_name} are already peered with different CIDRs: {existing['allowed']}. Run unpeer-vpc first to change them.{RESET}")
        return False

    create_vpcs_veth_peer(vpc1_name, vpc2_name)
    attach_veth_to_bridges(vpc1_name, vpc2_name)
    rules = enable_forwarding_between_bridges(vpc1_name, vpc2_name, vpc1_cidrs, vpc2_cidrs)
    routes = add_static_routes(vpc1_name, vpc2_name, vpc1_cidrs, vpc2_cidrs)
    add_peering_to_state({
        "vpcs": [vpc1_name, vpc2_name],
        "veths": list(peering_veth_names(vpc1_name, vpc2_name)),
        "allowed": {vpc1_name: vpc1_cidrs, vpc2_name: vpc2_cidrs},
        "rules": rules,
        "routes": routes,
    })
    print(f"{BOLD}{MAGENTA}── Peering {vpc1_name} <-> {vpc2_name} ready: {', '.join(vpc1_cidrs)} <-> {', '.join(vpc2_cidrs)} ──{RESET}\n")
    return True

def vpc_unpeering(vpc1_name, vpc2_name):
    print(f"\n{BOLD}{WHITE}── Removing peering {vpc1_name} <-> {vpc2_name} ──{RESET}")
    peering = get_peering(vpc1_name, vpc2_name)
    if peering is None:
        print(f"{YELLOW}VPCs {vpc1_name} and {vpc2_name} are not peered — nothing to remove.{RESET}")
        return
    remove_peering_rules(peering["rules"])
    remove_static_routes(peering["routes"])
    delete_link(peering["veths"][0])  # deleting one end of a veth pair deletes both
    remove_peering_from_state(vpc1_name, vpc2_name)
    print(f"{BOLD}{MAGENTA}── Peering {vpc1_name} <-> {vpc2_name} removed ──{RESET}\n")

def apply_config(path, dry_run=False):
    """Make the host match a vpcctl.yaml: create what is missing, skip what already matches.
    Returns True if the host matches the config afterwards (or, with dry_run, if the config is valid)."""
    print(f"\n{BOLD}{WHITE}── {'Planning' if dry_run else 'Applying'} {path} ──{RESET}")
    state = load_state()
    config, errors = vpc_config.load_config(path, state)
    if errors:
        print(f"{RED}{path} has {len(errors)} problem(s) — nothing was changed:{RESET}")
        return _print_errors(f"  - {error}" for error in errors)

    steps = vpc_config.plan(config, state)
    if not steps:
        print(f"{GREEN}Nothing to do — the host already matches {path}.{RESET}\n")
        return True
    print(f"{CYAN}{len(steps)} step(s):{RESET}")
    for number, (_, _, description) in enumerate(steps, start=1):
        print(f"{CYAN}  {number}. {description}{RESET}")
    if dry_run:
        print(f"{YELLOW}Dry run — nothing was changed. Run without --dry-run to apply.{RESET}\n")
        return True

    runners = {
        "create_vpc":       create_vpc,
        "create_subnet":    create_subnet,
        "enable_public":    enable_public_subnet,
        "enable_private":   enable_private_subnet,
        "peer":             vpc_peering,
        "deploy_webserver": deploy_webserver,
        "apply_policy":     apply_policy,
    }
    for number, (kind, args, description) in enumerate(steps, start=1):
        print(f"{BOLD}{CYAN}[{number}/{len(steps)}] {description}{RESET}")
        if not runners[kind](*args):
            print(f"{RED}Stopped at step {number} ({description}). Fix the problem and run apply again — "
                  f"steps that already succeeded are skipped.{RESET}\n")
            return False
    print(f"{BOLD}{MAGENTA}── {path} applied ({len(steps)} step(s)) ──{RESET}\n")
    return True

def main():
    parser = argparse.ArgumentParser(
        prog="vpcctl",
        description="Linux VPC manager — create and manage VPCs and subnets using bridges and network namespaces"
    )
    subparsers = parser.add_subparsers(dest="command", required=True)
 
    # create-vpc
    p_create_vpc = subparsers.add_parser("create-vpc", help="Create a VPC (bridge)")
    p_create_vpc.add_argument("--name", required=True, help="VPC name (e.g. vpc1)")
    p_create_vpc.add_argument("--cidr", required=True, help="VPC CIDR (e.g. 10.0.0.0/16)")
    p_create_vpc.add_argument("--interface", help="Host interface for internet access (INTERNET_INTERFACE); default: detected from the default route")
 
    # create-subnet
    p_create_subnet = subparsers.add_parser("create-subnet", help="Create a subnet inside a VPC")
    p_create_subnet.add_argument("--vpc",            required=True, help="VPC name the subnet belongs to")
    p_create_subnet.add_argument("--name",           required=True, help="Subnet name (e.g. subnet1)")
    p_create_subnet.add_argument("--cidr",           required=True, help="Subnet CIDR (e.g. 10.0.1.0/24)")
    p_create_subnet.add_argument("--first_usable_ip",required=True, help="First usable host IP with prefix (e.g. 10.0.1.10/24)")
    p_create_subnet.add_argument("--gateway_cidr",   required=True, help="Gateway IP with prefix to add to bridge (e.g. 10.0.1.1/24)")

    # test-connectivity
    p_test_connectivity = subparsers.add_parser("test-connectivity", help="Test connectivity between two subnets")
    p_test_connectivity.add_argument("--subnet1", required=True, help="Name of the first subnet (e.g. subnet1)")
    p_test_connectivity.add_argument("--subnet2", required=True, help="Name of the second subnet (e.g. subnet2)")
    p_test_connectivity.add_argument("--test_ip", required=True, help="IP address to test connectivity from the first subnet (e.g. 10.0.1.10)")

    # test-isolation
    p_test_isolation = subparsers.add_parser("test-isolation", help="Check that a subnet can NOT reach a subnet in another VPC")
    p_test_isolation.add_argument("--from_subnet", required=True, help="Namespace to ping from (e.g. vpc1_ns_subnet1)")
    p_test_isolation.add_argument("--target_ip",   required=True, help="IP in another VPC (e.g. 10.2.1.10)")

    # enable public subnet
    p_enable_public = subparsers.add_parser("enable-public-subnet", help="Enable a public subnet by configuring IP masquerading")
    p_enable_public.add_argument("--cidr", required=True, help="CIDR of the public subnet to enable (e.g. 10.0.1.0/24)")
    p_enable_public.add_argument("--subnet", required=False, help="Name of the subnet to test connectivity (e.g. subnet1)")
    p_enable_public.add_argument("--test_ip", required=False, help="IP address to test connectivity from the subnet (e.g. 10.0.1.10)")

    # enable private subnet 
    p_enable_private = subparsers.add_parser("enable-private-subnet", help="Enable a private subnet by disabling IP masquerading")
    p_enable_private.add_argument("--cidr", required=True, help="CIDR of the private subnet to enable (e.g. 10.0.2.0/24)")
    p_enable_private.add_argument("--subnet", required=False, help="Name of the subnet to test connectivity (e.g. subnet1)")
    p_enable_private.add_argument("--test_ip", required=False, help="IP address to test connectivity from the subnet (e.g. 10.0.2.10)")


    #deploy webserver
    p_deploy_webserver = subparsers.add_parser("deploy-webserver", help="Deploy a python or nginx webserver to subnet")
    p_deploy_webserver.add_argument("--vpc_name", required=True, help="VPC the subnet belongs to (e.g. vpc1)")
    p_deploy_webserver.add_argument("--subnet_name", required=True, help="Subnet to run the server in (e.g. subnet1)")
    p_deploy_webserver.add_argument("--port", required=True, type=int, help="TCP port to listen on (e.g. 8080)")


    # list / show
    subparsers.add_parser("list", help="List all VPCs")
    p_show = subparsers.add_parser("show", help="Show everything about a VPC (or all VPCs), checked live")
    p_show.add_argument("--vpc", help="VPC name (default: all VPCs)")

    # apply-policy
    p_apply = subparsers.add_parser("apply-policy", help="Apply security group rules from a JSON policy file")
    p_apply.add_argument("--file", required=True, help="Policy file (one policy object or a list), e.g. policies/web_subnet.json")

    # remove-policy
    p_remove = subparsers.add_parser("remove-policy", help="Remove the security group from a subnet")
    p_remove.add_argument("--cidr", required=True, help="CIDR of the subnet (e.g. 10.1.1.0/24)")

    # test-port
    p_port = subparsers.add_parser("test-port", help="Try a TCP connection from a subnet to an IP:port")
    p_port.add_argument("--from_subnet", required=True, help="Namespace to connect from (e.g. vpc1_ns_subnet2)")
    p_port.add_argument("--target_ip",   required=True, help="IP to connect to (e.g. 10.1.1.10)")
    p_port.add_argument("--port",        required=True, type=int, help="TCP port (e.g. 80)")
    p_port.add_argument("--expect",      choices=["allowed", "blocked"], help="Print ✅/❌ against this expectation")

    # peer-vpc
    p_peer = subparsers.add_parser("peer-vpc", help="Peer two VPCs: only the allowed CIDRs can talk across them")
    p_peer.add_argument("--vpc1",       required=True, help="First VPC name (e.g. vpc1)")
    p_peer.add_argument("--vpc2",       required=True, help="Second VPC name (e.g. vpc2)")
    p_peer.add_argument("--vpc1_allow", nargs="+", help="CIDR(s) in vpc1 allowed to talk to vpc2 (default: whole vpc1 CIDR)")
    p_peer.add_argument("--vpc2_allow", nargs="+", help="CIDR(s) in vpc2 allowed to talk to vpc1 (default: whole vpc2 CIDR)")

    # unpeer-vpc
    p_unpeer = subparsers.add_parser("unpeer-vpc", help="Remove the peering between two VPCs")
    p_unpeer.add_argument("--vpc1", required=True, help="First VPC name")
    p_unpeer.add_argument("--vpc2", required=True, help="Second VPC name")

 
    # apply — build everything described in a config file
    p_apply_cfg = subparsers.add_parser("apply", help="Create the VPCs, subnets, peerings and policies described in a config file")
    p_apply_cfg.add_argument("-f", "--file", default="vpcctl.yaml", help="Config file, YAML or JSON (default: vpcctl.yaml)")
    p_apply_cfg.add_argument("--dry-run", action="store_true", help="Check the file and show the steps without changing anything")

    # delete — a whole VPC, one subnet of a VPC, or everything
    p_delete = subparsers.add_parser("delete", help="Delete a VPC, a subnet, or all VPCs")
    p_delete.add_argument("--vpc",    help="Name of the VPC to delete (also deletes all its subnets)")
    p_delete.add_argument("--subnet", help="Name of the subnet to delete (needs --vpc)")
    p_delete.add_argument("--all",    action="store_true", help="Delete every VPC and any leftover br_* bridges / *_ns_* namespaces")
 
    args = parser.parse_args()
    if args.command == "delete" and not args.all and not args.vpc:
        parser.error("delete needs --vpc NAME, --vpc NAME --subnet NAME, or --all")
    read_only = args.command in ("list", "show") or (args.command == "apply" and args.dry_run)
    if not read_only:   # read-only commands are not logged
        setup_logging(sys.argv[1:])
 
    if args.command == "create-vpc":
        create_vpc(args.name, args.cidr, args.interface)
 
    elif args.command == "create-subnet":
        create_subnet(
            vpc_name=args.vpc,
            subnet_name=args.name,
            cidr=args.cidr,
            first_usable_ip=args.first_usable_ip,
            gateway_cidr=args.gateway_cidr,
        )

    elif args.command == "test-connectivity":
        test_subnet_connectivity(args.subnet1, args.subnet2, args.test_ip)

    elif args.command == "test-isolation":
        test_isolation(args.from_subnet, args.target_ip)

    elif args.command == "enable-public-subnet":
        enable_public_subnet(args.cidr, subnet_name=args.subnet, test_ip=args.test_ip)
 
    elif args.command == "enable-private-subnet":
        enable_private_subnet(args.cidr, subnet_name=args.subnet, test_ip=args.test_ip)

    elif args.command == "deploy-webserver":
        automating_server_deployment(vpc_name=args.vpc_name, subnet_name=args.subnet_name, port=args.port)
 
    elif args.command == "list":
        list_vpcs()

    elif args.command == "show":
        show_vpcs(args.vpc)

    elif args.command == "apply-policy":
        apply_policy(args.file)

    elif args.command == "remove-policy":
        remove_policy(args.cidr)

    elif args.command == "test-port":
        test_port(args.from_subnet, args.target_ip, args.port, args.expect)

    elif args.command == "peer-vpc":
        vpc_peering(args.vpc1, args.vpc2, vpc1_allow=args.vpc1_allow, vpc2_allow=args.vpc2_allow)

    elif args.command == "unpeer-vpc":
        vpc_unpeering(args.vpc1, args.vpc2)

    elif args.command == "apply":
        sys.exit(0 if apply_config(args.file, dry_run=args.dry_run) else 1)

    elif args.command == "delete":
        if args.all:
            delete_all_vpcs()
        elif args.subnet:
            delete_subnet(args.vpc, args.subnet)
        else:
            delete_vpc(args.vpc)
 
if __name__ == "__main__":
    main()
    # sudo iptables -I FORWARD -i br_vpc1 -o br_vpc1 -j ACCEPT