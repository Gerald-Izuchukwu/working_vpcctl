from os import name
import os
import re
import sys
import json
import shlex
import ipaddress
import subprocess
from datetime import datetime

from colors import GREEN, RED, YELLOW, CYAN, BOLD, RESET, WHITE, MAGENTA, BLUE


## STATE & LOGGING

# Both files live next to the script, so they are inside the mounted /workspace in Docker
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
STATE_FILE = os.path.join(BASE_DIR, "vpcctl_state.json")
LOG_FILE = os.path.join(BASE_DIR, "vpcctl.log")

ANSI_ESCAPE = re.compile(r'\x1b\[[0-9;]*m')


class _TeeToLogFile:
    """Wraps sys.stdout: every print goes to the terminal (with colors)
    and to the log file (timestamped, colors stripped)."""

    def __init__(self, terminal, log_path):
        self.terminal = terminal
        self.log = open(log_path, "a")
        self._partial_line = ""

    def write(self, text):
        self.terminal.write(text)
        self._partial_line += ANSI_ESCAPE.sub("", text)
        while "\n" in self._partial_line:
            line, self._partial_line = self._partial_line.split("\n", 1)
            if line.strip():
                timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                self.log.write(f"[{timestamp}] {line}\n")
        self.log.flush()

    def flush(self):
        self.terminal.flush()
        self.log.flush()


def setup_logging(argv):
    """Send all output to the terminal and to vpcctl.log, and record the command that was run."""
    if isinstance(sys.stdout, _TeeToLogFile):
        return
    sys.stdout = _TeeToLogFile(sys.stdout, LOG_FILE)
    sys.stdout.log.write(f"\n[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] ===== vpcctl {' '.join(argv)} =====\n")
    sys.stdout.log.flush()


def load_state():
    if not os.path.exists(STATE_FILE):
        return {"vpcs": {}, "peerings": []}
    try:
        with open(STATE_FILE) as f:
            state = json.load(f)
        state.setdefault("peerings", [])
        return state
    except json.JSONDecodeError:
        print(f"{RED}State file {STATE_FILE} is corrupted — starting with an empty state.{RESET}")
        return {"vpcs": {}, "peerings": []}


def save_state(state):
    # write to a temp file first, then rename, so a crash never leaves a half-written state file
    tmp_file = STATE_FILE + ".tmp"
    with open(tmp_file, "w") as f:
        json.dump(state, f, indent=2)
    os.replace(tmp_file, STATE_FILE)


def get_vpc_from_state(vpc_name):
    return load_state()["vpcs"].get(vpc_name)


def add_vpc_to_state(vpc_name, cidr):
    state = load_state()
    if vpc_name in state["vpcs"]:
        print(f"{YELLOW}VPC {vpc_name} already recorded in state.{RESET}")
        return
    state["vpcs"][vpc_name] = {
        "cidr": cidr,
        "bridge": f"br_{vpc_name}",
        "created_at": datetime.now().isoformat(timespec="seconds"),
        "subnets": {},
        "iptables_rules": [],
    }
    save_state(state)
    print(f"{CYAN}State: VPC {vpc_name} ({cidr}) recorded.{RESET}")


def remove_vpc_from_state(vpc_name):
    state = load_state()
    if state["vpcs"].pop(vpc_name, None) is None:
        print(f"{YELLOW}VPC {vpc_name} not found in state.{RESET}")
        return
    save_state(state)
    print(f"{CYAN}State: VPC {vpc_name} removed.{RESET}")


def add_subnet_to_state(vpc_name, subnet_name, cidr, ip, gateway_cidr):
    state = load_state()
    vpc = state["vpcs"].get(vpc_name)
    if vpc is None:
        print(f"{RED}State: VPC {vpc_name} not found — create the VPC first.{RESET}")
        return
    if subnet_name in vpc["subnets"]:
        print(f"{YELLOW}Subnet {subnet_name} already recorded in VPC {vpc_name}.{RESET}")
        return
    vpc_shortname, subnet_shortname = create_short_name(vpc_name, subnet_name)
    vpc["subnets"][subnet_name] = {
        "cidr": cidr,
        "ip": ip,
        "gateway": gateway_cidr,
        "namespace": f"{vpc_name}_ns_{subnet_name}",
        "veth_br": f"{vpc_shortname}veth_{subnet_shortname}br",
        "veth_ns": f"{vpc_shortname}veth_{subnet_shortname}ns",
        "type": "private",  # becomes "public" when enable-public-subnet is run
        "created_at": datetime.now().isoformat(timespec="seconds"),
    }
    save_state(state)
    print(f"{CYAN}State: subnet {subnet_name} ({cidr}) recorded under VPC {vpc_name}.{RESET}")


def remove_subnet_from_state(vpc_name, subnet_name):
    state = load_state()
    vpc = state["vpcs"].get(vpc_name)
    if vpc is None or vpc["subnets"].pop(subnet_name, None) is None:
        print(f"{YELLOW}Subnet {subnet_name} not found in VPC {vpc_name} state.{RESET}")
        return
    save_state(state)
    print(f"{CYAN}State: subnet {subnet_name} removed from VPC {vpc_name}.{RESET}")


def find_overlapping_vpc(vpc_name, cidr):
    """Name of another VPC whose CIDR overlaps this one, or None. VPCs must not overlap."""
    net = ipaddress.ip_network(cidr, strict=False)
    for other_name, other in load_state()["vpcs"].items():
        if other_name != vpc_name and net.overlaps(ipaddress.ip_network(other["cidr"], strict=False)):
            return other_name
    return None


def find_subnet_by_cidr(cidr):
    """Returns (vpc_name, subnet_name) for the subnet with this CIDR, or (None, None)."""
    for vpc_name, vpc in load_state()["vpcs"].items():
        for subnet_name, subnet in vpc["subnets"].items():
            if subnet["cidr"] == cidr:
                return vpc_name, subnet_name
    return None, None


def set_subnet_type(cidr, subnet_type):
    """Mark a subnet as 'public' or 'private' in state, looked up by its CIDR."""
    state = load_state()
    vpc_name, subnet_name = find_subnet_by_cidr(cidr)
    if vpc_name is None:
        print(f"{YELLOW}State: no subnet with CIDR {cidr} found — type not recorded.{RESET}")
        return
    state["vpcs"][vpc_name]["subnets"][subnet_name]["type"] = subnet_type
    save_state(state)
    print(f"{CYAN}State: subnet {subnet_name} in VPC {vpc_name} marked {subnet_type}.{RESET}")


def get_peering(vpc1_name, vpc2_name):
    """The peering between two VPCs (in either order), or None."""
    for peering in load_state()["peerings"]:
        if set(peering["vpcs"]) == {vpc1_name, vpc2_name}:
            return peering
    return None


def list_peerings_for_vpc(vpc_name):
    return [p for p in load_state()["peerings"] if vpc_name in p["vpcs"]]


def add_peering_to_state(peering):
    state = load_state()
    state["peerings"] = [p for p in state["peerings"] if set(p["vpcs"]) != set(peering["vpcs"])]
    state["peerings"].append(peering)
    save_state(state)
    print(f"{CYAN}State: peering {peering['vpcs'][0]} <-> {peering['vpcs'][1]} recorded.{RESET}")


