#!/usr/bin/env python3

import sys
import subprocess
import argparse
from colors import GREEN, RED, YELLOW, CYAN, BOLD, RESET, WHITE, MAGENTA, BLUE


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
    test_connectivity_between_subnets,
    test_public_subnet_connectivity,
    test_private_subnet_connectivity,
    deploy_webserver,
    create_vpcs_veth_peer,
    attach_veth_to_bridges,
    add_static_routes,
    enable_forwarding_between_bridges,
    setup_logging,
    add_vpc_to_state,
    add_subnet_to_state,
    get_vpc_from_state,
    set_subnet_type,
    remove_vpc_from_state,
    remove_subnet_from_state,
    load_state,
    create_short_name,
    remove_vpc_iptables_rules,
    purge_leftover_iptables_rules,
    namespace_exists,
    list_vpc_namespaces,
    list_vpcctl_bridges,
    link_exists,
    delete_namespace,
    delete_link,
    remove_gateway_from_bridge,
    delete_bridge,
    get_bridge_cidr,
)

def create_vpc(name, cidr):
    print(f"\n{BOLD}{WHITE}── Creating VPC: {name} ({cidr}) ──{RESET}")
    create_bridge(name)
    pin_bridge_mac(name)
    add_vpc_to_state(name, cidr)
    add_cidr_to_bridge(name, cidr)
    bring_bridge_up(name)
    allow_intra_bridge_forwarding(name)
    isolate_vpc(name, cidr)
    enable_forwarding_between_bridge_and_external_interface(name)
    print(f"{BOLD}{MAGENTA}── VPC {name} ready ──{RESET}\n")

def create_subnet(vpc_name, subnet_name, cidr, first_usable_ip, gateway_cidr=None):
    print(f"\n── Creating subnet: {subnet_name} ({cidr}) in VPC {vpc_name} ──")
    if get_vpc_from_state(vpc_name) is None:
        print(f"{RED}VPC {vpc_name} does not exist. Create it first with create-vpc.{RESET}")
        return
    create_namespace(vpc_name, subnet_name, cidr)
    create_veth_pair(vpc_name, subnet_name)
    connect_veth_to_bridge(vpc_name, subnet_name)
    bring_veth_peer_connected_to_bridge_up(vpc_name, subnet_name)
    connect_veth_peer_to_namespace(vpc_name, subnet_name)
    bring_veth_peer_ns_up(vpc_name, subnet_name)
    assign_ip_to_veth_peer_ns(vpc_name, subnet_name, first_usable_ip)
    if gateway_cidr:
        configure_default_route(vpc_name, subnet_name, gateway_cidr)
        add_default_route_to_bridge(vpc_name, gateway_cidr)
    add_subnet_to_state(vpc_name, subnet_name, cidr, first_usable_ip, gateway_cidr)
    print(f"── Subnet {vpc_name}_ns_{subnet_name} ready ──\n")

def delete_subnet(vpc_name, subnet_name):
    print(f"\n{BOLD}{WHITE}── Deleting subnet: {subnet_name} in VPC {vpc_name} ──{RESET}")
    vpc = get_vpc_from_state(vpc_name)
    subnet = vpc["subnets"].get(subnet_name) if vpc else None

    # fall back to the naming convention if the subnet was created before state tracking
    vpc_shortname, subnet_shortname = create_short_name(vpc_name, subnet_name)
    ns_name = subnet["namespace"] if subnet else f"{vpc_name}_ns_{subnet_name}"
    veth_br = subnet["veth_br"] if subnet else f"{vpc_shortname}veth_{subnet_shortname}br"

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
    if subnet_name and test_ip:
        configure_ip_masquerading(public_subnet_cidr)
        test_public_subnet_connectivity(subnet_name, test_ip)
    else:
        configure_ip_masquerading(public_subnet_cidr)
    set_subnet_type(public_subnet_cidr, "public")
    print(f"── Public subnet with CIDR {public_subnet_cidr} enabled ──\n")

def enable_private_subnet(private_subnet_cidr, subnet_name=None, test_ip=None):
    print(f"\n── Enabling private subnet with CIDR {private_subnet_cidr} ──")
    if subnet_name and test_ip:
        disable_ip_masquerading(private_subnet_cidr)
        test_private_subnet_connectivity(subnet_name, test_ip)
    else:
        disable_ip_masquerading(private_subnet_cidr)
    set_subnet_type(private_subnet_cidr, "private")
    print(f"── Private subnet with CIDR {private_subnet_cidr} enabled ──\n")

def automating_server_deployment(vpc_name, subnet_name, port):
    deploy_webserver(vpc_name, subnet_name, port)

def vpc_peering(vpc1_name, vpc2_name,  vpc1_cidr, vpc2_cidr):
    create_vpcs_veth_peer(vpc1_name, vpc2_name)
    attach_veth_to_bridges(vpc1_name, vpc2_name )
    add_static_routes(vpc1_cidr,vpc2_cidr, vpc1_name, vpc2_name)
    enable_forwarding_between_bridges(vpc1_name, vpc2_name)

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
    p_deploy_webserver.add_argument("--vpc_name", required=True, help="")
    p_deploy_webserver.add_argument("--subnet_name", required=True, help="")
    p_deploy_webserver.add_argument("--port", required=True, help="")


    # vpc_peering
    p_vpc_peering = subparsers.add_parser("vpc-peering", help="")
    p_vpc_peering.add_argument("--vpc1_name", help="")
    p_vpc_peering.add_argument("--vpc2_name", help="")
    p_vpc_peering.add_argument("--bridge1_name", help="")
    p_vpc_peering.add_argument("--bridge2_name", help="")
    p_vpc_peering.add_argument("--vpc1_cidr", help="")
    p_vpc_peering.add_argument("--vpc2_cidr", help="")

 
    # delete — a whole VPC, one subnet of a VPC, or everything
    p_delete = subparsers.add_parser("delete", help="Delete a VPC, a subnet, or all VPCs")
    p_delete.add_argument("--vpc",    help="Name of the VPC to delete (also deletes all its subnets)")
    p_delete.add_argument("--subnet", help="Name of the subnet to delete (needs --vpc)")
    p_delete.add_argument("--all",    action="store_true", help="Delete every VPC and any leftover br_* bridges / *_ns_* namespaces")
 
    args = parser.parse_args()
    if args.command == "delete" and not args.all and not args.vpc:
        parser.error("delete needs --vpc NAME, --vpc NAME --subnet NAME, or --all")
    setup_logging(sys.argv[1:])
 
    if args.command == "create-vpc":
        create_vpc(args.name, args.cidr)
 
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
 
    elif args.command == "peer_vpc":
        vpc_peering(
            vpc1_name=args.vpc1_name, 
            vpc2_name=args.vpc2_name, 
            bridge1_name=args.bridge1_name, 
            bridge2_name=args.bridge2_name, 
            vpc1_cidr=args.vpc1_cidr, 
            vpc2_cidr=args.vpc2_cidr,
        )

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