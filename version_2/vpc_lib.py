from os import name
import os
import re
import sys
import json
import shlex
import hashlib
import ipaddress
import time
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


def add_vpc_to_state(vpc_name, cidr, interface=None):
    state = load_state()
    if vpc_name in state["vpcs"]:
        print(f"{YELLOW}VPC {vpc_name} already recorded in state.{RESET}")
        return
    state["vpcs"][vpc_name] = {
        "cidr": cidr,
        "bridge": f"br_{vpc_name}",
        "interface": interface,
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
    veth_br, veth_ns = subnet_veth_names(vpc_name, subnet_name)
    vpc["subnets"][subnet_name] = {
        "cidr": cidr,
        "ip": ip,
        "gateway": gateway_cidr,
        "namespace": f"{vpc_name}_ns_{subnet_name}",
        "veth_br": veth_br,
        "veth_ns": veth_ns,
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


VPC_NAME_PATTERN = re.compile(r"[A-Za-z0-9-]{1,12}")      # bridge br_<name> must fit 15 characters
SUBNET_NAME_PATTERN = re.compile(r"[A-Za-z0-9-]{1,40}")


def validate_vpc_config(vpc_name, cidr):
    """Problems with a create-vpc request (empty list = fine)."""
    errors = []
    if not VPC_NAME_PATTERN.fullmatch(vpc_name):
        errors.append(f"VPC name {vpc_name!r} must be 1-12 letters, digits or '-' (the bridge br_<name> must fit Linux's 15-character limit)")
    try:
        net = ipaddress.ip_network(cidr, strict=True)
        if net.version != 4:
            errors.append(f"{cidr} is not an IPv4 CIDR")
    except ValueError:
        errors.append(f"{cidr} is not a valid network CIDR (use the network address, e.g. 10.1.0.0/16)")
    return errors


def validate_subnet_config(vpc_name, subnet_name, cidr, ip_cidr, gateway_cidr):
    """Problems with a create-subnet request (empty list = fine)."""
    errors = []
    vpc = get_vpc_from_state(vpc_name)
    if vpc is None:
        return [f"VPC {vpc_name} does not exist. Create it first with create-vpc."]
    if not SUBNET_NAME_PATTERN.fullmatch(subnet_name):
        errors.append(f"Subnet name {subnet_name!r} must be 1-40 letters, digits or '-'")
    try:
        net = ipaddress.ip_network(cidr, strict=True)
    except ValueError:
        return errors + [f"{cidr} is not a valid network CIDR (use the network address, e.g. 10.1.1.0/24)"]
    if not net.subnet_of(ipaddress.ip_network(vpc["cidr"], strict=False)):
        errors.append(f"Subnet {cidr} is not inside VPC {vpc_name} ({vpc['cidr']})")

    existing = vpc["subnets"].get(subnet_name)
    if existing and (existing["cidr"], existing["ip"], existing["gateway"]) != (cidr, ip_cidr, gateway_cidr):
        errors.append(f"Subnet {subnet_name} already exists with different settings ({existing['cidr']}, IP {existing['ip']}, gateway {existing['gateway']}) — delete it first to change them")
    for other_name, other in vpc["subnets"].items():
        if other_name != subnet_name and net.overlaps(ipaddress.ip_network(other["cidr"])):
            errors.append(f"Subnet {cidr} overlaps subnet {other_name} ({other['cidr']}) — subnet CIDRs must be unique")

    addresses = {}
    for label, value in (("first_usable_ip", ip_cidr), ("gateway_cidr", gateway_cidr)):
        try:
            interface = ipaddress.ip_interface(value)
        except ValueError:
            errors.append(f"{label} {value!r} is not a valid IP with prefix (e.g. 10.1.1.10/24)")
            continue
        if "/" not in value or interface.network.prefixlen != net.prefixlen:
            errors.append(f"{label} {value} must carry the subnet's prefix /{net.prefixlen}")
        if interface.ip not in net:
            errors.append(f"{label} {value} is not inside subnet {cidr}")
        elif net.prefixlen < 31 and interface.ip in (net.network_address, net.broadcast_address):
            errors.append(f"{label} {value} is the subnet's network or broadcast address")
        addresses[label] = interface.ip
    if len(addresses) == 2 and addresses["first_usable_ip"] == addresses["gateway_cidr"]:
        errors.append("first_usable_ip and gateway_cidr must be different addresses")
    return errors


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
    """Returns True if the bridge exists afterwards."""
    if link_exists(f"br_{name}"):
        print(f"{YELLOW}Bridge br_{name} already exists.{RESET}")
        return True
    result = subprocess.run(["ip", "link", "add", "name", f"br_{name}", "type", "bridge"], capture_output=True, text=True)
    if result.returncode != 0:
        print(f"{RED}Error creating bridge br_{name}{RESET}")
        print(result.stderr.strip())
        return False
    print(f"{GREEN}Bridge {BLUE}br_{name}{RESET} {GREEN}created.{RESET}")
    return True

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

def _ip_on_interface(ip_cidr, interface, ns_name=None):
    """True if this address/prefix is already on the interface (optionally inside a namespace)."""
    cmd = (["ip", "netns", "exec", ns_name] if ns_name else []) + ["ip", "-o", "-4", "addr", "show", "dev", interface]
    result = subprocess.run(cmd, capture_output=True, text=True)
    return f" {ip_cidr} " in result.stdout

def add_cidr_to_bridge(name, cidr):
    if _ip_on_interface(cidr, f"br_{name}"):
        print(f"{YELLOW}Bridge br_{name} already has IP {cidr}.{RESET}")
        return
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
    """Returns True if the namespace exists afterwards."""
    ns_name = f"{vpc_name}_ns_{subnet_name}"
    if namespace_exists(ns_name):   # exact match (vpc1_ns_subnet1 is not vpc1_ns_subnet10)
        print(f"{YELLOW}Network namespace {ns_name} already exists.{RESET}")
        return True
    print(f"Creating subnet {subnet_name} with CIDR {cidr}")
    result = subprocess.run(["ip", "netns", "add", ns_name], capture_output=True, text=True)
    if result.returncode != 0:
        print(f"{RED}Error creating network namespace {ns_name}{RESET}")
        print(result.stderr.strip())
        return False
    print(f"{GREEN}Network namespace {ns_name} created.{RESET}")
    return True

def subnet_veth_names(vpc_name, subnet_name):
    """Names of the subnet's veth ends: (bridge side, namespace side).
    Built from a short hash of 'vpc/subnet' so they are unique for every subnet and always fit
    the 15-character interface-name limit, whatever the VPC and subnet are called."""
    digest = hashlib.sha1(f"{vpc_name}/{subnet_name}".encode()).hexdigest()[:10]
    return f"vb{digest}", f"vn{digest}"

def create_veth_pair(vpc_name, subnet_name):
    """Returns True if the veth pair exists afterwards (either end may already be inside the namespace)."""
    veth_br, veth_ns = subnet_veth_names(vpc_name, subnet_name)
    if link_exists(veth_br):
        print(f"{YELLOW}Veth pair {veth_br} <-> {veth_ns} already exists.{RESET}")
        return True
    result = subprocess.run(["ip", "link", "add", veth_br, "type", "veth", "peer", "name", veth_ns], capture_output=True, text=True)
    if result.returncode != 0:
        print(f"{RED}Error creating veth pair {veth_br} <-> {veth_ns}{RESET}")
        print(result.stderr.strip())
        return False
    print(f"{GREEN}Veth pair {BLUE}{veth_br}{RESET} <-> {BLUE}{veth_ns}{RESET} {GREEN}created.{RESET}")
    return True

def connect_veth_to_bridge(vpc_name, subnet_name):
    veth_br, _ = subnet_veth_names(vpc_name, subnet_name)
    master = f"/sys/class/net/{veth_br}/master"
    if os.path.exists(master) and os.path.basename(os.readlink(master)) == f"br_{vpc_name}":
        print(f"{YELLOW}Veth {veth_br} is already connected to bridge br_{vpc_name}.{RESET}")
        return True
    result = subprocess.run(["ip", "link", "set", veth_br, "master", f"br_{vpc_name}"], capture_output=True, text=True)
    if result.returncode != 0:
        print(f"{RED}Error connecting {veth_br} to bridge br_{vpc_name}{RESET}")
        print(result.stderr.strip())
        return False
    print(f"{GREEN}Veth {veth_br} connected to bridge br_{vpc_name}.{RESET}")
    return True

def bring_veth_peer_connected_to_bridge_up(vpc_name, subnet_name):
    veth_br, _ = subnet_veth_names(vpc_name, subnet_name)
    result = subprocess.run(["ip", "link", "set", veth_br, "up"], capture_output=True, text=True)
    if result.returncode != 0:
        print(f"{RED}Error bringing {veth_br} up{RESET}")
        print(result.stderr.strip())
        return False
    print(f"{GREEN}Veth {veth_br} is now up.{RESET}")
    return True

def connect_veth_peer_to_namespace(vpc_name, subnet_name):
    _, veth_ns = subnet_veth_names(vpc_name, subnet_name)
    ns_name = f"{vpc_name}_ns_{subnet_name}"
    inside = subprocess.run(["ip", "netns", "exec", ns_name, "ip", "link", "show", veth_ns], capture_output=True, text=True)
    if inside.returncode == 0:
        print(f"{YELLOW}Veth {veth_ns} is already in namespace {ns_name}.{RESET}")
        return True
    result = subprocess.run(["ip", "link", "set", veth_ns, "netns", ns_name], capture_output=True, text=True)
    if result.returncode != 0:
        print(f"{RED}Error moving {veth_ns} into namespace {ns_name}{RESET}")
        print(result.stderr.strip())
        return False
    print(f"{GREEN}Veth {veth_ns} moved into namespace {ns_name}.{RESET}")
    return True

def bring_veth_peer_ns_up(vpc_name, subnet_name):
    _, veth_ns = subnet_veth_names(vpc_name, subnet_name)
    ns_name = f"{vpc_name}_ns_{subnet_name}"
    for interface in (veth_ns, "lo"):   # loopback too, so apps in the subnet can talk to themselves
        result = subprocess.run(["ip", "netns", "exec", ns_name, "ip", "link", "set", interface, "up"], capture_output=True, text=True)
        if result.returncode != 0:
            print(f"{RED}Error bringing {interface} up in namespace {ns_name}{RESET}")
            print(result.stderr.strip())
            return False
    print(f"{GREEN}Veth {veth_ns} and loopback are up in namespace {ns_name}.{RESET}")
    return True

def assign_ip_to_veth_peer_ns(vpc_name, subnet_name, cidr):
    _, veth_ns = subnet_veth_names(vpc_name, subnet_name)
    ns_name = f"{vpc_name}_ns_{subnet_name}"
    if _ip_on_interface(cidr, veth_ns, ns_name):
        print(f"{YELLOW}IP {cidr} is already on {veth_ns} in {ns_name}.{RESET}")
        return True
    result = subprocess.run(["ip", "netns", "exec", ns_name, "ip", "addr", "add", cidr, "dev", veth_ns], capture_output=True, text=True)
    if result.returncode != 0:
        print(f"{RED}Error assigning IP {cidr} to {veth_ns} in namespace {ns_name}{RESET}")
        print(result.stderr.strip())
        return False
    print(f"{GREEN}IP {BLUE}{cidr}{RESET} {GREEN}assigned to {veth_ns} in namespace {ns_name}.{RESET}")
    return True

def configure_default_route(vpc_name, subnet_name, gateway_cidr):
    gateway = gateway_cidr.split("/")[0]  # Extract the gateway IP from the CIDR
    ns_name = f"{vpc_name}_ns_{subnet_name}"
    # 'replace' adds the route, or leaves it as is if it is already there
    result = subprocess.run(["ip", "netns", "exec", ns_name, "ip", "route", "replace", "default", "via", gateway], capture_output=True, text=True)
    if result.returncode != 0:
        print(f"{RED}Error configuring default route in namespace {ns_name} via gateway {gateway}{RESET}")
        print(result.stderr.strip())
        return False
    print(f"{GREEN}Default route in namespace {ns_name} via gateway {gateway}.{RESET}")
    return True

def add_default_route_to_bridge(vpc_name, gateway_cidr):
    if _ip_on_interface(gateway_cidr, f"br_{vpc_name}"):
        print(f"{YELLOW}Gateway {gateway_cidr} is already on bridge br_{vpc_name}.{RESET}")
        return True
    result = subprocess.run(["ip", "addr", "add", gateway_cidr, "dev", f"br_{vpc_name}"], capture_output=True, text=True)
    if result.returncode != 0:
        print(f"{RED}Error adding gateway {gateway_cidr} to bridge br_{vpc_name}{RESET}")
        print(result.stderr.strip())
        return False
    print(f"{GREEN}Gateway {BLUE}{gateway_cidr}{RESET} {GREEN}added to bridge br_{vpc_name}.{RESET}")
    return True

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
    """Veths that follow vpcctl's peering naming convention (pv<hash>a / pv<hash>b; older versions used p_<vpc1>_<vpc2>)."""
    result = subprocess.run(["ip", "-o", "link", "show", "type", "veth"], capture_output=True, text=True)
    names = [line.split(":")[1].strip().split("@")[0] for line in result.stdout.splitlines() if line.strip()]
    return [name for name in names if name.startswith("p_") or re.fullmatch(r"pv[0-9a-f]{10}[ab]", name)]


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

def identify_host_internet_facing_interface(vpc_name=None):
    """The interface the VPC uses for internet access (INTERNET_INTERFACE).
    A VPC remembers the interface it was created with (create-vpc --interface, or the one detected then);
    otherwise it is detected from the host's default route."""
    vpc = get_vpc_from_state(vpc_name) if vpc_name else None
    if vpc and vpc.get("interface"):
        return vpc["interface"]
    result = subprocess.run(["ip", "route", "show", "default"], capture_output=True, text=True)
    tokens = result.stdout.split()
    if result.returncode != 0 or "dev" not in tokens:
        print(f"{YELLOW}No default route found. Cannot identify internet-facing interface (use create-vpc --interface).{RESET}")
        return None
    interface = tokens[tokens.index("dev") + 1]   # 'default via 172.17.0.1 dev eth0 ...' or 'default dev wg0 ...'
    print(f"{GREEN}Host's internet-facing interface identified: {BLUE}{interface}{RESET}")
    return interface
    
def configure_ip_masquerading(public_subnet_cidr):
    # Enable IP masquerading for the specified subnet
    vpc_name, _ = find_subnet_by_cidr(public_subnet_cidr)
    host_interface = identify_host_internet_facing_interface(vpc_name)
    if not host_interface:
        print(f"{RED}Cannot configure IP masquerading without identifying the host's internet-facing interface.{RESET}")
        return
    if vpc_name is None:
        print(f"{YELLOW}No subnet with CIDR {public_subnet_cidr} in state — the NAT rule will not be removed automatically on delete.{RESET}")
    if add_iptables_rule(vpc_name, "nat", "POSTROUTING", ["-s", public_subnet_cidr, "-o", host_interface, "-j", "MASQUERADE"]):
        print(f"{GREEN}IP masquerading configured for {public_subnet_cidr} via {host_interface}{RESET}")
    else:
        print(f"{RED}Error configuring IP masquerading for {public_subnet_cidr} via {host_interface}{RESET}")

def enable_forwarding_between_bridge_and_external_interface(bridge_name):
    host_interface = identify_host_internet_facing_interface(bridge_name)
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
    host_interface = identify_host_internet_facing_interface(find_subnet_by_cidr(subnet_cidr)[0])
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
    vpc_name, _ = find_subnet_by_cidr(subnet_cidr)
    host_interface = identify_host_internet_facing_interface(vpc_name) if vpc_name else None
    if not host_interface or vpc_name is None:
        print(f"{RED}Cannot allow internet for {subnet_cidr}: {'no subnet with this CIDR in state' if vpc_name is None else 'no internet-facing interface'}.{RESET}")
        return
    spec = ["-i", f"br_{vpc_name}", "-o", host_interface, "-s", subnet_cidr, "-j", "ACCEPT"]
    if add_iptables_rule(vpc_name, "filter", "FORWARD", spec, insert=True):
        print(f"{GREEN}Internet forwarding allowed for {subnet_cidr} (br_{vpc_name} -> {host_interface}){RESET}")

def block_subnet_internet(subnet_cidr):
    """Remove a subnet's internet ACCEPT so the VPC's default DROP applies to it again."""
    vpc_name, _ = find_subnet_by_cidr(subnet_cidr)
    host_interface = identify_host_internet_facing_interface(vpc_name) if vpc_name else None
    if not host_interface or vpc_name is None:
        print(f"{RED}Cannot block internet for {subnet_cidr}: {'no subnet with this CIDR in state' if vpc_name is None else 'no internet-facing interface'}.{RESET}")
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


WWW_DIR = "/tmp/vpcctl_www"   # one folder per subnet holding the page its web server serves


def listening_tcp_ports(ns_name):
    """TCP ports something is listening on inside a namespace."""
    result = subprocess.run(["ip", "netns", "exec", ns_name, "ss", "-ltnH"], capture_output=True, text=True)
    ports = set()
    for line in result.stdout.splitlines():
        fields = line.split()
        if len(fields) >= 4 and fields[3].rsplit(":", 1)[-1].isdigit():
            ports.add(int(fields[3].rsplit(":", 1)[-1]))
    return sorted(ports)


def deploy_webserver(vpc_name, subnet_name, port=8080):
    """Start a Python HTTP server inside the subnet that serves a page naming the subnet.
    Returns True if a server is listening on the port afterwards."""
    vpc = get_vpc_from_state(vpc_name)
    subnet = vpc["subnets"].get(subnet_name) if vpc else None
    if subnet is None:
        print(f"{RED}Subnet {subnet_name} does not exist in VPC {vpc_name}.{RESET}")
        return False
    if not 1 <= int(port) <= 65535:
        print(f"{RED}Port {port} is not between 1 and 65535.{RESET}")
        return False
    ns_name, ip = subnet["namespace"], subnet["ip"].split("/")[0]
    if int(port) in listening_tcp_ports(ns_name):
        print(f"{YELLOW}Something is already listening on port {port} in {ns_name} — not starting another server.{RESET}")
        return True

    # serve a page of its own (not the current directory, which would expose the project files)
    site = os.path.join(WWW_DIR, ns_name)
    os.makedirs(site, exist_ok=True)
    with open(os.path.join(site, "index.html"), "w") as f:
        f.write(f"<h1>vpcctl web server</h1>\n<p>VPC: {vpc_name}<br>Subnet: {subnet_name} ({subnet['cidr']}, {subnet['type']})"
                f"<br>Address: {ip}:{port}</p>\n")

    process = subprocess.Popen(
        ["ip", "netns", "exec", ns_name, "python3", "-m", "http.server", str(port), "--bind", "0.0.0.0", "--directory", site],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)   # keeps running after vpcctl exits
    for _ in range(30):
        if int(port) in listening_tcp_ports(ns_name):
            print(f"{GREEN}✓ Web server deployed in {ns_name}: {BLUE}http://{ip}:{port}{RESET} {GREEN}(PID {process.pid}){RESET}")
            return True
        if process.poll() is not None:
            break
        time.sleep(0.1)
    print(f"{RED}Web server in {ns_name} on port {port} failed to start.{RESET}")
    return False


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


## INSPECTION

def _bridge_status(vpc_name):
    path = f"/sys/class/net/br_{vpc_name}/operstate"
    if not os.path.exists(path):
        return f"{RED}missing{RESET}"
    flags = subprocess.run(["ip", "-o", "link", "show", f"br_{vpc_name}"], capture_output=True, text=True).stdout
    return f"{GREEN}up{RESET}" if ",UP" in flags or "<UP" in flags else f"{YELLOW}down{RESET}"


def print_vpc_list():
    state = load_state()
    if not state["vpcs"]:
        print("No VPCs. Create one with: create-vpc --name vpc1 --cidr 10.1.0.0/16")
        return
    print(f"{BOLD}{'VPC':<14}{'CIDR':<18}{'BRIDGE':<20}{'INTERNET':<11}{'SUBNETS':<27}PEERED WITH{RESET}")
    for vpc_name, vpc in state["vpcs"].items():
        types = [sub["type"] for sub in vpc["subnets"].values()]
        subnets = f"{len(types)} ({types.count('public')} public, {types.count('private')} private)"
        peers = [p for peering in state["peerings"] if vpc_name in peering["vpcs"] for p in peering["vpcs"] if p != vpc_name]
        bridge = f"br_{vpc_name} [{_bridge_status(vpc_name)}]"
        bridge += " " * max(1, 20 - len(ANSI_ESCAPE.sub("", bridge)))   # colour codes take no width on screen
        print(f"{vpc_name:<14}{vpc['cidr']:<18}{bridge}{(vpc.get('interface') or '-'):<11}{subnets:<27}{', '.join(peers) or '-'}")


def print_vpc_details(vpc_name):
    """Everything about one VPC, checked live against the system."""
    state = load_state()
    vpc = state["vpcs"].get(vpc_name)
    if vpc is None:
        print(f"{RED}VPC {vpc_name} does not exist.{RESET}")
        return
    print(f"\n{BOLD}{WHITE}VPC {vpc_name}{RESET}  {vpc['cidr']}  bridge br_{vpc_name} [{_bridge_status(vpc_name)}]  "
          f"internet via {vpc.get('interface') or identify_host_internet_facing_interface() or '-'}  created {vpc['created_at']}")

    print(f"{BOLD}  Subnets ({len(vpc['subnets'])}){RESET}")
    if not vpc["subnets"]:
        print("    none")
    for subnet_name, sub in vpc["subnets"].items():
        exists = namespace_exists(sub["namespace"])
        ns_state = f"{GREEN}ok{RESET}" if exists else f"{RED}missing{RESET}"
        kind = f"{GREEN}public{RESET} " if sub["type"] == "public" else f"{YELLOW}private{RESET}"
        ports = listening_tcp_ports(sub["namespace"]) if exists else []
        print(f"    {BOLD}{subnet_name}{RESET}  {sub['cidr']}  {kind}  ip {sub['ip']}  gateway {sub['gateway'].split('/')[0]}")
        print(f"      namespace {sub['namespace']} [{ns_state}]  veth {sub['veth_br']} <-> {sub['veth_ns']}  "
              f"listening on: {', '.join(map(str, ports)) or 'nothing'}")
        sg = sub.get("security_group")
        if sg:
            rules = "; ".join(f"{r['action']} {_describe_sg_rule(r)}" for r in sg["ingress"]) or "no rules"
            print(f"      security group: {rules}; everything else {sg['default']}")
        else:
            print("      security group: none (all ingress allowed)")

    peerings = [p for p in state["peerings"] if vpc_name in p["vpcs"]]
    print(f"{BOLD}  Peerings ({len(peerings)}){RESET}")
    if not peerings:
        print("    none")
    for peering in peerings:
        other = [v for v in peering["vpcs"] if v != vpc_name][0]
        veth_up = link_exists(peering["veths"][0])
        print(f"    with {other}: {', '.join(peering['allowed'][vpc_name])} <-> {', '.join(peering['allowed'][other])}  "
              f"veth {peering['veths'][0]} [{GREEN + 'ok' if veth_up else RED + 'missing'}{RESET}]")

    print(f"{BOLD}  Host iptables rules ({len(vpc['iptables_rules'])}){RESET}")
    for rule in vpc["iptables_rules"]:
        present = _iptables(rule["table"], "-C", rule["chain"], rule["spec"]).returncode == 0
        mark = f"{GREEN}✓{RESET}" if present else f"{RED}✗ missing{RESET}"
        print(f"    {mark} -t {rule['table']} {rule['chain']} {' '.join(rule['spec'])}")
    print()


## VPC PEERING
# Both bridges live on the same host, so cross-VPC packets are routed by the host
# (subnet -> its gateway on br_<vpc1> -> br_<vpc2> -> subnet). What actually allows or blocks them
# is iptables: each VPC has an isolation DROP rule (see isolate_vpc), and peering inserts ACCEPT
# rules above it for the allowed CIDR pairs only. The veth pair links the two bridges as the
# brief asks; flooding is turned off on its ports so broadcasts/ARP do not leak between the VPCs.

def peering_veth_names(vpc1_name, vpc2_name):
    """Names of the two ends of the peering veth: (vpc1 side, vpc2 side).
    A short hash of the pair keeps them unique and within the 15-character limit."""
    digest = hashlib.sha1("|".join(sorted([vpc1_name, vpc2_name])).encode()).hexdigest()[:10]
    first, second = f"pv{digest}a", f"pv{digest}b"
    return (first, second) if vpc1_name <= vpc2_name else (second, first)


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