def remove_peering_from_state(vpc1_name, vpc2_name):
    state = load_state()
    state["peerings"] = [p for p in state["peerings"] if set(p["vpcs"]) != {vpc1_name, vpc2_name}]
    save_state(state)
    print(f"{CYAN}State: peering {vpc1_name} <-> {vpc2_name} removed.{RESET}")


def create_bridge(name):
    check = subprocess.run(["ip", "link", "show", f"br_{name}"], capture_output=True, text=True)
    if check.returncode == 0:
        print(f"{YELLOW}Bridge br_{name} already exists.{RESET}")
        return

    else:
        result = subprocess.run(["ip", "link", "add", "name", f"br_{name}", "type", "bridge"], capture_output=True, text=True)

        if result.returncode != 0:
            print(f"{RED}Error creating bridge br_{name}{RESET}")
            print(result.stderr.strip())
            return
        print(f"{GREEN}Bridge {BLUE}br_{name}{RESET} {GREEN}created.{RESET}")

def pin_bridge_mac(name):
    """Give the bridge a fixed MAC address.
    By default a Linux bridge copies the lowest MAC of its ports, so deleting a subnet's veth
    can change the bridge (gateway) MAC and break traffic between the remaining subnets until
    their ARP caches expire. Setting the address explicitly stops the bridge from changing it."""
    mac_file = f"/sys/class/net/br_{name}/address"
    if not os.path.exists(mac_file):
        print(f"{RED}Bridge br_{name} does not exist — cannot pin its MAC.{RESET}")
        return
    with open(mac_file) as f:
        mac = f.read().strip()
    result = subprocess.run(["ip", "link", "set", "dev", f"br_{name}", "address", mac], capture_output=True, text=True)
    if result.returncode != 0:
        print(f"{RED}Error pinning MAC address of bridge br_{name}{RESET}")
        print(result.stderr.strip())
        return
    print(f"{GREEN}Bridge br_{name} MAC pinned to {BLUE}{mac}{RESET}")

def add_cidr_to_bridge(name, cidr):
    check = subprocess.run(["ip", "addr", "show", f"br_{name}"], capture_output=True, text=True)
    if check.returncode == 0 and "inet " in check.stdout:
        print(f"{YELLOW}Bridge br_{name} already has an IP address.{RESET}")
        return

    else:
        result = subprocess.run(["ip", "addr", "add", cidr, "dev", f"br_{name}"], capture_output=True, text=True)

        if result.returncode != 0:
            print(f"{RED}Failed to add IP address to bridge br_{name}{RESET}")
            print(result.stderr.strip())
            return
        
        print(f"{GREEN}Bridge br_{name} now has IP {BLUE}{cidr}{RESET}")

def bring_bridge_up(name):
    result = subprocess.run(["ip", "link", "set", "dev", f"br_{name}", "up"], capture_output=True, text=True)

    if result.returncode != 0:
        print(f"{RED}Error bringing bridge br_{name} up{RESET}")
        print(result.stderr.strip())
        return
    
    print(f"{GREEN}Bridge br_{name} is now up.{RESET}")

def create_namespace(vpc_name, subnet_name, cidr):
    check = subprocess.run(["ip", "netns", "list"], capture_output=True, text=True)
    if check.returncode == 0 and f"{vpc_name}_ns_{subnet_name}" in check.stdout:
        print(f"{YELLOW}Network namespace {vpc_name}_ns_{subnet_name} already exists.{RESET}")
        return
    
    else:
        print(f"Creating subnet {subnet_name} with CIDR {cidr}")

    
        result = subprocess.run(["ip", "netns", "add", f"{vpc_name}_ns_{subnet_name}"], capture_output=True, text=True)

        if result.returncode != 0:
            print(f"{RED}Error creating network namespace {vpc_name}_ns_{subnet_name}{RESET}")
            print(result.stderr.strip())
            return

        print(f"{GREEN}Network namespace {vpc_name}_ns_{subnet_name} created.{RESET}")

def create_short_name(vpc_name, subnet_name):
    vpc_shortname = vpc_name.split()[0][0:3] + vpc_name.split()[-1][-1]
    subnet_shortname = subnet_name.split()[0][0:3] + subnet_name.split()[-1][-1]
    return vpc_shortname, subnet_shortname

def create_veth_pair(vpc_name, subnet_name):
    vpc_shortname, subnet_shortname = create_short_name(vpc_name, subnet_name)  
    subnet_shortname = subnet_name.split()[0][0:3] + subnet_name.split()[-1][-1]
    check = subprocess.run(["ip", "link", "show", f"{vpc_shortname}veth_{subnet_shortname}br"], capture_output=True, text=True)
    if check.returncode == 0:
        print(f"Veth pair {vpc_shortname}veth_{subnet_shortname}br and {vpc_shortname}veth_{subnet_shortname}ns already exists.")
        return vpc_shortname, subnet_shortname

    else:
        result = subprocess.run(["ip", "link", "add", f"{vpc_shortname}veth_{subnet_shortname}br", "type", "veth", "peer", "name", f"{vpc_shortname}veth_{subnet_shortname}ns"], capture_output=True, text=True)

        if result.returncode != 0:
            print(f"Error creating veth pair {vpc_shortname}veth_{subnet_shortname}br and {vpc_shortname}veth_{subnet_shortname}ns")
            print(result.stderr.strip())
            return vpc_shortname, subnet_shortname

        print(f"Veth pair {vpc_shortname}veth_{subnet_shortname}br and {vpc_shortname}veth_{subnet_shortname}ns created.")

def connect_veth_to_bridge(vpc_name, subnet_name):
    vpc_shortname, subnet_shortname = create_short_name(vpc_name, subnet_name)
    check = subprocess.run(["bridge", "link", "show"], capture_output=True, text=True)
    if check.returncode == 0 and f"{vpc_shortname}veth_{subnet_shortname}br" in check.stdout:
        print(f"Veth {vpc_shortname}veth_{subnet_shortname}br is already connected to bridge br_{vpc_name}.")
        return
    
    
    else:
        result = subprocess.run(["ip", "link", "set", f"{vpc_shortname}veth_{subnet_shortname}br", "master", f"br_{vpc_shortname}"], capture_output=True, text=True)

        if result.returncode != 0:
            print(f"Error connecting {vpc_shortname}veth_{subnet_shortname}br to bridge br_{vpc_shortname}")
            print(result.stderr.strip())
            return

        print(f"Veth {vpc_shortname}veth_{subnet_shortname}br connected to bridge br_{vpc_shortname}.")

def bring_veth_peer_connected_to_bridge_up(vpc_name, subnet_name):
    vpc_shortname, subnet_shortname = create_short_name(vpc_name, subnet_name)
    result = subprocess.run(["ip", "link", "set", f"{vpc_shortname}veth_{subnet_shortname}br", "up"], capture_output=True, text=True)

    if result.returncode != 0:
        print(f"Error bringing {vpc_shortname}veth_{subnet_shortname}br up")
        print(result.stderr.strip())
        return

    print(f"Veth {vpc_shortname}veth_{subnet_shortname}br is now up.")

