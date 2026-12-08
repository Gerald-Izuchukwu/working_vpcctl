# vpcctl — Code Guide

This guide explains **every file and every function** in the project: what it does, how it does it
(which Linux command it runs), where it is defined (`vpc_lib.py` or `vpc.py`), and who calls it.
It is written so you can read it once, understand the whole tool, and explain it to someone else.

---

## Contents

1. [The big picture](#1-the-big-picture)
2. [How the two Python files work together](#2-how-the-two-python-files-work-together)
3. [The files in the project](#3-the-files-in-the-project)
4. [Naming conventions (what everything is called on the system)](#4-naming-conventions)
5. [The state file (`vpcctl_state.json`)](#5-the-state-file-vpcctl_statejson)
6. [Every iptables rule vpcctl creates](#6-every-iptables-rule-vpcctl-creates)
7. [`vpc.py` — the commands and their functions](#7-vpcpy--the-commands-and-their-functions)
8. [`vpc_lib.py` — every building-block function, section by section](#8-vpc_libpy--every-building-block-function)
9. [The other files: `colors.py`, `cleanup.sh`, `demo.sh`, `Makefile`, `policies/`, `commands.txt`](#9-the-other-files)
10. [Walkthroughs: what happens when you run a command](#10-walkthroughs)
11. [Known quirks and leftovers](#11-known-quirks-and-leftovers)
12. [Glossary (for explaining to others)](#12-glossary)
13. [Version 2: the declarative config (`version_2/`)](#13-version-2-the-declarative-config-version_2)

---

## 1. The big picture

`vpcctl` builds a miniature cloud network (like an AWS VPC) on **one Linux machine**, using only
tools that come with Linux: `ip`, `bridge`, `iptables`, `sysctl`.

| Cloud idea | How vpcctl builds it on Linux |
|---|---|
| **VPC** | A Linux **bridge** called `br_<vpc>` (a virtual switch), with the VPC's CIDR on it |
| **Subnet** | A **network namespace** called `<vpc>_ns_<subnet>` (a separate, isolated network stack, like a tiny computer) |
| **Cable from subnet to VPC router** | A **veth pair**: two virtual network cards joined by a virtual cable. One end sits on the bridge, the other end inside the namespace |
| **Router / gateway** | The host itself. Each subnet's gateway IP (e.g. `10.1.1.1`) is put on the bridge, and each namespace's default route points at it |
| **Internet gateway / NAT gateway** | An iptables **MASQUERADE** rule: traffic from a public subnet leaves through the host's internet interface with the host's IP |
| **Public vs private subnet** | Public = allowed to the internet + NAT + reachable from the host. Private = none of that (the default) |
| **VPC isolation** | An iptables **DROP** rule per VPC: traffic from one VPC bridge to another is dropped |
| **VPC peering** | A veth pair between the two bridges + iptables **ACCEPT** rules for only the CIDRs you allow + static routes |
| **Security group** | iptables rules **inside the subnet's namespace**, built from a JSON policy file |

Picture of a running setup:

```
                         Internet
                            │
                     eth0 (INTERNET_INTERFACE)
                            │
   ┌─────────────────────── HOST (the router) ────────────────────────────────┐
   │   iptables: isolation, NAT, internet allow/deny, peering, host-block     │
   │                                                                          │
   │     br_vpc1  (10.1.0.0/16, gateways 10.1.1.1, 10.1.2.1)     br_vpc2 ...  │
   │      │   │                          ┊ peering veth (only if peered) ┊    │
   │  vb… │   │ vb…                                                           │
   │      │   │                                                               │
   │  ┌───┴─┐ ┌┴──────┐                                                       │
   │  │ vn… │ │ vn…   │   ← namespace side of each veth                        │
   │  │vpc1_ns_public │   10.1.1.10, default route via 10.1.1.1               │
   │  │     │ │vpc1_ns_private  10.1.2.10, default route via 10.1.2.1         │
   │  └─────┘ └───────┘   (each namespace can have its own security group)    │
   └──────────────────────────────────────────────────────────────────────────┘
```

**Important to understand:** all bridges live on the same host, so the host routes every packet
between subnets and VPCs. That is why **iptables decides what is allowed**: isolation, peering,
internet access and host access are all iptables rules on the host. Security groups are iptables
rules inside each namespace.

---

## 2. How the two Python files work together

The code follows one pattern throughout:

- **`vpc_lib.py` = building blocks.** Each function does *one* small job, usually one Linux
  command (create a bridge, add an IP, add an iptables rule, save the state file…).
- **`vpc.py` = the command line and the recipes.** It reads what you typed, then calls the
  building blocks from `vpc_lib.py` in the right order.

`vpc.py` gets the building blocks with one big import at the top:

```python
from vpc_lib import (
    create_bridge,
    pin_bridge_mac,
    ...
)
```

So when this guide says *"defined in `vpc_lib.py`, called by `create_vpc` in `vpc.py`"*, it means
the function's code lives in `vpc_lib.py`, it is imported into `vpc.py`, and `vpc.py`'s
`create_vpc` calls it.

The flow of every command:

```
you type:  sudo python3 vpc.py create-vpc --name vpc1 --cidr 10.1.0.0/16
              │
              ▼
vpc.py  main()            argparse reads "create-vpc", --name, --cidr
              │            setup_logging() starts copying output to vpcctl.log
              ▼
vpc.py  create_vpc()      the recipe: validate, then call building blocks in order
              │
              ▼
vpc_lib.py  create_bridge(), add_vpc_to_state(), isolate_vpc(), ...
              │
              ▼
Linux:  ip link add br_vpc1 type bridge;  iptables -I FORWARD ...;  write vpcctl_state.json
```

Every building block runs Linux commands with `subprocess.run([...], capture_output=True, text=True)`
and checks `returncode` (0 = success). Output is printed in colour (green = done, yellow = already
there / nothing to do, red = error).

---

## 3. The files in the project

| File | What it is |
|---|---|
| `vpc.py` | The CLI. Defines every command (`create-vpc`, `delete`, `peer-vpc`, …) and the recipe functions that run them. **Run this.** |
| `vpc_lib.py` | The library of building-block functions that `vpc.py` imports. |
| `colors.py` | Colour codes for terminal output (green/red/yellow…). |
| `cleanup.sh` | Tears down everything vpcctl created, then verifies nothing is left. |
| `demo.sh` | Runs every scenario from end to end, checks each result (✅/❌), then cleans up. |
| `Makefile` | Shortcuts: `make deps`, `make check`, `make demo`, `make list`, `make show`, `make clean`. |
| `policies/web_subnet.json` | Example security group:  allow tcp/80, deny tcp/22. |
| `policies/strict_multi.json` | Example security group for two subnets, default deny, source rule, port range, ICMP. |
| `commands.txt` | Your notes: example commands for every step. |
| `CODE_GUIDE.md` | This file. |
| `.gitignore` | Keeps generated files (state, log, `__pycache__`) out of git. |

Files **created while vpcctl runs** (not in git):

| File | Created by | What it holds |
|---|---|---|
| `vpcctl_state.json` | `save_state()` | Everything vpcctl built: VPCs, subnets, rules, peerings, security groups |
| `vpcctl.log` | `setup_logging()` | Timestamped history of every command and its output |
| `/tmp/vpcctl_www/<namespace>/index.html` | `deploy_webserver()` | The page each test web server serves |

---

## 4. Naming conventions

Linux interface names can be **at most 15 characters**. vpcctl names things like this:

| Thing | Name | Example | Built by |
|---|---|---|---|
| VPC bridge | `br_<vpc>` | `br_vpc1` | `create_bridge()` |
| Subnet namespace | `<vpc>_ns_<subnet>` | `vpc1_ns_subnet1` | `create_namespace()` |
| Subnet veth, bridge side | `vb` + 10 hex characters | `vb01c0783ac3` | `subnet_veth_names()` |
| Subnet veth, namespace side | `vn` + the same 10 characters | `vn01c0783ac3` | `subnet_veth_names()` |
| Peering veth ends | `pv` + 10 hex + `a` / `b` | `pvf72df3489ea` / `pvf72df3489eb` | `peering_veth_names()` |
| Security group chain (inside a namespace) | `VPCCTL_SG` | | `apply_security_group()` |

**Why the veth names are hashes:** the 10 characters are the start of a SHA-1 hash of
`"vpc/subnet"` (or of the two VPC names for peering). This makes every name unique and short no
matter how long the VPC or subnet names are. The older readable names (`vpc1veth_sub1br`) broke:
`subnet10` and `subnet20` both became `sub0`, and long VPC names did not fit. To see which veth
belongs to which subnet, run `vpc.py show`.

**Name rules** (checked by `validate_vpc_config` / `validate_subnet_config`):
- VPC name: 1–12 letters, digits or `-` (so `br_<name>` fits in 15 characters).
- Subnet name: 1–40 letters, digits or `-`.
- No underscores, because `_ns_` is used to recognise vpcctl's namespaces.

---

## 5. The state file (`vpcctl_state.json`)

vpcctl remembers what it built in a JSON file next to the scripts. It is what makes delete,
inspection and "run it twice safely" possible. Example with one VPC, one public subnet with a
security group, and one peering:

```json
{
  "vpcs": {
    "vpc1": {
      "cidr": "10.1.0.0/16",
      "bridge": "br_vpc1",
      "interface": "eth0",
      "created_at": "2026-12-07T19:04:41",
      "subnets": {
        "subnet1": {
          "cidr": "10.1.1.0/24",
          "ip": "10.1.1.10/24",
          "gateway": "10.1.1.1/24",
          "namespace": "vpc1_ns_subnet1",
          "veth_br": "vb01c0783ac3",
          "veth_ns": "vn01c0783ac3",
          "type": "public",
          "created_at": "2026-12-07T19:04:42",
          "security_group": {
            "default": "allow",
            "ingress": [{"port": 80, "protocol": "tcp", "action": "allow"},
                        {"port": 22, "protocol": "tcp", "action": "deny"}]
          }
        }
      },
      "iptables_rules": [
        {"table": "filter", "chain": "FORWARD", "spec": ["-i", "br_vpc1", "-o", "br_vpc1", "-j", "ACCEPT"]}
      ]
    }
  },
  "peerings": [
    {
      "vpcs": ["vpc1", "vpc2"],
      "veths": ["pvf72df3489ea", "pvf72df3489eb"],
      "allowed": {"vpc1": ["10.1.1.0/24"], "vpc2": ["10.2.1.0/24"]},
      "rules":  [{"table": "filter", "chain": "FORWARD", "spec": ["-i", "br_vpc1", "-o", "br_vpc2", "-s", "10.1.1.0/24", "-d", "10.2.1.0/24", "-j", "ACCEPT"]}],
      "routes": [{"namespace": "vpc1_ns_subnet1", "dst": "10.2.1.0/24", "via": "10.1.1.1"}]
    }
  ]
}
```

- `iptables_rules` lists every host rule belonging to that VPC, so delete knows exactly what to remove.
- Peerings live at the top level, once per pair, with their own rules and routes.
- The file is written safely: `save_state()` writes `vpcctl_state.json.tmp` first, then renames it,
  so a crash can never leave a half-written file.

---

## 6. Every iptables rule vpcctl creates

**On the host** (`X` = the VPC name, `IF` = its internet interface, e.g. `eth0`):

| # | Chain | Rule | Purpose | Added by | When |
|---|---|---|---|---|---|
| 1 | FORWARD (top, `-I`) | `-i br_X -o br_X -j ACCEPT` | Subnets in the same VPC may talk | `allow_intra_bridge_forwarding` | create-vpc |
| 2 | FORWARD (top, `-I`) | `-i br_X -o br_+ ! -d <VPC CIDR> -j DROP` | **Isolation**: drop traffic to any other VPC bridge (`br_+` = any name starting `br_`) | `isolate_vpc` | create-vpc |
| 3 | FORWARD (end, `-A`) | `-i IF -o br_X -m state --state ESTABLISHED,RELATED -j ACCEPT` | Let replies from the internet come back | `enable_forwarding_between_bridge_and_external_interface` | create-vpc |
| 4 | FORWARD (end, `-A`) | `-i br_X -o IF -j DROP` | **Default: no internet** for the VPC | same as above | create-vpc |
| 5 | OUTPUT (end, `-A`) | `-o br_X -d <subnet> -m state --state NEW -j DROP` | **Private subnet**: the host cannot open connections into it | `block_host_access` | create-subnet, enable-private-subnet |
| 6 | FORWARD (top, `-I`) | `-i br_X -o IF -s <subnet> -j ACCEPT` | **Public subnet**: allowed to the internet (sits above rule 4) | `allow_subnet_internet` | enable-public-subnet |
| 7 | nat POSTROUTING | `-s <subnet> -o IF -j MASQUERADE` | **NAT**: public subnet's traffic leaves with the host's IP | `configure_ip_masquerading` | enable-public-subnet |
| 8 | FORWARD (top, `-I`) | `-i br_A -o br_B -s <allowed A> -d <allowed B> -j ACCEPT` (+ the reverse) | **Peering**: allowed CIDR pairs only (above rule 2) | `enable_forwarding_between_bridges` | peer-vpc |

Rules 1–7 are recorded under the VPC in the state file. Rule 8 is recorded in the peering entry.

**Why "top" or "end" matters:** iptables checks rules from top to bottom and the first match wins.
ACCEPTs that make exceptions (rules 6 and 8) are always inserted at the top, and the default DROP
(rule 4) is always appended at the end. So the order stays correct however many times commands are
re-run. Rule 2 does not depend on order at all, because of its `! -d <own CIDR>` part.

**Inside a subnet's namespace** (security groups, from `apply_security_group`):

```
INPUT:      -j VPCCTL_SG                       (jump to our chain, inserted at position 1)
VPCCTL_SG:  -i lo -j ACCEPT                     (the subnet talking to itself)
            -m state --state ESTABLISHED,RELATED -j ACCEPT   (replies to connections it opened)
            <one rule per policy entry, in file order: -p tcp --dport 80 [-s CIDR] -j ACCEPT|DROP>
            -j RETURN   (default "allow": hand back to INPUT, which accepts)
         or -j DROP     (default "deny")
```

---

## 7. `vpc.py` — the commands and their functions

### 7.1 Command → function map

| Command | Function in `vpc.py` | Main `vpc_lib.py` functions it uses |
|---|---|---|
| `create-vpc --name --cidr [--interface]` | `create_vpc` | `validate_vpc_config`, `find_overlapping_vpc`, `enable_ip_forwarding`, `create_bridge`, `pin_bridge_mac`, `add_vpc_to_state`, `add_cidr_to_bridge`, `bring_bridge_up`, `allow_intra_bridge_forwarding`, `isolate_vpc`, `enable_forwarding_between_bridge_and_external_interface` |
| `create-subnet --vpc --name --cidr --first_usable_ip --gateway_cidr` | `create_subnet` | `validate_subnet_config`, `create_namespace`, `create_veth_pair`, `connect_veth_to_bridge`, `bring_veth_peer_connected_to_bridge_up`, `connect_veth_peer_to_namespace`, `bring_veth_peer_ns_up`, `assign_ip_to_veth_peer_ns`, `add_default_route_to_bridge`, `configure_default_route`, `add_subnet_to_state`, `block_host_access` |
| `enable-public-subnet --cidr [--subnet --test_ip]` | `enable_public_subnet` | `allow_subnet_internet`, `allow_host_access`, `configure_ip_masquerading`, `set_subnet_type`, `test_public_subnet_connectivity` |
| `enable-private-subnet --cidr [--subnet --test_ip]` | `enable_private_subnet` | `block_subnet_internet`, `block_host_access`, `disable_ip_masquerading`, `set_subnet_type`, `test_private_subnet_connectivity` |
| `deploy-webserver --vpc_name --subnet_name --port` | `automating_server_deployment` | `deploy_webserver` |
| `test-connectivity --subnet1 --subnet2 --test_ip` | `test_subnet_connectivity` | `test_connectivity_between_subnets` |
| `test-isolation --from_subnet --target_ip` | `test_isolation` | `test_vpc_isolation` |
| `test-port --from_subnet --target_ip --port [--expect]` | `test_port` | `test_port_access` |
| `peer-vpc --vpc1 --vpc2 [--vpc1_allow …] [--vpc2_allow …]` | `vpc_peering` | `create_vpcs_veth_peer`, `attach_veth_to_bridges`, `enable_forwarding_between_bridges`, `add_static_routes`, `add_peering_to_state` |
| `unpeer-vpc --vpc1 --vpc2` | `vpc_unpeering` | `remove_peering_rules`, `remove_static_routes`, `delete_link`, `remove_peering_from_state` |
| `apply-policy --file` | `apply_policy` | `load_policy_file`, `apply_security_group`, `set_subnet_security_group` |
| `remove-policy --cidr` | `remove_policy` | `remove_security_group`, `set_subnet_security_group` |
| `list` | `list_vpcs` | `print_vpc_list` |
| `show [--vpc]` | `show_vpcs` | `print_vpc_details` |
| `delete --vpc NAME --subnet NAME` | `delete_subnet` | `remove_vpc_iptables_rules`, `purge_leftover_iptables_rules`, `delete_namespace`, `delete_link`, `remove_gateway_from_bridge`, `remove_subnet_from_state` |
| `delete --vpc NAME` | `delete_vpc` | `vpc_unpeering`, `delete_subnet`, `list_vpc_namespaces`, `delete_namespace`, `get_bridge_cidr`, `remove_vpc_iptables_rules`, `purge_leftover_iptables_rules`, `delete_bridge`, `remove_vpc_from_state` |
| `delete --all` | `delete_all_vpcs` | `delete_vpc`, `list_vpcctl_bridges`, `delete_namespace`, `list_peering_veths`, `delete_link` |

### 7.2 Each function in `vpc.py`

#### `main()`
The entry point (runs when you do `python3 vpc.py ...`).
1. Builds the command line with `argparse`: one *subparser* per command (`create-vpc`, `delete`, …), each with its own `--options`.
2. Parses what you typed. `delete` without `--vpc` or `--all` is rejected here with a usage error.
3. Calls `setup_logging()` so everything printed also goes to `vpcctl.log`. `list` and `show` are not logged, because they change nothing.
4. A big `if / elif` on `args.command` calls the matching recipe function below.

#### `_print_errors(errors)`
Prints each message in a list in red. Used by `create_vpc` and `create_subnet` to report validation problems.

#### `create_vpc(name, cidr, interface=None)`
Builds a VPC. In order:
1. `validate_vpc_config` checks the name (1–12 characters) and that the CIDR is a valid IPv4 network.
2. Refuses if the VPC already exists with a different CIDR or interface, if the CIDR overlaps another VPC (`find_overlapping_vpc`), or if `--interface` names an interface that does not exist (`link_exists`).
3. If no `--interface` was given, it uses the one the VPC already has, or detects it (`identify_host_internet_facing_interface`).
4. `enable_ip_forwarding` makes sure the host routes packets.
5. `create_bridge` makes `br_<name>`. **If this fails, it stops** and records nothing.
6. `pin_bridge_mac`, then `add_vpc_to_state` (recorded *before* the rules, so the rules get recorded under the VPC).
7. `add_cidr_to_bridge`, `bring_bridge_up`.
8. Firewall: `allow_intra_bridge_forwarding` (rule 1), `isolate_vpc` (rule 2), `enable_forwarding_between_bridge_and_external_interface` (rules 3 and 4).

Running it again is safe: each step sees that its part already exists and skips it.

#### `create_subnet(vpc_name, subnet_name, cidr, first_usable_ip, gateway_cidr)`
Builds a subnet.
1. `validate_subnet_config`: the VPC exists; the name is valid; the CIDR is a valid network inside the VPC and does not overlap another subnet; the IP and gateway are inside the subnet with the same prefix and are not the network or broadcast address; an existing subnet of the same name has the same settings.
2. Runs the build steps **in order and stops at the first one that fails**: namespace → veth pair → bridge end onto the bridge → bridge end up → namespace end into the namespace → namespace end and loopback up → IP on the namespace end → gateway IP on the bridge → default route in the namespace via the gateway.
   - *How:* the steps are stored in a list as `lambda: some_function(...)` and run in a `for` loop. `lambda:` means "don't run it yet, run it when the loop gets to it". (See [section 11](#11-known-quirks-and-leftovers); this can be rewritten as plain `if` statements.)
   - If a step fails, nothing is recorded and it tells you to run `delete --vpc V --subnet S` to clean up.
3. `add_subnet_to_state` records the subnet (type `private`).
4. If the subnet is private, `block_host_access` adds rule 5. Re-running `create-subnet` on a subnet you made public keeps it public.

#### `delete_subnet(vpc_name, subnet_name)`
Removes one subnet completely.
1. Looks the subnet up in state. If it is not there (built before state tracking), it falls back to the naming convention for the namespace and veth names.
2. `remove_vpc_iptables_rules(only_cidr=...)` removes the subnet's recorded rules (5, 6, 7); `purge_leftover_iptables_rules` catches unrecorded ones.
3. `delete_namespace` stops processes inside it (web servers) and deletes it; the veth pair dies with it. `delete_link` removes the bridge end if it is still there.
4. `remove_gateway_from_bridge`, then `remove_subnet_from_state`.

#### `delete_vpc(vpc_name)`
Removes a whole VPC, in this order:
0. Every peering with other VPCs (`vpc_unpeering`).
1. Every subnet in state (`delete_subnet`).
2. Leftover namespaces that follow the naming convention but are not in state (`list_vpc_namespaces` + `delete_namespace`).
3. The VPC's iptables rules: recorded ones (`remove_vpc_iptables_rules`), then any leftovers that mention the bridge or fall inside the VPC CIDR (`purge_leftover_iptables_rules`; the CIDR comes from state or from `get_bridge_cidr`).
4. The bridge (`delete_bridge`), then `remove_vpc_from_state`.

If the VPC doesn't exist anywhere, it says "nothing to delete".

#### `delete_all_vpcs()`
Used by `delete --all` and `cleanup.sh`. Deletes every VPC in state, then sweeps anything that looks like vpcctl's but isn't in state: `br_*` bridges, `*_ns_*` namespaces and peering veths.

#### `test_isolation(from_subnet, target_ip)` / `test_subnet_connectivity(subnet1, subnet2, test_ip)` / `test_port(from_subnet, target_ip, port, expect)`
Print a header and call the matching test function in `vpc_lib.py` (`test_vpc_isolation`, `test_connectivity_between_subnets`, `test_port_access`).

#### `enable_public_subnet(cidr, subnet_name=None, test_ip=None)`
Refuses unknown CIDRs (`find_subnet_by_cidr`). Then `allow_subnet_internet` (rule 6), `allow_host_access` (removes rule 5), `configure_ip_masquerading` (rule 7), `set_subnet_type("public")`. With `--subnet` and `--test_ip`, it then pings to prove internet access (`test_public_subnet_connectivity`).

#### `enable_private_subnet(cidr, subnet_name=None, test_ip=None)`
The reverse: `block_subnet_internet` (removes rule 6), `block_host_access` (rule 5), `disable_ip_masquerading` (removes rule 7), `set_subnet_type("private")`, and optionally `test_private_subnet_connectivity` (expects the ping to fail).

#### `apply_policy(policy_file)`
`load_policy_file` validates the **whole** file first; if anything is wrong, nothing is applied. Then, for each policy in the file, it finds the subnet's namespace, runs `apply_security_group`, and records it with `set_subnet_security_group`.

#### `remove_policy(cidr)`
Finds the subnet, runs `remove_security_group` on its namespace, and clears it from state.

#### `list_vpcs()` / `show_vpcs(vpc_name=None)`
Call `print_vpc_list` / `print_vpc_details` (for one VPC, or every VPC if no `--vpc`).

#### `automating_server_deployment(vpc_name, subnet_name, port)`
Calls `deploy_webserver`.

#### `_validate_allowed_cidrs(vpc_name, vpc, cidrs)`
Used by `vpc_peering`: every `--vpcN_allow` CIDR must be a valid network address and lie inside that VPC.

#### `vpc_peering(vpc1_name, vpc2_name, vpc1_allow=None, vpc2_allow=None)`
1. Refuses self-peering, unknown VPCs, overlapping VPC CIDRs and invalid allowed CIDRs.
2. If no `--allow` is given, the whole VPC CIDR is allowed.
3. If the pair is already peered with the same CIDRs it says so; with different CIDRs it asks you to unpeer first.
4. `create_vpcs_veth_peer`, `attach_veth_to_bridges`, `enable_forwarding_between_bridges` (rule 8), `add_static_routes`, then `add_peering_to_state` with the veths, allowed CIDRs, rules and routes.

#### `vpc_unpeering(vpc1_name, vpc2_name)`
Looks up the peering, then removes its rules (`remove_peering_rules`), routes (`remove_static_routes`) and veth (`delete_link`; deleting one end removes both), and the state entry.

---

## 8. `vpc_lib.py` — every building-block function

Sections appear in the same order as in the file.

### 8.1 STATE & LOGGING

| Name | What it does / how |
|---|---|
| `BASE_DIR`, `STATE_FILE`, `LOG_FILE` | Paths: the folder the scripts are in, plus `vpcctl_state.json` and `vpcctl.log` inside it. |
| `ANSI_ESCAPE` | A regular expression matching colour codes, so they can be stripped from the log. |
| `class _TeeToLogFile` | Replaces `sys.stdout`. Every `print` goes to the terminal (with colours) **and** to the log file (colours removed, each line timestamped like `[2026-12-07 19:04:41]`). This is why no `print` in the code needs changing to be logged. |
| `setup_logging(argv)` | Installs `_TeeToLogFile` and writes a header line `===== vpcctl <the command you ran> =====`. Called by `main()` in `vpc.py`. |
| `load_state()` | Reads `vpcctl_state.json` (or returns an empty state if there's no file). A corrupted file is reported and treated as empty. Makes sure `"peerings"` exists. |
| `save_state(state)` | Writes the state to a `.tmp` file, then renames it over the real file (`os.replace`), so the file is never half-written. |
| `get_vpc_from_state(vpc_name)` | Returns one VPC's entry, or `None`. Used almost everywhere. |
| `add_vpc_to_state(vpc_name, cidr, interface)` | Adds a VPC entry (CIDR, bridge, interface, time, empty subnets and rules). Does nothing if it is already there. Called by `create_vpc`. |
| `remove_vpc_from_state(vpc_name)` | Removes a VPC entry. Called by `delete_vpc`. |
| `add_subnet_to_state(...)` | Adds a subnet entry: CIDR, IP, gateway, namespace, veth names (from `subnet_veth_names`), type `private`. Does nothing if it is already there. Called by `create_subnet`. |
| `remove_subnet_from_state(vpc_name, subnet_name)` | Removes a subnet entry. Called by `delete_subnet`. |
| `VPC_NAME_PATTERN`, `SUBNET_NAME_PATTERN` | The name rules from [section 4](#4-naming-conventions). |
| `validate_vpc_config(vpc_name, cidr)` | Returns a list of problems with a create-vpc request (empty = fine). Uses Python's `ipaddress` module. Called by `create_vpc`. |
| `validate_subnet_config(...)` | Returns a list of problems with a create-subnet request (see `create_subnet` above for every check). Called by `create_subnet`. |
| `find_overlapping_vpc(vpc_name, cidr)` | Name of another VPC whose CIDR overlaps, or `None`. Called by `create_vpc`. |
| `find_subnet_by_cidr(cidr)` | Searches every VPC for the subnet with this CIDR and returns `(vpc_name, subnet_name)`. This is how commands that take `--cidr` find their subnet. |
| `set_subnet_type(cidr, subnet_type)` | Marks a subnet `public` or `private` in state. Called by `enable_public_subnet` / `enable_private_subnet`. |
| `get_peering(vpc1, vpc2)` | Finds the peering between two VPCs (in either order). |
| `list_peerings_for_vpc(vpc_name)` | Every peering a VPC is part of. Used by `delete_vpc`. |
| `add_peering_to_state(peering)` / `remove_peering_from_state(vpc1, vpc2)` | Add or remove a peering entry. |

### 8.2 Creating VPCs and subnets (bridge, namespace, veth, IPs, routes)

These are your original function names, rewritten so that each one **checks before acting**
(re-running is quiet) and **returns `True`/`False`** (so `create_subnet` can stop at a failure).

| Function | What it achieves | Linux command |
|---|---|---|
| `create_bridge(name)` | Creates the VPC bridge `br_<name>` (skips it if it exists). Called by `create_vpc`. | `ip link add name br_<name> type bridge` |
| `pin_bridge_mac(name)` | Fixes the bridge's MAC address. Without this, a Linux bridge copies the lowest MAC of its ports; deleting a subnet could change the gateway MAC and break the other subnets for ~30–60 s until their ARP caches expired (this was found and proven in testing). | reads `/sys/class/net/br_<name>/address`, then `ip link set dev br_<name> address <mac>` |
| `_ip_on_interface(ip_cidr, interface, ns_name=None)` | Helper: is this IP/prefix already on the interface (optionally inside a namespace)? Used to make the "add IP" steps idempotent. | `ip -o -4 addr show dev <interface>` |
| `add_cidr_to_bridge(name, cidr)` | Puts the VPC CIDR address on the bridge. | `ip addr add <cidr> dev br_<name>` |
| `bring_bridge_up(name)` | Turns the bridge on. | `ip link set dev br_<name> up` |
| `create_namespace(vpc, subnet, cidr)` | Creates the subnet's namespace. Uses an **exact** name match (the old check matched substrings, so `subnet1` looked like it existed once `subnet10` did). | `ip netns add <vpc>_ns_<subnet>` |
| `subnet_veth_names(vpc, subnet)` | Returns the subnet's two veth names (`vb<hash>`, `vn<hash>`), see [section 4](#4-naming-conventions). | `hashlib.sha1` (Python) |
| `create_veth_pair(vpc, subnet)` | Creates the virtual cable. | `ip link add vb… type veth peer name vn…` |
| `connect_veth_to_bridge(vpc, subnet)` | Plugs the bridge end into **`br_<vpc>`** (the old code used a shortened name, so VPCs not called like `vpc1` got unattached subnets). | `ip link set vb… master br_<vpc>` |
| `bring_veth_peer_connected_to_bridge_up(vpc, subnet)` | Turns the bridge end on. | `ip link set vb… up` |
| `connect_veth_peer_to_namespace(vpc, subnet)` | Moves the other end inside the namespace. | `ip link set vn… netns <namespace>` |
| `bring_veth_peer_ns_up(vpc, subnet)` | Turns the namespace end **and loopback** on inside the namespace. | `ip netns exec <ns> ip link set vn… up` (and `lo`) |
| `assign_ip_to_veth_peer_ns(vpc, subnet, cidr)` | Gives the subnet its IP, e.g. `10.1.1.10/24`. | `ip netns exec <ns> ip addr add <ip> dev vn…` |
| `configure_default_route(vpc, subnet, gateway_cidr)` | Inside the namespace: "send everything not local to the gateway". `replace` makes it safe to run twice. | `ip netns exec <ns> ip route replace default via <gateway>` |
| `add_default_route_to_bridge(vpc, gateway_cidr)` | Despite the name, it **adds the gateway IP** (e.g. `10.1.1.1/24`) to the bridge, so the host answers as the subnet's router. | `ip addr add <gateway> dev br_<vpc>` |

### 8.3 IPTABLES RULE TRACKING

This section makes iptables rules **idempotent** (never duplicated) and **remembered** (so delete can remove them).

| Function | What it does / how |
|---|---|
| `_iptables(table, action, chain, spec)` | Runs `iptables -t <table> <action> <chain> <spec...>`. The `action` is `-C` (check), `-A` (append), `-I` (insert at top) or `-D` (delete). |
| `record_iptables_rule(vpc, table, chain, spec)` | Adds the rule to the VPC's `iptables_rules` list in state. Does nothing if `vpc` is `None` (peering rules use this to skip VPC recording). |
| `unrecord_iptables_rule(...)` | Removes it from the list. |
| `add_iptables_rule(vpc, table, chain, spec, insert=False)` | **The main helper.** First checks with `-C` whether the rule exists; if so it just records it. Otherwise it adds it with `-I` (if `insert=True`) or `-A`, then records it. Returns `True` if the rule is in place. |
| `delete_iptables_rule(table, chain, spec)` | Deletes **every copy** of a rule (loops `-C` / `-D`), because old runs may have added duplicates. Returns how many it removed. |
| `remove_vpc_iptables_rules(vpc, only_cidr=None)` | Deletes all of a VPC's recorded rules, or, with `only_cidr`, only those mentioning one subnet's CIDR. Used by `delete_subnet` and `delete_vpc`. |
| `purge_leftover_iptables_rules(bridge_name=None, cidr=None)` | Safety net for rules that were never recorded (e.g. created before state tracking existed). Lists FORWARD, OUTPUT and nat POSTROUTING with `iptables -S`, and deletes any rule that uses the bridge or whose `-s`/`-d` falls inside the CIDR. Uses `shlex` to split the rule text and `ipaddress` to compare networks. |

### 8.4 TEARDOWN

| Function | What it does / how |
|---|---|
| `namespace_exists(ns_name)` | Exact-match check against `ip netns list`. |
| `list_vpc_namespaces(vpc_name)` | All namespaces starting `<vpc>_ns_`. |
| `link_exists(link_name)` | `ip link show <name>` succeeds? |
| `list_vpcctl_bridges()` | All bridges whose name starts `br_` (`ip -o link show type bridge`). |
| `get_bridge_cidr(vpc_name)` | Works out a VPC's CIDR from its bridge addresses (the widest network is the VPC block). Used when deleting a VPC that is not in state. |
| `list_peering_veths()` | Veths named like peering veths (`pv<hash>a/b`, or the old `p_…`). Used by `delete --all`. |
| `stop_namespace_processes(ns_name)` | Kills every process in the namespace (`ip netns pids`, then `kill -9`). Needed because `ip netns delete` alone leaves processes, and the network stack, alive. |
| `delete_namespace(ns_name)` | Stops its processes, then `ip netns delete`. The veth pair goes with it. |
| `delete_link(link_name)` | `ip link delete <name>` if it still exists. |
| `remove_gateway_from_bridge(vpc, gateway_cidr)` | `ip addr del <gateway> dev br_<vpc>`. |
| `delete_bridge(vpc_name)` | `ip link delete br_<vpc>` (its IPs and routes go with it). |

### 8.5 FORWARDING & NAT

| Function | What it does / how |
|---|---|
| `allow_intra_bridge_forwarding(vpc)` | Rule 1 (subnets in a VPC can talk). |
| `isolate_vpc(vpc, cidr)` | Rule 2 (VPC isolation). |
| `identify_host_internet_facing_interface(vpc_name=None)` | Returns the interface for internet traffic (the brief's `INTERNET_INTERFACE`). If the VPC has a recorded interface, uses it; otherwise reads `ip route show default` and takes the word after `dev`. |
| `configure_ip_masquerading(cidr)` | Rule 7 (NAT) for a public subnet. |
| `enable_forwarding_between_bridge_and_external_interface(vpc)` | Rules 3 (replies back in) and 4 (default no internet). Also removes the old "allow everything to the internet" rule that VPCs created before step 5 had. |
| `disable_ip_masquerading(cidr)` | Removes rule 7. |
| `allow_subnet_internet(cidr)` / `block_subnet_internet(cidr)` | Add / remove rule 6. |
| `_host_access_rule(cidr)` | Helper: builds rule 5 for a subnet. |
| `block_host_access(cidr)` / `allow_host_access(cidr)` | Add / remove rule 5 (private subnet unreachable from the host). Only **new** connections from the host are dropped, so replies to connections the subnet opens still work. |
| `enable_ip_forwarding()` | If `/proc/sys/net/ipv4/ip_forward` is 0, runs `sysctl -w net.ipv4.ip_forward=1`. Without it the host does not route at all. It is left on at teardown because other software (Docker) relies on it. |

### 8.6 Tests

| Function | What it does / how |
|---|---|
| `test_connectivity_between_subnets(...)` (first copy) | Old version. **Never used**: Python keeps only the last definition of a name, and the second copy below replaces it. |
| `_ping(subnet_name, target_ip, count=3)` | Pings from inside a namespace and reads the "% packet loss" from ping's output. |
| `test_connectivity_between_subnets(subnet1, subnet2, test_ip)` | Expects success: ✅ at 0 % loss. |
| `test_public_subnet_connectivity(subnet, test_ip)` | Expects the internet to be reachable. |
| `test_private_subnet_connectivity(subnet, test_ip)` | Expects the internet to be **unreachable** (✅ at 100 % loss). |
| `test_vpc_isolation(subnet, target_ip)` | Expects another VPC to be **unreachable**. |

### 8.7 Web server

| Name | What it does / how |
|---|---|
| `WWW_DIR` | `/tmp/vpcctl_www`, holding one folder per subnet with the page its server serves. |
| `listening_tcp_ports(ns_name)` | TCP ports something is listening on inside a namespace (`ip netns exec <ns> ss -ltnH`). Used by `deploy_webserver` and `show`. |
| `deploy_webserver(vpc, subnet, port)` | Checks the subnet exists and the port is valid; if something already listens on the port it says so and stops. Writes an `index.html` naming the VPC, subnet and IP; starts `python3 -m http.server <port> --directory <that folder>` inside the namespace with `subprocess.Popen` (`start_new_session=True` keeps it running after vpcctl exits); then waits up to 3 s and **confirms it is listening** before printing ✓ with the URL and PID. |

### 8.8 SECURITY GROUPS

| Name | What it does / how |
|---|---|
| `SG_CHAIN`, `SG_PROTOCOLS` | The chain name `VPCCTL_SG` and the allowed protocols `tcp, udp, icmp, all`. |
| `_validate_port(port)` | Accepts `80`, `"80"` or `"8000-8100"`; returns the iptables form (`80` / `8000:8100`) or `None`. |
| `load_policy_file(path)` | Reads the JSON (one object or a list) and checks **everything**: subnet exists and isn't repeated, `default` is allow/deny, each rule's protocol/action/port/source. Lists every problem and returns `None` if there are any; otherwise returns the list of policies. |
| `_ns_iptables(ns_name, args)` | Runs `ip netns exec <ns> iptables <args>`: iptables **inside** a namespace. |
| `_sg_rule_spec(rule)` | Turns one JSON rule into iptables arguments, e.g. `{"port":22,"protocol":"tcp","action":"deny"}` → `-p tcp --dport 22 -j DROP`. |
| `_describe_sg_rule(rule)` | Human text like `tcp/22 from anywhere`, for output and `show`. |
| `apply_security_group(ns_name, policy)` | Creates `VPCCTL_SG` if needed, **empties it**, makes sure INPUT jumps to it, then adds: loopback ACCEPT, replies ACCEPT, each rule in file order, and finally RETURN (default allow) or DROP (default deny). Emptying first is what makes re-applying safe and lets you change rules by editing the file. |
| `remove_security_group(ns_name)` | Removes the INPUT jump, empties and deletes the chain. |
| `set_subnet_security_group(cidr, policy)` | Stores (or removes) the applied policy with its subnet in state. |
| `test_port_access(subnet, ip, port, expect=None)` | Tries a TCP connection from inside a namespace (a small Python socket script run with `ip netns exec`). Reports **OPEN** (connected), **BLOCKED** (no answer, so a firewall dropped it) or **CLOSED** (refused: reachable, but nothing listening). With `--expect` it prints ✅/❌. |

### 8.9 INSPECTION

| Function | What it does / how |
|---|---|
| `_bridge_status(vpc)` | `up`, `down` or `missing` for `br_<vpc>`. |
| `print_vpc_list()` | One line per VPC: CIDR, bridge status, interface, subnet counts (public/private), peers. |
| `print_vpc_details(vpc)` | Everything about a VPC, **checked live**: each subnet (type, IP, gateway, namespace present?, veth names, listening ports, security group), peerings (veth present?), and every recorded host rule with ✓ present / ✗ missing (checked with `iptables -C`). This shows when the system has drifted from the state file. |

### 8.10 VPC PEERING

| Function | What it does / how |
|---|---|
| `peering_veth_names(vpc1, vpc2)` | The two peering veth names (`pv<hash>a/b`): the same pair whatever order you give the VPCs in. |
| `create_vpcs_veth_peer(vpc1, vpc2)` | `ip link add pv…a type veth peer name pv…b`. |
| `attach_veth_to_bridges(vpc1, vpc2)` | Plugs each end into its VPC's bridge and brings it up, then turns **flooding and MAC learning off** on those bridge ports (`bridge link set dev … flood off mcast_flood off learning off`, and `bcast_flood off`). This keeps the two VPCs as separate layer-2 networks, so broadcasts and ARP don't leak between them. |
| `enable_forwarding_between_bridges(vpc1, vpc2, cidrs1, cidrs2)` | Rule 8: for every allowed pair, an ACCEPT in each direction, inserted above the isolation DROP. Returns the rules to store in the peering. |
| `add_static_routes(vpc1, vpc2, cidrs1, cidrs2)` | In each subnet covered by the allowed CIDRs: `ip route replace <peer CIDR> via <subnet gateway>`. Returns the routes to store. |
| `remove_static_routes(routes)` / `remove_peering_rules(rules)` | Undo the two above (used by `vpc_unpeering`). |

**How peering really carries traffic:** packets go subnet → its gateway on `br_vpc1` → the host
routes them → `br_vpc2` → subnet. The **ACCEPT rules decide what may cross**. The veth pair and the
static routes are there because the brief asks for them. The static routes are redundant, since
each subnet's default route already points at the same gateway.

---

## 9. The other files

### `colors.py`
Defines `GREEN, RED, YELLOW, CYAN, MAGENTA, BLUE, WHITE, RESET, BOLD`. If the `colorama` package is
installed it uses it (needed on Windows); otherwise it uses plain ANSI codes, which work on any
Linux terminal. So vpcctl has **no required third-party package**. Imported by both `vpc.py` and
`vpc_lib.py`.

### `cleanup.sh`
Tears down everything and proves it.
1. Moves to the script's folder; refuses to run unless root.
2. Runs `python3 vpc.py delete --all` (so the teardown is also logged).
3. Verifies and prints ✅/❌ for: no `*_ns_*` namespaces, no `br_*` bridges, and no iptables rules mentioning `br_` in FORWARD, OUTPUT or nat POSTROUTING.

Usage: `sudo ./cleanup.sh` (in the Docker container, `./cleanup.sh`).

### `demo.sh`
An end-to-end demonstration of every scenario in the brief, **checking each result**.
- Helpers: `vpcctl` (prints the command, then runs it), `quiet` (runs without output), and `expect "<description>" works|blocked <command>`, which runs a command and prints ✅ if the outcome matches or ❌ if it doesn't. Also `ping_from`, `curl_from`, `host_curl`, and `tcp_from` (a TCP connection using bash's `/dev/tcp`).
- Sections: 0 clean start → 1 build vpc1 and vpc2 (public + private subnets) → 2 subnets in the same VPC talk → 3 NAT (public reaches the internet, private doesn't) → 4 apps (host reaches the public app, not the private one) → 5 VPC isolation → 6 peering (only the allowed pair works; unpeer blocks again) → 7 security group (`policies/web_subnet.json`: 80 open, 22 blocked) → 8 `list` / `show` → 9 `cleanup.sh` + checks → 10 the end of the log.
- Prints `Demo result: N passed, M failed` and exits non-zero if anything failed.
- Options: `DEMO_PAUSE=3 ./demo.sh` pauses between sections (for recording); `TEST_IP=1.1.1.1 ./demo.sh` changes the internet address used for the NAT tests.

### `Makefile`
Shortcuts. `SUDO` is empty when you are already root (e.g. in Docker), otherwise `sudo`.

| Target | Runs |
|---|---|
| `make help` | Lists the targets |
| `make deps` | `apt-get install iproute2 iptables iputils-ping python3 curl procps` (Debian/Ubuntu) |
| `make check` | `python3 -m py_compile` on the Python files: checks they compile |
| `make demo` | `./demo.sh` |
| `make list` / `make show` | `vpc.py list` / `vpc.py show` |
| `make clean` | `./cleanup.sh` |

### `policies/web_subnet.json`
The brief's example, for subnet `10.1.1.0/24`: allow tcp/80, deny tcp/22. No `default`, so
unlisted traffic is allowed.

### `policies/strict_multi.json`
Two policies in one file:
- `10.1.1.0/24` with `"default": "deny"`: allow tcp/80 from anywhere; allow tcp/22 **only from 10.1.2.0/24**; allow ICMP (ping). Everything else is dropped.
- `10.1.2.0/24`: deny the port range tcp/8000–8100 and deny ICMP; everything else allowed.

**Policy format reference:**

```json
{
  "subnet": "10.1.1.0/24",              // required: CIDR of an existing subnet
  "default": "allow",                   // optional: "allow" (default) or "deny" for unmatched traffic
  "ingress": [                          // required: rules, first match wins
    {"port": 80, "protocol": "tcp", "action": "allow"},
    {"port": "8000-8100", "protocol": "tcp", "action": "deny"},
    {"port": 53, "protocol": "udp", "action": "allow", "source": "10.1.2.0/24"},
    {"protocol": "icmp", "action": "allow"},
    {"protocol": "all", "action": "deny", "source": "10.1.3.0/24"}
  ]
}
```
(JSON itself does not allow `//` comments; they are only here to explain. A file can also be a list `[ {...}, {...} ]`.)

### `commands.txt`
Your running notes: example commands for each step, both with `sudo` and for the Docker container.
The manual `ip link del vpc1veth_...` lines near the top use the old veth names and no longer apply;
use `./cleanup.sh` instead.

### `.gitignore`
Ignores `h*`, `__*` (e.g. `__pycache__`), `vpcctl.yaml`, `vpcctl_state.json`, `vpcctl_state.json.tmp` and `vpcctl.log`.

---

## 10. Walkthroughs

### `create-vpc --name vpc1 --cidr 10.1.0.0/16`
1. `main()` parses the arguments and calls `setup_logging`, then `create_vpc("vpc1", "10.1.0.0/16")`.
2. Validation passes; the interface is detected (`eth0`).
3. `enable_ip_forwarding` → `ip_forward` is on.
4. `ip link add name br_vpc1 type bridge`, pin its MAC, record the VPC in state.
5. `ip addr add 10.1.0.0/16 dev br_vpc1`, `ip link set br_vpc1 up`.
6. iptables rules 1, 2, 3, 4 are added and recorded.

Result: an empty VPC that is isolated from other VPCs and has no internet yet.

### `create-subnet --vpc vpc1 --name subnet1 --cidr 10.1.1.0/24 --first_usable_ip 10.1.1.10/24 --gateway_cidr 10.1.1.1/24`
1. Validation: 10.1.1.0/24 is inside 10.1.0.0/16 and overlaps nothing; .10 and .1 are inside it.
2. `ip netns add vpc1_ns_subnet1`; `ip link add vb… type veth peer name vn…`; `ip link set vb… master br_vpc1` and up; `ip link set vn… netns vpc1_ns_subnet1`; inside: `vn…` and `lo` up, `ip addr add 10.1.1.10/24 dev vn…`.
3. `ip addr add 10.1.1.1/24 dev br_vpc1` (the gateway); inside: `ip route replace default via 10.1.1.1`.
4. Recorded in state as `private`; rule 5 added (the host can't reach it).

### `enable-public-subnet --cidr 10.1.1.0/24`
Rule 6 (internet allowed) inserted above rule 4; rule 5 removed (the host can reach it); rule 7
(NAT) added; state type → `public`.

A packet from 10.1.1.10 to 8.8.8.8: namespace default route → 10.1.1.1 (bridge) → host routes it
to eth0 → FORWARD: rule 6 ACCEPTs → POSTROUTING: rule 7 rewrites the source to the host's IP →
out. The reply comes back to eth0 → FORWARD: rule 3 ACCEPTs (ESTABLISHED) → back to 10.1.1.10.

### A private subnet trying the internet
Same path, but there is no rule 6, so it reaches rule 4 (`-i br_vpc1 -o eth0 -j DROP`) and is
dropped **at the host**.

### vpc1 trying to reach vpc2
The packet goes from br_vpc1 towards br_vpc2: rule 2 matches (`-o br_+` and the destination is not
in 10.1.0.0/16) → DROP.

### `peer-vpc --vpc1 vpc1 --vpc2 vpc2 --vpc1_allow 10.1.1.0/24 --vpc2_allow 10.2.1.0/24`
Peering veth created and attached (flooding off); two ACCEPT rules (rule 8) inserted **above** the
isolation DROPs; routes added in the two allowed subnets; peering recorded. Now 10.1.1.x ↔ 10.2.1.x
matches rule 8 first and is accepted; any other pair still falls through to rule 2 and is dropped.

### `apply-policy --file policies/web_subnet.json`
The file is validated → subnet 10.1.1.0/24 → namespace `vpc1_ns_subnet1` → inside it the chain
`VPCCTL_SG` is rebuilt: lo ACCEPT, replies ACCEPT, `-p tcp --dport 80 -j ACCEPT`,
`-p tcp --dport 22 -j DROP`, `-j RETURN`. A connection to port 22 from anywhere now times out
(BLOCKED); port 80 works.

### `delete --vpc vpc1`
Unpeer → for each subnet: remove its rules, kill its processes, delete its namespace (veth goes
too), remove its gateway IP, forget it → remove leftover namespaces → remove VPC rules 1–4 and any
leftovers → `ip link delete br_vpc1` → forget the VPC.

---

## 11. Known quirks and leftovers

- **`lambda` in `create_subnet` (`vpc.py`).** The build steps are kept in a list of `lambda:` functions so a loop can stop at the first failure. It works, but plain `if not step(...): return ...` lines would be easier to read and closer to the rest of the code.
- **One more `lambda` in `get_bridge_cidr` (`vpc_lib.py`)**, used to pick the widest network (`min(..., key=lambda n: n.prefixlen)`). It could be a plain loop.
- **Two `test_connectivity_between_subnets` functions in `vpc_lib.py`.** Only the second is used (Python keeps the last definition). The first can be deleted.
- **`add_default_route_to_bridge`** actually adds the gateway **IP** to the bridge; the name is historical.
- **The bridge holds the VPC's network address** (e.g. `10.1.0.0/16`) as an IP. It works, but it is unusual; only the gateway addresses matter for routing.
- **Some `--help` texts in `vpc.py` are outdated**, e.g. `enable-public-subnet` "by configuring IP masquerading" (it now also adds the forwarding and host-access rules), and `deploy-webserver` "python or nginx" (it is Python only).
- **Peering's static routes are redundant** (see 8.10).
- **A subnet can still ping another VPC's gateway IP** (e.g. 10.2.1.1), because those addresses belong to the host itself, not to a subnet. No workload in the other VPC is reachable.
- **`ip_forward` stays on after teardown** on purpose.
- **Veth names are hashes**, not readable names; use `vpc.py show` to see which belongs to which subnet.
- **VPCs created with older versions of the code** may have old-style names and rules. `delete` still removes them, but the clean approach is `./cleanup.sh` and recreating them.

---

## 12. Glossary

| Term | Plain explanation |
|---|---|
| **Network namespace** | A separate copy of the Linux network stack (its own interfaces, IPs, routes, firewall). Programs run inside it with `ip netns exec <name> <command>` and think they are on their own computer. vpcctl uses one per subnet. |
| **veth pair** | Two virtual network cards connected by a virtual cable: whatever goes in one comes out the other. One end on the bridge, the other in the namespace. |
| **Bridge** | A virtual network switch. Everything plugged into it is on the same local network. vpcctl uses one per VPC. |
| **CIDR** | An address range like `10.1.0.0/16` (the `/16` says how many leading bits are fixed: here 10.1.x.x). |
| **Gateway** | The address a machine sends traffic to when the destination is not on its own network: the router. Here, an IP on the bridge (the host). |
| **IP forwarding** | Whether the host passes packets between its interfaces (acts as a router). `net.ipv4.ip_forward=1`. |
| **iptables** | Linux's firewall. Rules are grouped in *tables* (`filter` for allow/deny, `nat` for address rewriting) and *chains*. |
| **FORWARD chain** | Rules for packets passing **through** the host (subnet → internet, VPC → VPC). |
| **OUTPUT chain** | Rules for packets the host itself **sends**. Used to stop the host opening connections into private subnets. |
| **INPUT chain** | Rules for packets **arriving at** a machine. Security groups use INPUT inside each namespace. |
| **POSTROUTING (nat)** | Rules applied just before a packet leaves; used for MASQUERADE. |
| **MASQUERADE / NAT** | Rewrites the source address of outgoing packets to the host's own IP so replies can find their way back. This is what makes a subnet "public". |
| **ESTABLISHED,RELATED / NEW** | Connection-tracking states: `NEW` = the first packet of a connection; `ESTABLISHED` = part of a connection already allowed (e.g. replies). |
| **ACCEPT / DROP / RETURN** | Let the packet through / silently discard it / stop checking this chain and go back to the one that jumped here. |
| **`-I` vs `-A`** | Insert a rule at the top of a chain vs append it at the bottom. The first matching rule wins. |
| **Idempotent** | Running the same command again changes nothing and causes no errors. |
| **State file** | `vpcctl_state.json`: vpcctl's memory of what it built. |

---

## 13. Version 2: the declarative config (`version_2/`)

Everything above describes the original tool, where you build a network one command at a time.
Version 2 adds **`vpcctl.yaml`**: you describe the whole network in one file, and `vpc.py apply`
builds it. This section covers what changed and how the new code works.

### 13.1 The idea in one paragraph

The original commands are **imperative**: *create this VPC, then this subnet, then peer these two*.
The config file is **declarative**: *this is what should exist*. `apply` compares the file with
`vpcctl_state.json` (what vpcctl has already built), makes a list of the missing steps, and runs
them with **the same functions the CLI commands already use**. None of the networking code was
rewritten. Version 2 is a layer on top that decides *which* functions to call and in what order.

```
vpcctl.yaml ──► vpc_config.load_config ──► vpc_config.plan ──► vpc.apply_config ──► create_vpc, create_subnet, ...
               (read, check, defaults)    (what's missing?)    (run the steps)      (unchanged recipes in vpc.py)
                       ▲                        ▲
                       └──── vpcctl_state.json ─┘
```

### 13.2 The files in `version_2/`

| File | Status | What it is |
|---|---|---|
| `vpc_config.py` | **new** | Reads the config, checks it, fills in defaults, plans the steps. **Never changes the host.** |
| `vpcctl.yaml` | **new** | Example config that builds the same network as `demo.sh` |
| `vpc.py` | **changed** | Recipe functions now return `True`/`False`; new `apply_config()` and the `apply` subcommand |
| `vpc_lib.py`, `colors.py`, `cleanup.sh`, `policies/web_subnet.json` | copied unchanged | So the folder runs on its own |

`vpc_config.py` imports from `vpc_lib.py` (validators and `listening_tcp_ports`) but **not** from
`vpc.py`. `vpc.py` imports `vpc_config`. Imports only go one way, so there is no circular import,
and `vpc_config.py` can be tested without root or Linux: it only reads files and the state.

Because `vpc_lib.py` keeps the state file next to itself (`BASE_DIR`), `version_2/` has its **own**
`vpcctl_state.json` and `vpcctl.log`.

### 13.3 Changes to `vpc.py`

**1. The recipe functions report success.** Before, `create_vpc`, `create_subnet` and the others
printed an error and did a bare `return`, so the caller couldn't tell success from failure. `apply`
has to stop at the first failure, so they now return `True` or `False`:

| Function | Returns `False` when | Returns `True` when |
|---|---|---|
| `_print_errors(errors)` | always (so `return _print_errors(...)` means "failed") | never |
| `create_vpc` | validation fails, the CIDR or interface conflicts, the bridge can't be created | the VPC is ready |
| `create_subnet` | validation fails or any build step fails | the subnet is ready |
| `enable_public_subnet` / `enable_private_subnet` | no subnet has that CIDR | done |
| `apply_policy` | the file is invalid, or a subnet's chain couldn't be built | every policy applied |
| `vpc_peering` | same VPC twice, a VPC missing, CIDRs overlap, bad allowed CIDRs, already peered *differently* | peered, or already peered *the same way* |

The CLI behaves exactly as before, because `main()` ignores these return values (except for `apply`).

**2. New function `apply_config(path, dry_run=False)`:**
1. `load_state()`, then `vpc_config.load_config(path, state)`. If there are any problems, it prints them all with "nothing was changed" and returns `False`.
2. `vpc_config.plan(config, state)` gives the list of steps. If the list is empty, it prints "Nothing to do" and returns `True`.
3. Prints the numbered steps. With `--dry-run` it stops here.
4. Runs each step through a `runners` table that maps a step kind to the existing function: `create_vpc` → `create_vpc`, `create_subnet` → `create_subnet`, `enable_public` → `enable_public_subnet`, `enable_private` → `enable_private_subnet`, `peer` → `vpc_peering`, `deploy_webserver` → `deploy_webserver` (from `vpc_lib.py`), `apply_policy` → `apply_policy`.
5. If a step returns `False`, it prints "Stopped at step N … run apply again" and returns `False`.

**3. New subcommand `apply [-f FILE] [--dry-run]`.** `-f` defaults to `vpcctl.yaml`. The process
exits with code 0 on success and 1 on failure, so scripts and CI can check it. `apply --dry-run`
counts as read-only and is not written to `vpcctl.log`, like `list` and `show`.

### 13.4 Every function in `vpc_config.py`

**Loading**

#### `load_config_file(path)`
Reads the file and returns `(data, errors)`. `.json` files are parsed with `json`. Anything else is
parsed as YAML with `yaml.safe_load`, which never runs code from the file. PyYAML is imported
**only here**, so if it's missing you get a clear message (`apt-get install -y python3-yaml`, or use
JSON) instead of a crash when `vpc.py` starts.

**Checking and defaults**

#### `normalize_config(data, base_dir)`
The main checker. It walks the whole file, **collects every problem instead of stopping at the
first**, and returns `(config, errors)`. `config` is a cleaned-up copy with every default filled in:
```
{"vpcs": {name: {"cidr", "interface", "subnets": {name: {"cidr", "type", "ip", "gateway", "webservers", ...}}}},
 "peerings": [{"vpcs": [a, b], "allowed": {a: [CIDRs], b: [CIDRs]}}],
 "policies": [{"path": absolute path, "policies": [parsed JSON entries]}]}
```
What it checks, in order:
1. Top level: it's a mapping, `vpcs` exists, and there are no unknown keys.
2. Each VPC: `validate_vpc_config` (from `vpc_lib.py`, the same check `create-vpc` uses) for the name and CIDR.
3. Each subnet: `_normalize_subnet` (below). Subnets in the same VPC must not overlap.
4. VPCs in the file must not overlap each other.
5. Each peering: exactly two different VPCs, both defined under `vpcs`, no pair listed twice, and `allow` keys must be the two peered VPCs. `allow` entries are turned into CIDRs by `_resolve_allowed`. A VPC with no `allow` entry gets its whole CIDR, the same default as `peer-vpc`.
6. Each policy file: the path is taken relative to the config file. The file must exist and be valid JSON, every `subnet` in it must be the CIDR of a subnet in the config, and no subnet may get policies from two files.

#### `_normalize_subnet(vpc_name, vpc_net, subnet_name, data, errors)`
Checks one subnet and fills in its defaults:
- the name matches `SUBNET_NAME_PATTERN` (from `vpc_lib.py`);
- `cidr` is a strict IPv4 network inside the VPC, and at least `/30` (room for a gateway and a host);
- `type` is `public` or `private` (default `private`);
- `ip` and `gateway` default to `default_ip` / `default_gateway`, then go through `_check_host_address`, and must differ;
- `webservers` is a port or a list of ports from 1 to 65535.

It also records `ip_given` / `gateway_given`, so `check_against_state` knows whether the user typed
them or they're defaults.

#### `default_gateway(net)` / `default_ip(net)`
The gateway is the first address (`10.1.1.1/24`). The host is the 10th (`10.1.1.10/24`), which matches
the manual commands, or the 2nd in subnets smaller than 12 addresses. Both keep the subnet's prefix,
as `create_subnet` expects.

#### `_check_host_address(value, label, net, errors)`
The same rules `validate_subnet_config` applies to `--first_usable_ip` / `--gateway_cidr`: a valid IP
**with** the subnet's prefix, inside the subnet, and not the network or broadcast address.

#### `_resolve_allowed(vpc_name, vpc, entries, label, errors)`
Turns a peering's `allow` list into CIDRs. An entry that names a subnet of that VPC becomes that
subnet's CIDR (`public` → `10.1.1.0/24`). Anything else must be a network CIDR inside the VPC.

#### `_network(value, label, errors)` / `_unknown_keys(data, allowed, label, errors)`
Small helpers. `_network` parses a strict IPv4 network or adds an error. `_unknown_keys` reports
settings that aren't allowed at that level, which catches typos like `cdir:` or `subnet:`.

#### `check_against_state(config, state)`
Phase 2 only creates and updates, so anything in the file that would need something deleted is
refused here, before any step runs:
- a VPC in the file overlaps an existing VPC that **isn't** in the file;
- an existing VPC has a different CIDR, or a different interface;
- a new subnet overlaps an existing subnet of the same VPC;
- an existing subnet has a different CIDR, IP or gateway;
- an existing peering has different allowed CIDRs (`_same_allowed` compares them, ignoring order).

**Adopting existing settings:** if a subnet already exists with the same CIDR and the file left out
`ip` or `gateway`, the existing values are used instead of the defaults. That way a subnet made by
hand with `--first_usable_ip 10.1.1.50/24` doesn't conflict with the `.10` default.

#### `load_config(path, state)`
The one call `vpc.py` makes: `load_config_file` → `normalize_config` → `check_against_state`.
Returns `(config, [])` or `(None, errors)`.

**Planning**

#### `plan(config, state, listening_ports=listening_tcp_ports)`
Returns the ordered list of steps, each a tuple `(kind, args, description)`. Only **missing or
different** things become steps:

| Step | Added when |
|---|---|
| `create_vpc` | the VPC isn't in state |
| `create_subnet` | the subnet isn't in state |
| `enable_public` / `enable_private` | the wanted type differs from the type in state (a new subnet counts as `private`, because `create_subnet` makes it private) |
| `peer` | there's no peering between the two VPCs in state |
| `deploy_webserver` | the port isn't listening in the subnet's namespace (checked live with `listening_tcp_ports`, i.e. `ss -ltn`) |
| `apply_policy` | any subnet in the file has a different `security_group` in state than the file describes |

The steps are grouped in a fixed order: **VPCs → subnets → public/private → peerings → web
servers → security groups**. Each step needs the earlier ones: a subnet needs its VPC, a peering
needs the VPCs, a policy needs its subnet's namespace.

`listening_ports` is a parameter so tests can pass a fake function. That's how the planner was tested
on macOS, where `ip netns` doesn't exist.

### 13.5 Walkthrough: `apply` on a clean host, then again

**First run** with the example `vpcctl.yaml`:
1. Load and check: no problems. Defaults are filled in (`vpc1/public` → IP `10.1.1.10/24`, gateway `10.1.1.1/24`, and so on). `allow: vpc1: [public]` → `10.1.1.0/24`.
2. State is empty, so `plan` returns 14 steps: 2 × `create_vpc`, 4 × `create_subnet`, 2 × `enable_public`, 1 × `peer`, 4 × `deploy_webserver`, 1 × `apply_policy`.
3. Each step runs the normal recipe, so everything in sections 6 and 10 happens exactly as if the commands had been typed by hand: the same bridges, namespaces, iptables rules and state entries.

**Second run:** state now records both VPCs, all four subnets with their types, the peering and the
security group, and `ss` shows the four ports listening. `plan` returns an empty list:
"Nothing to do — the host already matches vpcctl.yaml".

**After drift**, for example the vpc2 web server was killed and `enable-private-subnet` was run on
vpc1/public: `plan` returns only `make vpc1/public public` and `start web server in vpc2/public on
port 8080`.

**A failing step**, for example a bad rule in the policy file: steps 1–13 succeed and are recorded in
state, step 14 returns `False`, and `apply` stops with exit code 1. After fixing the file, the next
`apply` plans only that one step.

### 13.6 Limitations and next steps

- **No deletes yet.** Removing something from the file leaves it on the host. Next come `plan` (a full diff that includes removals), `destroy -f vpcctl.yaml`, and `apply --prune`.
- **Policy rules are checked late.** `normalize_config` checks that policy files exist and point at config subnets, but the rules themselves are only checked by `load_policy_file` when the last step runs. That's because `load_policy_file` looks subnets up in state, and they don't exist yet at planning time. The fix is to split the rule checks out into a `validate_policy()` that both can use.
- **Security groups only come from files.** Inline `security_group:` blocks under a subnet would come after that refactor.
- **Peerings must name VPCs defined in the same file.**
- **One state file per folder.** Don't mix the top-level tool and `version_2/` on the same host.