def connect_veth_peer_to_namespace(vpc_name, subnet_name):
    vpc_shortname, subnet_shortname = create_short_name(vpc_name, subnet_name)
    result = subprocess.run(["ip", "link", "set", f"{vpc_shortname}veth_{subnet_shortname}ns", "netns", f"{vpc_name}_ns_{subnet_name}"], capture_output=True, text=True)

    if result.returncode != 0:
        print(f"Error connecting {vpc_shortname}veth_{subnet_shortname}ns to namespace {vpc_name}_ns_{subnet_name}")
        print(result.stderr.strip())
        return

    print(f"Veth {vpc_shortname}veth_{subnet_shortname}ns connected to namespace {vpc_name}_ns_{subnet_name}.")

def bring_veth_peer_ns_up(vpc_name, subnet_name):
    vpc_shortname, subnet_shortname = create_short_name(vpc_name, subnet_name)
    result = subprocess.run(["ip", "netns", "exec", f"{vpc_name}_ns_{subnet_name}", "ip", "link", "set", f"{vpc_shortname}veth_{subnet_shortname}ns", "up"], capture_output=True, text=True)

    if result.returncode != 0:
        print(f"Error bringing {vpc_shortname}veth_{subnet_shortname}ns up in namespace {vpc_name}_ns_{subnet_name}")
        print(result.stderr.strip())
        return

    print(f"Veth {vpc_shortname}veth_{subnet_shortname}ns is now up in namespace {vpc_name}_ns_{subnet_name}.")

def assign_ip_to_veth_peer_ns(vpc_name, subnet_name, cidr):
    vpc_shortname, subnet_shortname = create_short_name(vpc_name, subnet_name)
    result = subprocess.run(["ip", "netns", "exec", f"{vpc_name}_ns_{subnet_name}", "ip", "addr", "add", cidr, "dev", f"{vpc_shortname}veth_{subnet_shortname}ns"], capture_output=True, text=True)

    if result.returncode != 0:
        print(f"Error assigning IP {cidr} to {vpc_shortname}veth_{subnet_shortname}ns in namespace {vpc_name}_ns_{subnet_name}")
        print(result.stderr.strip())
        return

    print(f"IP {cidr} assigned to {vpc_shortname}veth_{subnet_shortname}ns in namespace {vpc_name}_ns_{subnet_name}.")

def configure_default_route(vpc_name, subnet_name, gateway_cidr):
    gateway = gateway_cidr.split("/")[0]  # Extract the gateway IP from the CIDR
    result = subprocess.run(["ip", "netns", "exec", f"{vpc_name}_ns_{subnet_name}", "ip", "route", "add", "default", "via", gateway], capture_output=True, text=True)

    if result.returncode != 0:
        print(f"Error configuring default route in namespace {vpc_name}_ns_{subnet_name} via gateway {gateway}")
        print(result.stderr.strip())
        return

    print(f"Default route configured in namespace {vpc_name}_ns_{subnet_name} via gateway {gateway}.")

def add_default_route_to_bridge(vpc_name, gateway_cidr):
    result = subprocess.run(["ip", "addr", "add", gateway_cidr, "dev", f"br_{vpc_name}"], capture_output=True, text=True)

    if result.returncode != 0:
        print(f"Error adding the CIDR {gateway_cidr} to the bridge br_{vpc_name}")
        print(result.stderr.strip())
        return
    
    print(f"The gateway cidr {gateway_cidr} has successsfully been added to the bridge br_{vpc_name}")
 
## IPTABLES RULE TRACKING

def _iptables(table, action, chain, spec):
    return subprocess.run(["iptables", "-t", table, action, chain] + spec, capture_output=True, text=True)


def record_iptables_rule(vpc_name, table, chain, spec):
    """Remember a rule under its VPC in the state file so delete can remove it later."""
    state = load_state()
    vpc = state["vpcs"].get(vpc_name)
    if vpc is None:
        return
    rule = {"table": table, "chain": chain, "spec": spec}
    if rule not in vpc["iptables_rules"]:
        vpc["iptables_rules"].append(rule)
        save_state(state)


def unrecord_iptables_rule(vpc_name, table, chain, spec):
    state = load_state()
    vpc = state["vpcs"].get(vpc_name)
    if vpc is None:
        return
    rule = {"table": table, "chain": chain, "spec": spec}
    if rule in vpc["iptables_rules"]:
        vpc["iptables_rules"].remove(rule)
        save_state(state)


def add_iptables_rule(vpc_name, table, chain, spec, insert=False):
    """Add an iptables rule only if it is not already there (idempotent) and record it.
    insert=True puts it at the top of the chain (-I), otherwise it is appended (-A).
    Returns True if the rule is in place."""
    rule_text = f"-t {table} {chain} {' '.join(spec)}"
    if _iptables(table, "-C", chain, spec).returncode == 0:
        print(f"{YELLOW}iptables rule already present: {rule_text}{RESET}")
        record_iptables_rule(vpc_name, table, chain, spec)
        return True

    result = _iptables(table, "-I" if insert else "-A", chain, spec)
    if result.returncode != 0:
        print(f"{RED}Error adding iptables rule: {rule_text}{RESET}")
        print(result.stderr.strip())
        return False

    record_iptables_rule(vpc_name, table, chain, spec)
    return True


def delete_iptables_rule(table, chain, spec):
    """Delete every copy of a rule (older runs may have added duplicates). Returns how many were removed."""
    removed = 0
    while _iptables(table, "-C", chain, spec).returncode == 0:
        if _iptables(table, "-D", chain, spec).returncode != 0:
            break
        removed += 1
    return removed


def remove_vpc_iptables_rules(vpc_name, only_cidr=None):
    """Delete the rules recorded for a VPC. With only_cidr, only rules that mention that CIDR (one subnet)."""
    vpc = get_vpc_from_state(vpc_name)
    if vpc is None:
        return
    for rule in list(vpc["iptables_rules"]):
        if only_cidr and only_cidr not in rule["spec"]:
            continue
        removed = delete_iptables_rule(rule["table"], rule["chain"], rule["spec"])
        unrecord_iptables_rule(vpc_name, rule["table"], rule["chain"], rule["spec"])
        rule_text = f"-t {rule['table']} {rule['chain']} {' '.join(rule['spec'])}"
        if removed:
            print(f"{GREEN}iptables rule removed: {rule_text}{RESET}")
        else:
            print(f"{YELLOW}iptables rule already gone: {rule_text}{RESET}")


def purge_leftover_iptables_rules(bridge_name=None, cidr=None):
    """Safety net for rules that were never recorded (e.g. created before state tracking existed):
    scan FORWARD, OUTPUT and POSTROUTING and delete any rule that uses this bridge
    or whose source/destination is inside this CIDR."""
    network = ipaddress.ip_network(cidr, strict=False) if cidr else None
    for table, chain in (("filter", "FORWARD"), ("filter", "OUTPUT"), ("nat", "POSTROUTING")):
        listing = subprocess.run(["iptables", "-t", table, "-S", chain], capture_output=True, text=True)
        for line in listing.stdout.splitlines():
            tokens = shlex.split(line)
            if len(tokens) < 2 or tokens[0] != "-A":
                continue
            spec = tokens[2:]
            matches = bridge_name is not None and bridge_name in spec
            if network is not None and not matches:
                for flag in ("-s", "-d"):
                    if flag in spec:
                        value = spec[spec.index(flag) + 1]
                        try:
                            if ipaddress.ip_network(value, strict=False).subnet_of(network):
                                matches = True
                        except ValueError:
                            pass
            if matches and _iptables(table, "-D", chain, spec).returncode == 0:
                print(f"{GREEN}Leftover iptables rule removed: -t {table} {' '.join(tokens[1:])}{RESET}")


## TEARDOWN

def namespace_exists(ns_name):
    result = subprocess.run(["ip", "netns", "list"], capture_output=True, text=True)
    return any(line.split()[0] == ns_name for line in result.stdout.splitlines() if line.strip())


def list_vpc_namespaces(vpc_name):
    """All namespaces that follow this VPC's naming convention ({vpc}_ns_{subnet})."""
    result = subprocess.run(["ip", "netns", "list"], capture_output=True, text=True)
    names = [line.split()[0] for line in result.stdout.splitlines() if line.strip()]
    return [ns for ns in names if ns.startswith(f"{vpc_name}_ns_")]


def link_exists(link_name):
    return subprocess.run(["ip", "link", "show", link_name], capture_output=True, text=True).returncode == 0


def list_vpcctl_bridges():
    """Bridges that follow vpcctl's naming convention (br_<vpc>)."""
    result = subprocess.run(["ip", "-o", "link", "show", "type", "bridge"], capture_output=True, text=True)
    bridges = [line.split(":")[1].strip().split("@")[0] for line in result.stdout.splitlines() if line.strip()]
    return [br for br in bridges if br.startswith("br_")]


def get_bridge_cidr(vpc_name):
    """Work out a VPC's CIDR from its bridge addresses (the widest one is the VPC block).
    Used when the VPC is not in state. Returns None if the bridge has no IPv4 address."""
    result = subprocess.run(["ip", "-o", "-4", "addr", "show", f"br_{vpc_name}"], capture_output=True, text=True)
    networks = []
    for line in result.stdout.splitlines():
        tokens = line.split()
        if "inet" in tokens:
            networks.append(ipaddress.ip_network(tokens[tokens.index("inet") + 1], strict=False))
    if not networks:
        return None
    return str(min(networks, key=lambda n: n.prefixlen))


def list_peering_veths():
    """Veths that follow vpcctl's peering naming convention (p_<vpc1>_<vpc2>)."""
    result = subprocess.run(["ip", "-o", "link", "show", "type", "veth"], capture_output=True, text=True)
    names = [line.split(":")[1].strip().split("@")[0] for line in result.stdout.splitlines() if line.strip()]
    return [name for name in names if name.startswith("p_")]


def stop_namespace_processes(ns_name):
    """Kill everything running inside a namespace (e.g. web servers).
    Without this, 'ip netns delete' leaves the processes and the network stack alive."""
    result = subprocess.run(["ip", "netns", "pids", ns_name], capture_output=True, text=True)
    pids = result.stdout.split()
    for pid in pids:
        subprocess.run(["kill", "-9", pid], capture_output=True, text=True)
    if pids:
        print(f"{GREEN}Stopped {len(pids)} process(es) in namespace {ns_name} (PIDs {', '.join(pids)}){RESET}")


def delete_namespace(ns_name):
    if not namespace_exists(ns_name):
        print(f"{YELLOW}Namespace {ns_name} does not exist.{RESET}")
        return
    stop_namespace_processes(ns_name)
    # deleting the namespace also destroys the veth end inside it, and the kernel
    # removes its peer on the bridge automatically
    result = subprocess.run(["ip", "netns", "delete", ns_name], capture_output=True, text=True)
    if result.returncode != 0:
        print(f"{RED}Error deleting namespace {ns_name}{RESET}")
        print(result.stderr.strip())
        return
    print(f"{GREEN}Namespace {BLUE}{ns_name}{RESET} {GREEN}deleted.{RESET}")


def delete_link(link_name):
    """Delete a veth/bridge if it still exists (normally already gone with its namespace)."""
    if not link_exists(link_name):
        return
    result = subprocess.run(["ip", "link", "delete", link_name], capture_output=True, text=True)
    if result.returncode != 0:
        print(f"{RED}Error deleting interface {link_name}{RESET}")
        print(result.stderr.strip())
        return
    print(f"{GREEN}Interface {link_name} deleted.{RESET}")


def remove_gateway_from_bridge(vpc_name, gateway_cidr):
    result = subprocess.run(["ip", "addr", "del", gateway_cidr, "dev", f"br_{vpc_name}"], capture_output=True, text=True)
    if result.returncode != 0:
        print(f"{YELLOW}Gateway {gateway_cidr} was not on bridge br_{vpc_name}.{RESET}")
        return
    print(f"{GREEN}Gateway {gateway_cidr} removed from bridge br_{vpc_name}.{RESET}")


def delete_bridge(vpc_name):
    br_name = f"br_{vpc_name}"
    if not link_exists(br_name):
        print(f"{YELLOW}Bridge {br_name} does not exist.{RESET}")
        return
    # deleting the bridge also removes its IP addresses and the routes that point at it
    result = subprocess.run(["ip", "link", "delete", br_name], capture_output=True, text=True)
    if result.returncode != 0:
        print(f"{RED}Error deleting bridge {br_name}{RESET}")
        print(result.stderr.strip())
        return
    print(f"{GREEN}Bridge {BLUE}{br_name}{RESET} {GREEN}deleted.{RESET}")


## FORWARDING & NAT

def allow_intra_bridge_forwarding(vpc_name):
    # Allow forwarding between interfaces on the same bridge
    if add_iptables_rule(vpc_name, "filter", "FORWARD", ["-i", f"br_{vpc_name}", "-o", f"br_{vpc_name}", "-j", "ACCEPT"], insert=True):
        print(f"{GREEN}Intra-bridge forwarding allowed for br_{vpc_name}{RESET}")
    else:
        print(f"{RED}Error allowing intra-bridge forwarding for br_{vpc_name}{RESET}")

def isolate_vpc(vpc_name, vpc_cidr):
    """Block traffic from this VPC to every other VPC bridge (br_+ matches any br_* interface).
    '! -d <own cidr>' keeps traffic between this VPC's own subnets working, and internet traffic
    is untouched because it leaves through the host interface, not a br_ bridge.
    Inserted at the top so it wins over any generic ACCEPT rules; peering adds ACCEPT rules above it."""
    spec = ["-i", f"br_{vpc_name}", "-o", "br_+", "!", "-d", vpc_cidr, "-j", "DROP"]
    if add_iptables_rule(vpc_name, "filter", "FORWARD", spec, insert=True):
        print(f"{GREEN}VPC {vpc_name} isolated: traffic from br_{vpc_name} to other VPCs is dropped{RESET}")
    else:
        print(f"{RED}Error isolating VPC {vpc_name}{RESET}")

def identify_host_internet_facing_interface():
    result = subprocess.run(["ip", "route", "show", "default"], capture_output=True, text=True)
    if result.returncode != 0:
        print(f"{RED}Error identifying host's internet-facing interface{RESET}")
        print(result.stderr.strip())
        return None
    else:
        default_route = result.stdout.strip()
        if default_route:
            interface = default_route.split()[4]  # The interface is typically the 5th word in the output
            print(f"{GREEN}Host's internet-facing interface identified: {BLUE}{interface}{RESET}")
            return interface
        else:
            print(f"{YELLOW}No default route found. Cannot identify internet-facing interface.{RESET}")
            return None
    
def configure_ip_masquerading(public_subnet_cidr):
    # Enable IP masquerading for the specified subnet
    host_interface = identify_host_internet_facing_interface()
    if not host_interface:
        print(f"{RED}Cannot configure IP masquerading without identifying the host's internet-facing interface.{RESET}")
        return
    vpc_name, _ = find_subnet_by_cidr(public_subnet_cidr)
    if vpc_name is None:
        print(f"{YELLOW}No subnet with CIDR {public_subnet_cidr} in state — the NAT rule will not be removed automatically on delete.{RESET}")
    if add_iptables_rule(vpc_name, "nat", "POSTROUTING", ["-s", public_subnet_cidr, "-o", host_interface, "-j", "MASQUERADE"]):
        print(f"{GREEN}IP masquerading configured for {public_subnet_cidr} via {host_interface}{RESET}")
    else:
        print(f"{RED}Error configuring IP masquerading for {public_subnet_cidr} via {host_interface}{RESET}")

def enable_forwarding_between_bridge_and_external_interface(bridge_name):
    host_interface = identify_host_internet_facing_interface()
    if not host_interface:
        print(f"{RED}Cannot enable forwarding without identifying the host's internet-facing interface.{RESET}")
        return
    # Internet access is per subnet: by default everything from the bridge to the internet is dropped
    # (appended at the END of FORWARD), and enable-public-subnet inserts an ACCEPT for one subnet at the
    # TOP (see allow_subnet_internet). Replies to connections a public subnet opened are let back in.

    # VPCs created before per-subnet control had a blanket ACCEPT — remove it so private subnets stay private
    legacy = ["-i", f"br_{bridge_name}", "-o", host_interface, "-j", "ACCEPT"]
    if delete_iptables_rule("filter", "FORWARD", legacy):
        print(f"{YELLOW}Removed old blanket internet ACCEPT rule for br_{bridge_name}{RESET}")
    unrecord_iptables_rule(bridge_name, "filter", "FORWARD", legacy)

    ok1 = add_iptables_rule(bridge_name, "filter", "FORWARD", ["-i", host_interface, "-o", f"br_{bridge_name}", "-m", "state", "--state", "ESTABLISHED,RELATED", "-j", "ACCEPT"])
    ok2 = add_iptables_rule(bridge_name, "filter", "FORWARD", ["-i", f"br_{bridge_name}", "-o", host_interface, "-j", "DROP"])

    if ok1 and ok2:
        print(f"{GREEN}Internet access for br_{bridge_name} via {host_interface}: blocked by default (subnets are private until made public){RESET}")
    else:
        print(f"{RED}Error configuring internet access between bridge {bridge_name} and interface {host_interface}{RESET}")

def disable_ip_masquerading(subnet_cidr):
    host_interface = identify_host_internet_facing_interface()
    if not host_interface:
        print(f"{RED}Cannot disable IP masquerading without identifying the host's internet-facing interface.{RESET}")
        return
    # Disable IP masquerading for the specified subnet
    spec = ["-s", subnet_cidr, "-o", host_interface, "-j", "MASQUERADE"]
    removed = delete_iptables_rule("nat", "POSTROUTING", spec)
    vpc_name, _ = find_subnet_by_cidr(subnet_cidr)
    unrecord_iptables_rule(vpc_name, "nat", "POSTROUTING", spec)
    if removed == 0:
        print(f"{subnet_cidr} already private (no masquerade rule found)")
    else:
        print(f"IP masquerading disabled for {subnet_cidr} via {host_interface}")

def allow_subnet_internet(subnet_cidr):
    """Let one subnet send traffic to the internet (inserted at the top, above the VPC's default DROP)."""
    host_interface = identify_host_internet_facing_interface()
    vpc_name, _ = find_subnet_by_cidr(subnet_cidr)
    if not host_interface or vpc_name is None:
        print(f"{RED}Cannot allow internet for {subnet_cidr}: {'no internet-facing interface' if not host_interface else 'no subnet with this CIDR in state'}.{RESET}")
        return
    spec = ["-i", f"br_{vpc_name}", "-o", host_interface, "-s", subnet_cidr, "-j", "ACCEPT"]
    if add_iptables_rule(vpc_name, "filter", "FORWARD", spec, insert=True):
        print(f"{GREEN}Internet forwarding allowed for {subnet_cidr} (br_{vpc_name} -> {host_interface}){RESET}")

def block_subnet_internet(subnet_cidr):
    """Remove a subnet's internet ACCEPT so the VPC's default DROP applies to it again."""
    host_interface = identify_host_internet_facing_interface()
    vpc_name, _ = find_subnet_by_cidr(subnet_cidr)
    if not host_interface or vpc_name is None:
        print(f"{RED}Cannot block internet for {subnet_cidr}: {'no internet-facing interface' if not host_interface else 'no subnet with this CIDR in state'}.{RESET}")
        return
    spec = ["-i", f"br_{vpc_name}", "-o", host_interface, "-s", subnet_cidr, "-j", "ACCEPT"]
    removed = delete_iptables_rule("filter", "FORWARD", spec)
    unrecord_iptables_rule(vpc_name, "filter", "FORWARD", spec)
    if removed:
        print(f"{GREEN}Internet forwarding blocked for {subnet_cidr}{RESET}")
    else:
        print(f"{subnet_cidr} had no internet forwarding rule (already private)")

def _host_access_rule(subnet_cidr):
    """(vpc_name, spec) of the OUTPUT rule that stops the host opening connections into a subnet."""
    vpc_name, _ = find_subnet_by_cidr(subnet_cidr)
    if vpc_name is None:
        return None, None
    return vpc_name, ["-o", f"br_{vpc_name}", "-d", subnet_cidr, "-m", "state", "--state", "NEW", "-j", "DROP"]

def block_host_access(subnet_cidr):
    """Private subnet: the host itself can no longer open connections into it (OUTPUT chain —
    the host's own traffic never passes FORWARD). Only NEW connections are dropped, so replies to
    connections the subnet opens towards the host still work."""
    vpc_name, spec = _host_access_rule(subnet_cidr)
    if vpc_name is None:
        print(f"{RED}Cannot block host access to {subnet_cidr}: no subnet with this CIDR in state.{RESET}")
        return
    if add_iptables_rule(vpc_name, "filter", "OUTPUT", spec):
        print(f"{GREEN}Host access to {subnet_cidr} blocked (private subnet: unreachable from outside its VPC){RESET}")

def allow_host_access(subnet_cidr):
    """Public subnet: remove the OUTPUT DROP so the host can reach apps in it."""
    vpc_name, spec = _host_access_rule(subnet_cidr)
    if vpc_name is None:
        print(f"{RED}Cannot allow host access to {subnet_cidr}: no subnet with this CIDR in state.{RESET}")
        return
    removed = delete_iptables_rule("filter", "OUTPUT", spec)
    unrecord_iptables_rule(vpc_name, "filter", "OUTPUT", spec)
    if removed:
        print(f"{GREEN}Host access to {subnet_cidr} allowed (public subnet){RESET}")
    else:
        print(f"Host could already reach {subnet_cidr}")

def enable_ip_forwarding():
    """The host must route between bridges and to the internet. Many Linux hosts ship with this off
    (Docker turns it on, which is why it worked in the container). Left on at teardown: other software may rely on it."""
    with open("/proc/sys/net/ipv4/ip_forward") as f:
        if f.read().strip() == "1":
            print(f"{GREEN}IP forwarding already enabled on the host.{RESET}")
            return
    result = subprocess.run(["sysctl", "-w", "net.ipv4.ip_forward=1"], capture_output=True, text=True)
    if result.returncode != 0:
        print(f"{RED}Error enabling IP forwarding (net.ipv4.ip_forward){RESET}")
        print(result.stderr.strip())
        return
    print(f"{GREEN}IP forwarding enabled on the host (net.ipv4.ip_forward=1).{RESET}")

def test_connectivity_between_subnets(subnet1, subnet2, test_ip):
    result = subprocess.run(["ip", "netns", "exec", f"{subnet1}", "ping", "-c", "3", test_ip], capture_output=True, text=True)
    if result.returncode != 0:
        print(f"Error testing connectivity from subnet {subnet1} to {test_ip}")
        print(result.stderr.strip())
    else:
        print(f"Connectivity test from subnet {subnet1} to {subnet2}'s {test_ip} successful.")

def _ping(subnet_name, target_ip, count=3):
    """Run ping from a namespace. Returns (returncode, stdout, packet_loss_pct)."""
    result = subprocess.run(
        ["ip", "netns", "exec", f"{subnet_name}", "ping", "-c", str(count), target_ip],
        capture_output=True, text=True
    )
    packet_loss = None
    for line in result.stdout.splitlines():
        match = re.search(r'(\d+)% packet loss', line)
        if match:
            packet_loss = int(match.group(1))
            break
    return result.returncode, result.stdout, packet_loss

def test_connectivity_between_subnets(subnet1, subnet2, test_ip):
    """Expects successful ping — used for inter-subnet comms check."""
    _, _, packet_loss = _ping(subnet1, test_ip)
    if packet_loss == 0:
        print(f"✅ [{subnet1} → {subnet2} ({test_ip})] Reachable")
    elif packet_loss is None:
        print(f"⚠️  [{subnet1} → {test_ip}] Could not parse ping output")
    else:
        print(f"❌ [{subnet1} → {subnet2} ({test_ip})] {packet_loss}% packet loss")

def test_public_subnet_connectivity(subnet_name, test_ip):
    """Expects successful ping — public subnet should reach internet."""
    _, _, packet_loss = _ping(subnet_name, test_ip)
    if packet_loss == 0:
        print(f"✅ [{subnet_name} → {test_ip}] Internet reachable")
    elif packet_loss == 100:
        print(f"❌ [{subnet_name} → {test_ip}] No internet — check MASQUERADE rule")
    elif packet_loss is None:
        print(f"⚠️  [{subnet_name} → {test_ip}] Could not parse ping output")
    else:
        print(f"⚠️  [{subnet_name} → {test_ip}] Partial connectivity ({packet_loss}% loss)")

def test_private_subnet_connectivity(subnet_name, test_ip):
    """Expects failed ping — private subnet should NOT reach internet."""
    _, _, packet_loss = _ping(subnet_name, test_ip)
    if packet_loss == 100:
        print(f"✅ [{subnet_name}] Correctly isolated — no internet access")
    elif packet_loss == 0:
        print(f"❌ [{subnet_name}] Internet reachable — DROP rule missing or misconfigured")
    elif packet_loss is None:
        print(f"⚠️  [{subnet_name}] Could not parse ping output")
    else:
        print(f"⚠️  [{subnet_name}] Partial leak ({100 - packet_loss}% packets reaching internet)")

def test_vpc_isolation(subnet_name, target_ip):
    """Expects failed ping — a subnet should NOT reach a subnet in another VPC (unless peered)."""
    _, _, packet_loss = _ping(subnet_name, target_ip)
    if packet_loss == 100:
        print(f"✅ [{subnet_name} → {target_ip}] Blocked — VPCs are isolated")
    elif packet_loss == 0:
        print(f"❌ [{subnet_name} → {target_ip}] Reachable — VPCs are NOT isolated (or they are peered)")
    elif packet_loss is None:
        print(f"⚠️  [{subnet_name} → {target_ip}] Could not parse ping output (does the namespace exist?)")
    else:
        print(f"⚠️  [{subnet_name} → {target_ip}] Partial leak ({100 - packet_loss}% packets got through)")


def deploy_webserver(vpc_name, subnet_name, port=8080):
    ns_name = f"{vpc_name}_ns_{subnet_name}"
    # Create a simple index.html
    html_content = f"<h1>VPC: {vpc_name}, Subnet: {subnet_name}</h1>"

    # Start Python HTTP server in background
    cmd = f"ip netns exec {ns_name} python3 -m http.server {port} > /dev/null 2>&1 &"
    subprocess.run(cmd, shell=True)

    print(f"✓ Web server deployed in {subnet_name} on port {port}")


## SECURITY GROUPS
# A policy file holds one policy or a list of them, e.g.
#   {"subnet": "10.1.1.0/24",
#    "default": "allow",                                  # optional: what happens to traffic no rule matches
#    "ingress": [{"port": 80, "protocol": "tcp", "action": "allow"},
#                {"port": 22, "protocol": "tcp", "action": "deny", "source": "10.1.2.0/24"}]}
# Rules are applied with iptables INSIDE the subnet's namespace, in a chain of their own (SG_CHAIN)
# that INPUT jumps to. Re-applying flushes and rebuilds the chain, so it never duplicates rules.

SG_CHAIN = "VPCCTL_SG"
SG_PROTOCOLS = ("tcp", "udp", "icmp", "all")


def _validate_port(port):
    """Accepts 80, "80" or a range "8000-8100". Returns the iptables form ("80" / "8000:8100") or None."""
    text = str(port)
    parts = text.split("-")
    if len(parts) > 2 or not all(p.isdigit() for p in parts):
        return None
    numbers = [int(p) for p in parts]
    if not all(1 <= n <= 65535 for n in numbers) or (len(numbers) == 2 and numbers[0] > numbers[1]):
        return None
    return ":".join(str(n) for n in numbers)


def load_policy_file(path):
    """Read and validate a policy file. Returns a list of policies, or None (after printing every problem)."""
    try:
        with open(path) as f:
            data = json.load(f)
    except FileNotFoundError:
        print(f"{RED}Policy file {path} not found.{RESET}")
        return None
    except json.JSONDecodeError as error:
        print(f"{RED}Policy file {path} is not valid JSON: {error}{RESET}")
        return None

    policies = data if isinstance(data, list) else [data]
    errors, seen_subnets = [], set()
    for i, policy in enumerate(policies, start=1):
        where = f"policy {i}"
        if not isinstance(policy, dict):
            errors.append(f"{where}: must be a JSON object")
            continue
        subnet = policy.get("subnet")
        vpc_name, _ = find_subnet_by_cidr(subnet) if isinstance(subnet, str) else (None, None)
        if vpc_name is None:
            errors.append(f"{where}: 'subnet' {subnet!r} is not the CIDR of an existing subnet")
        elif subnet in seen_subnets:
            errors.append(f"{where}: subnet {subnet} appears more than once in the file")
        seen_subnets.add(subnet)
        if policy.get("default", "allow") not in ("allow", "deny"):
            errors.append(f"{where}: 'default' must be \"allow\" or \"deny\"")
        rules = policy.get("ingress")
        if not isinstance(rules, list):
            errors.append(f"{where}: 'ingress' must be a list of rules")
            continue
        for j, rule in enumerate(rules, start=1):
            where_rule = f"{where}, ingress rule {j}"
            if not isinstance(rule, dict):
                errors.append(f"{where_rule}: must be a JSON object")
                continue
            protocol = rule.get("protocol")
            if protocol not in SG_PROTOCOLS:
                errors.append(f"{where_rule}: 'protocol' must be one of {', '.join(SG_PROTOCOLS)}")
            if rule.get("action") not in ("allow", "deny"):
                errors.append(f"{where_rule}: 'action' must be \"allow\" or \"deny\"")
            if protocol in ("tcp", "udp") and _validate_port(rule.get("port")) is None:
                errors.append(f"{where_rule}: 'port' must be 1-65535 or a range like \"8000-8100\" for {protocol}")
            if protocol in ("icmp", "all") and "port" in rule:
                errors.append(f"{where_rule}: 'port' does not apply to protocol {protocol}")
            if "source" in rule:
                try:
                    ipaddress.ip_network(rule["source"], strict=False)
                except (ValueError, TypeError):
                    errors.append(f"{where_rule}: 'source' {rule['source']!r} is not a valid CIDR")

    if errors:
        print(f"{RED}Policy file {path} has {len(errors)} problem(s) — nothing was applied:{RESET}")
        for error in errors:
            print(f"{RED}  - {error}{RESET}")
        return None
    return policies


def _ns_iptables(ns_name, args):
    return subprocess.run(["ip", "netns", "exec", ns_name, "iptables"] + args, capture_output=True, text=True)


def _sg_rule_spec(rule):
    """iptables match + target for one policy rule."""
    spec = []
    if rule["protocol"] != "all":
        spec += ["-p", rule["protocol"]]
    if rule["protocol"] in ("tcp", "udp"):
        spec += ["--dport", _validate_port(rule["port"])]
    if "source" in rule:
        spec += ["-s", rule["source"]]
    return spec + ["-j", "ACCEPT" if rule["action"] == "allow" else "DROP"]


def _describe_sg_rule(rule):
    port = f"/{rule['port']}" if rule["protocol"] in ("tcp", "udp") else ""
    return f"{rule['protocol']}{port} from {rule.get('source', 'anywhere')}"


def apply_security_group(ns_name, policy):
    """(Re)build the security group chain inside a namespace from one policy. Returns True on success."""
    if not namespace_exists(ns_name):
        print(f"{RED}Namespace {ns_name} does not exist.{RESET}")
        return False
    _ns_iptables(ns_name, ["-N", SG_CHAIN])                      # fails harmlessly if it already exists
    _ns_iptables(ns_name, ["-F", SG_CHAIN])                      # start from an empty chain every time
    if _ns_iptables(ns_name, ["-C", "INPUT", "-j", SG_CHAIN]).returncode != 0:
        _ns_iptables(ns_name, ["-I", "INPUT", "1", "-j", SG_CHAIN])

    base_rules = [
        (["-i", "lo", "-j", "ACCEPT"], "loopback traffic allowed"),
        (["-m", "state", "--state", "ESTABLISHED,RELATED", "-j", "ACCEPT"], "replies to connections this subnet opened allowed"),
    ]
    for spec, description in base_rules:
        _ns_iptables(ns_name, ["-A", SG_CHAIN] + spec)
        print(f"{GREEN}  [{ns_name}] {description}{RESET}")

    for rule in policy["ingress"]:
        result = _ns_iptables(ns_name, ["-A", SG_CHAIN] + _sg_rule_spec(rule))
        if result.returncode != 0:
            print(f"{RED}  [{ns_name}] Error applying rule {_describe_sg_rule(rule)}{RESET}")
            print(result.stderr.strip())
            return False
        colour = GREEN if rule["action"] == "allow" else YELLOW
        print(f"{colour}  [{ns_name}] ingress {_describe_sg_rule(rule)} -> {rule['action'].upper()}{RESET}")

    default = policy.get("default", "allow")
    # RETURN hands unmatched traffic back to INPUT (policy ACCEPT); DROP blocks it
    _ns_iptables(ns_name, ["-A", SG_CHAIN, "-j", "RETURN" if default == "allow" else "DROP"])
    print(f"{GREEN if default == 'allow' else YELLOW}  [{ns_name}] everything else -> {default.upper()}{RESET}")
    return True


def remove_security_group(ns_name):
    if not namespace_exists(ns_name):
        print(f"{YELLOW}Namespace {ns_name} does not exist.{RESET}")
        return
    if _ns_iptables(ns_name, ["-L", SG_CHAIN]).returncode != 0:
        print(f"{YELLOW}No security group applied in {ns_name}.{RESET}")
        return
    while _ns_iptables(ns_name, ["-D", "INPUT", "-j", SG_CHAIN]).returncode == 0:
        pass
    _ns_iptables(ns_name, ["-F", SG_CHAIN])
    _ns_iptables(ns_name, ["-X", SG_CHAIN])
    print(f"{GREEN}Security group removed from {ns_name} — all ingress allowed again.{RESET}")


def set_subnet_security_group(cidr, policy):
    """Store the applied policy with its subnet (None removes it)."""
    state = load_state()
    vpc_name, subnet_name = find_subnet_by_cidr(cidr)
    if vpc_name is None:
        return
    subnet = state["vpcs"][vpc_name]["subnets"][subnet_name]
    if policy is None:
        subnet.pop("security_group", None)
    else:
        subnet["security_group"] = {"default": policy.get("default", "allow"), "ingress": policy["ingress"]}
    save_state(state)
    print(f"{CYAN}State: security group for {subnet_name} in VPC {vpc_name} {'removed' if policy is None else 'recorded'}.{RESET}")


def test_port_access(subnet_name, target_ip, port, expect=None, timeout=2):
    """Try a TCP connection from inside a namespace. Tells apart:
    open (connected), blocked (no answer — dropped by a firewall) and closed (refused — nothing listening)."""
    probe = (
        "import socket,sys\n"
        "s=socket.socket(); s.settimeout(float(sys.argv[3]))\n"
        "try:\n s.connect((sys.argv[1], int(sys.argv[2]))); print('open')\n"
        "except socket.timeout: print('blocked')\n"
        "except ConnectionRefusedError: print('closed')\n"
        "except OSError as e: print('error', e)\n"
    )
    result = subprocess.run(["ip", "netns", "exec", subnet_name, "python3", "-c", probe, target_ip, str(port), str(timeout)],
                            capture_output=True, text=True)
    outcome = result.stdout.strip() or f"error {result.stderr.strip()}"
    label = {"open": "OPEN (connection accepted)", "blocked": "BLOCKED (no answer — dropped by firewall)",
             "closed": "CLOSED (refused — reachable, but nothing listening)"}.get(outcome, outcome)
    if expect is None:
        mark = "ℹ️ "
    else:
        allowed = outcome in ("open", "closed")
        mark = "✅" if (expect == "allowed") == allowed and not outcome.startswith("error") else "❌"
    print(f"{mark} [{subnet_name} → {target_ip}:{port}/tcp] {label}" + (f" — expected {expect}" if expect else ""))
    return outcome


## VPC PEERING
# Both bridges live on the same host, so cross-VPC packets are routed by the host
# (subnet -> its gateway on br_<vpc1> -> br_<vpc2> -> subnet). What actually allows or blocks them
# is iptables: each VPC has an isolation DROP rule (see isolate_vpc), and peering inserts ACCEPT
# rules above it for the allowed CIDR pairs only. The veth pair links the two bridges as the
# brief asks; flooding is turned off on its ports so broadcasts/ARP do not leak between the VPCs.

def peering_veth_names(vpc1_name, vpc2_name):
    """Names of the two ends of the peering veth (max 15 characters each)."""
    vpc1_shortname, vpc2_shortname = create_short_name(vpc1_name, vpc2_name)
    return f"p_{vpc1_shortname}_{vpc2_shortname}"[:15], f"p_{vpc2_shortname}_{vpc1_shortname}"[:15]


def create_vpcs_veth_peer(vpc1_name, vpc2_name):
    veth1, veth2 = peering_veth_names(vpc1_name, vpc2_name)
    if link_exists(veth1):
        print(f"{YELLOW}Peering veth pair {veth1} <-> {veth2} already exists.{RESET}")
        return
    result = subprocess.run(["ip", "link", "add", veth1, "type", "veth", "peer", "name", veth2], capture_output=True, text=True)
    if result.returncode != 0:
        print(f"{RED}Error creating peering veth pair {veth1} <-> {veth2}{RESET}")
        print(result.stderr.strip())
        return
    print(f"{GREEN}Peering veth pair {BLUE}{veth1}{RESET} <-> {BLUE}{veth2}{RESET} {GREEN}created.{RESET}")


def attach_veth_to_bridges(vpc1_name, vpc2_name):
    veth1, veth2 = peering_veth_names(vpc1_name, vpc2_name)
    for veth, vpc_name in ((veth1, vpc1_name), (veth2, vpc2_name)):
        steps = [
            (["ip", "link", "set", veth, "master", f"br_{vpc_name}"], f"attach {veth} to br_{vpc_name}"),
            (["ip", "link", "set", veth, "up"], f"bring {veth} up"),
            # keep the two VPCs separate layer-2 domains: no flooding, no MAC learning over the peering link
            (["bridge", "link", "set", "dev", veth, "flood", "off", "mcast_flood", "off", "learning", "off"], f"disable flooding on {veth}"),
            (["ip", "link", "set", "dev", veth, "type", "bridge_slave", "bcast_flood", "off"], f"disable broadcast flooding on {veth}"),
        ]
        for cmd, description in steps:
            result = subprocess.run(cmd, capture_output=True, text=True)
            if result.returncode != 0:
                print(f"{RED}Error: could not {description}{RESET}")
                print(result.stderr.strip())
                return
        print(f"{GREEN}Veth {veth} attached to bridge br_{vpc_name} (up, flooding off).{RESET}")


def enable_forwarding_between_bridges(vpc1_name, vpc2_name, vpc1_cidrs, vpc2_cidrs):
    """Insert ACCEPT rules (above the isolation DROP rules) for every allowed CIDR pair, both directions.
    Returns the rules so they can be stored with the peering and removed on unpeer."""
    rules = []
    for cidr1 in vpc1_cidrs:
        for cidr2 in vpc2_cidrs:
            for in_vpc, out_vpc, src, dst in ((vpc1_name, vpc2_name, cidr1, cidr2), (vpc2_name, vpc1_name, cidr2, cidr1)):
                spec = ["-i", f"br_{in_vpc}", "-o", f"br_{out_vpc}", "-s", src, "-d", dst, "-j", "ACCEPT"]
                # vpc_name=None: these rules belong to the peering, not to one VPC
                if add_iptables_rule(None, "filter", "FORWARD", spec, insert=True):
                    print(f"{GREEN}Peering rule: {src} ({in_vpc}) -> {dst} ({out_vpc}) allowed{RESET}")
                    rules.append({"table": "filter", "chain": "FORWARD", "spec": spec})
    return rules


def add_static_routes(vpc1_name, vpc2_name, vpc1_cidrs, vpc2_cidrs):
    """In every subnet covered by the allowed CIDRs, add a route to the peer's allowed CIDRs via the
    subnet's gateway. Returns the routes so they can be removed on unpeer."""
    state = load_state()
    routes = []
    for local_vpc, local_cidrs, remote_cidrs in ((vpc1_name, vpc1_cidrs, vpc2_cidrs), (vpc2_name, vpc2_cidrs, vpc1_cidrs)):
        for subnet_name, subnet in state["vpcs"][local_vpc]["subnets"].items():
            subnet_net = ipaddress.ip_network(subnet["cidr"])
            if not any(subnet_net.overlaps(ipaddress.ip_network(c)) for c in local_cidrs):
                continue
            gateway = subnet["gateway"].split("/")[0]
            for remote_cidr in remote_cidrs:
                result = subprocess.run(["ip", "netns", "exec", subnet["namespace"], "ip", "route", "replace", remote_cidr, "via", gateway], capture_output=True, text=True)
                if result.returncode != 0:
                    print(f"{RED}Error adding route {remote_cidr} via {gateway} in {subnet['namespace']}{RESET}")
                    print(result.stderr.strip())
                    continue
                print(f"{GREEN}Route {remote_cidr} via {gateway} added in {subnet['namespace']}{RESET}")
                routes.append({"namespace": subnet["namespace"], "dst": remote_cidr, "via": gateway})
    return routes


def remove_static_routes(routes):
    for route in routes:
        result = subprocess.run(["ip", "netns", "exec", route["namespace"], "ip", "route", "del", route["dst"], "via", route["via"]], capture_output=True, text=True)
        if result.returncode == 0:
            print(f"{GREEN}Route {route['dst']} removed from {route['namespace']}{RESET}")
        else:
            print(f"{YELLOW}Route {route['dst']} in {route['namespace']} already gone.{RESET}")


def remove_peering_rules(rules):
    for rule in rules:
        rule_text = " ".join(rule["spec"])
        if delete_iptables_rule(rule["table"], rule["chain"], rule["spec"]):
            print(f"{GREEN}Peering rule removed: {rule_text}{RESET}")
        else:
            print(f"{YELLOW}Peering rule already gone: {rule_text}{RESET}")
