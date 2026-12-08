# vpcctl

**AWS VPC networking, rebuilt from raw Linux primitives.**

`vpcctl` is a Python CLI that recreates the core behaviour of an AWS VPC on a single Linux host: VPCs, public and private subnets, a NAT gateway, VPC isolation, VPC peering and security groups. It uses only network namespaces, veth pairs, Linux bridges and iptables. No cloud account, no containers and no third-party Python packages.

I built it to understand what AWS is actually doing underneath the console. The write-up is on [dev.to](https://dev.to/gerald_izuchukwu/what-aws-vpc-actually-does-under-the-hood-i-rebuilt-it-on-linux-to-find-out-3iif) and [Medium](https://medium.com/@geraldlouisugwunna/what-aws-vpc-actually-does-under-the-hood-i-rebuilt-it-on-linux-to-find-out-c3ce2c9a214a).

---

## What it does

| AWS concept | How vpcctl builds it |
|---|---|
| **VPC** | A Linux bridge `br_<vpc>`. It holds every subnet's gateway IP and acts as the VPC router |
| **Subnet** | A network namespace `<vpc>_ns_<subnet>`, wired to the bridge with a veth pair (like an ENI) |
| **Route table** | The namespace's own routing table: a default route to its gateway, plus routes to allowed peer CIDRs |
| **VPC isolation** | One `DROP` rule per VPC in the host's `FORWARD` chain: traffic to any other VPC's bridge is dropped |
| **Private subnet** (the default) | Internet-bound traffic is dropped by the host, and the host can't open connections into it |
| **Public subnet + NAT gateway** | A `FORWARD ACCEPT` for the subnet's CIDR plus an iptables `MASQUERADE` rule on the host's internet interface |
| **VPC peering** | A veth link between two bridges, `ACCEPT` rules above the isolation `DROP` for only the CIDR pairs you allow, and static routes |
| **Security group** | A stateful `VPCCTL_SG` iptables chain inside the subnet's namespace, built from a JSON policy file |

```
                         host (router + NAT)
        ┌──────────────────────────────────────────────────┐
        │  iptables FORWARD / OUTPUT / nat POSTROUTING     │──── eth0 ──── internet
        │                                                  │
        │   br_vpc1 (10.1.1.1, 10.1.2.1)    br_vpc2  ...   │
        │     │              │               │             │
        │   veth           veth   ◄─peering─► veth         │
        └─────┼──────────────┼─────────────────────────────┘
        ┌─────┴─────┐  ┌─────┴─────┐
        │ vpc1_ns_  │  │ vpc1_ns_  │   each namespace = one subnet
        │  public   │  │  private  │   (own routes + VPCCTL_SG chain)
        │ 10.1.1.10 │  │ 10.1.2.10 │
        └───────────┘  └───────────┘
```

## Requirements

- Linux with root access (or `sudo`). A VM or a privileged container works too
- `iproute2`, `iptables`, `python3`, plus `ping`, `curl` and `ps` for the tests

```bash
make deps     # installs them on Debian/Ubuntu
```

**On macOS**, run it inside a privileged Ubuntu container:

```bash
docker run --rm -it --privileged -v "$PWD":/workspace -w /workspace ubuntu:24.04 bash
apt-get update && apt-get install -y make && make deps
```

## Quick start

See every feature work in one command. The demo builds two VPCs, runs 22 pass/fail checks, then tears everything down:

```bash
git clone https://github.com/Gerald-Izuchukwu/working_vpcctl.git
cd working_vpcctl
make demo          # same as: sudo ./demo.sh
```

```
════ 3. NAT gateway: outbound internet (8.8.8.8) ════
✅ public subnet -> internet — works (expected)
✅ private subnet -> internet — blocked (expected)
...
Demo result: 22 passed, 0 failed
```

Use `DEMO_PAUSE=3 sudo ./demo.sh` to slow it down for recording, or `TEST_IP=1.1.1.1` to test against a different internet address.

## Walkthrough

All commands run as root: `sudo python3 vpc.py <command>`.

**1. Create a VPC and two subnets**

```bash
sudo python3 vpc.py create-vpc --name vpc1 --cidr 10.1.0.0/16
sudo python3 vpc.py create-subnet --vpc vpc1 --name public  --cidr 10.1.1.0/24 \
     --first_usable_ip 10.1.1.10/24 --gateway_cidr 10.1.1.1/24
sudo python3 vpc.py create-subnet --vpc vpc1 --name private --cidr 10.1.2.0/24 \
     --first_usable_ip 10.1.2.10/24 --gateway_cidr 10.1.2.1/24
```

Every subnet starts **private**. Subnets in the same VPC can always reach each other.

**2. Make one subnet public (NAT gateway)**

```bash
sudo python3 vpc.py enable-public-subnet --cidr 10.1.1.0/24 --subnet vpc1_ns_public --test_ip 8.8.8.8
sudo python3 vpc.py enable-private-subnet --cidr 10.1.2.0/24 --subnet vpc1_ns_private --test_ip 8.8.8.8
```

**3. Deploy an app and test reachability**

```bash
sudo python3 vpc.py deploy-webserver --vpc_name vpc1 --subnet_name public --port 8080
curl http://10.1.1.10:8080                                        # works: public subnet
sudo ip netns exec vpc1_ns_private curl http://10.1.1.10:8080     # works: same VPC
```

**4. Peer two VPCs, restricted to specific subnets**

```bash
sudo python3 vpc.py create-vpc --name vpc2 --cidr 10.2.0.0/16
sudo python3 vpc.py create-subnet --vpc vpc2 --name public --cidr 10.2.1.0/24 \
     --first_usable_ip 10.2.1.10/24 --gateway_cidr 10.2.1.1/24

sudo python3 vpc.py test-isolation --from_subnet vpc1_ns_public --target_ip 10.2.1.10   # blocked
sudo python3 vpc.py peer-vpc --vpc1 vpc1 --vpc2 vpc2 --vpc1_allow 10.1.1.0/24 --vpc2_allow 10.2.1.0/24
sudo python3 vpc.py test-connectivity --subnet1 vpc1_ns_public --subnet2 vpc2_ns_public --test_ip 10.2.1.10  # reachable
```

Leave out `--vpc1_allow` / `--vpc2_allow` to peer the whole VPC ranges. Peering is not transitive: if A↔B and B↔C are peered, A still can't reach C.

**5. Apply a security group**

```bash
sudo python3 vpc.py apply-policy --file policies/web_subnet.json
sudo python3 vpc.py test-port --from_subnet vpc1_ns_private --target_ip 10.1.1.10 --port 80 --expect allowed
sudo python3 vpc.py test-port --from_subnet vpc1_ns_private --target_ip 10.1.1.10 --port 22 --expect blocked
```

**6. Inspect and clean up**

```bash
sudo python3 vpc.py show --vpc vpc1     # subnets, ports, security groups, peerings, rules (checked live)
sudo python3 vpc.py delete --vpc vpc1   # or: make clean, to remove everything
```

## Command reference

| Command | What it does |
|---|---|
| `create-vpc --name --cidr [--interface]` | Create a VPC. `--interface` picks the host's internet interface (default: the one on the default route) |
| `create-subnet --vpc --name --cidr --first_usable_ip --gateway_cidr` | Add a subnet (starts private) |
| `enable-public-subnet --cidr [--subnet --test_ip]` | Allow internet access through NAT, and allow host access |
| `enable-private-subnet --cidr [--subnet --test_ip]` | Remove internet and host access |
| `deploy-webserver --vpc_name --subnet_name --port` | Start a small Python HTTP server inside a subnet |
| `peer-vpc --vpc1 --vpc2 [--vpc1_allow CIDR...] [--vpc2_allow CIDR...]` | Peer two VPCs, optionally limited to some CIDRs |
| `unpeer-vpc --vpc1 --vpc2` | Remove a peering |
| `apply-policy --file` | Apply security group rules from a JSON file |
| `remove-policy --cidr` | Remove a subnet's security group |
| `test-connectivity` / `test-isolation` / `test-port` | Ping and TCP checks between subnets |
| `list` / `show [--vpc]` | Inspect VPCs. `show` checks every rule live (✓ present / ✗ missing) |
| `delete --vpc [--subnet]` / `delete --all` | Tear down a subnet, a VPC, or everything |

Run `python3 vpc.py <command> --help` for the details of any command.

## Security group policy files

A file holds one policy or a list of them:

```json
{
  "subnet": "10.1.1.0/24",
  "default": "deny",
  "ingress": [
    {"port": 80, "protocol": "tcp", "action": "allow"},
    {"port": 22, "protocol": "tcp", "action": "allow", "source": "10.1.2.0/24"},
    {"port": "8000-8100", "protocol": "tcp", "action": "deny"},
    {"protocol": "icmp", "action": "allow"}
  ]
}
```

- **Protocols:** `tcp` and `udp` (need `port`, which can be a single port or a range), `icmp`, `all`
- **`source`** (optional) limits a rule to one CIDR
- **Rules are checked in file order** and the first match wins
- **Stateful:** replies to connections the subnet opened are always allowed
- **`default`:** `allow` (the default) lets unmatched traffic through. `deny` blocks it, which is how AWS behaves
- **The whole file is validated first.** If anything is wrong, nothing is applied. Re-applying rebuilds the chain, so edit the file and apply it again to change the rules

Examples: [`policies/web_subnet.json`](policies/web_subnet.json) and [`policies/strict_multi.json`](policies/strict_multi.json).

## Where vpcctl differs from AWS

These differences are deliberate:

- **Public vs private is decided on the host, not in the subnet's route table.** In AWS, a subnet is public because its route table sends `0.0.0.0/0` to an Internet Gateway. Here every namespace has a default route to its gateway, because the host is the router, so `vpcctl` makes the decision with host `FORWARD` rules and NAT.
- **Security groups support `deny` rules and an `allow` default.** AWS security groups only have allow rules and block everything else. Set `"default": "deny"` and use only allow rules to match AWS exactly.
- **No NACLs.** Only the stateful security group layer is simulated.
- **One host.** Availability Zones, multiple instances per subnet and IPv6 are out of scope.

## State, logs and teardown

- **`vpcctl_state.json`** records every VPC, subnet, peering and iptables rule `vpcctl` created. Delete uses it to remove exactly what was built.
- **`vpcctl.log`** keeps a timestamped history of every command that changed something.
- **`./cleanup.sh`** (or `make clean`) deletes everything, including leftovers that follow the naming convention, then confirms that no namespaces, bridges or iptables rules are left.

Commands are safe to re-run: existing resources are detected and iptables rules are never duplicated.

## Project layout

```
vpc.py           CLI entry point (argparse) and high-level operations
vpc_lib.py       Namespaces, veths, bridges, iptables, state, tests
colors.py        Terminal colours (no required dependencies)
policies/        Example security group policy files
demo.sh          End-to-end demo with 22 pass/fail checks
cleanup.sh       Full teardown with verification
Makefile         deps, check, demo, list, show, clean
```

## Lessons from building it

A few bugs that taught me something about AWS. More detail is in the [article](https://dev.to/gerald_izuchukwu/what-aws-vpc-actually-does-under-the-hood-i-rebuilt-it-on-linux-to-find-out-3iif):

- **15-character interface names.** Veth names built from VPC and subnet names failed silently. They're now short hashes (`vb<hash>` / `vn<hash>`), which is a small-scale reason AWS uses opaque IDs like `vpc-0a52…`.
- **"Private" that only looked private.** Skipping NAT made pings fail, but packets still left the host. The host now drops them explicitly. "It doesn't work" and "it's blocked" are different guarantees.
- **A bridge that changed its MAC.** Removing one subnet could change the gateway's MAC and break the others until ARP expired. Pinning it is a small version of why AWS gives every subnet a stable `.1` gateway.
- **Rules without a terminating target** dropped traffic silently, which is the same experience as a security group "connection timed out".

## Author

**Gerald Izuchukwu**, DevOps engineer. [GitHub](https://github.com/Gerald-Izuchukwu) · [dev.to](https://dev.to/gerald_izuchukwu) · [Medium](https://medium.com/@geraldlouisugwunna)

---

## Version 2: declarative config (`version_2/`)

Version 2 lets you describe your whole network in one file, **`vpcctl.yaml`**, and build it with one command, instead of running `create-vpc`, `create-subnet`, `peer-vpc` and so on one by one. It works like Terraform or Kubernetes manifests: you write what you want, and `vpcctl apply` works out what to do.

It lives in its own folder, so the original tool above is unchanged. All the original commands still work inside `version_2/` too.

> **Status:** phase 2, first version. `apply` creates and updates, but never deletes. `plan`, `destroy` and `--prune` come next.

### Quick start

```bash
cd version_2
sudo apt-get install -y python3-yaml     # the only extra dependency (or write the config as JSON)
sudo python3 vpc.py apply --dry-run      # check the file and list the steps; changes nothing
sudo python3 vpc.py apply                # build it
sudo python3 vpc.py apply                # run again: "Nothing to do — the host already matches vpcctl.yaml"
```

`apply` reads `vpcctl.yaml` by default. Use `-f other.yaml` (or `-f other.json`) for another file.

### The config file

This is the example in [`version_2/vpcctl.yaml`](version_2/vpcctl.yaml). It builds the same setup as `demo.sh`:

```yaml
vpcs:
  vpc1:
    cidr: 10.1.0.0/16
    subnets:
      public:
        cidr: 10.1.1.0/24
        type: public
        webservers: [8080, 80]
      private:
        cidr: 10.1.2.0/24          # type defaults to private
        webservers: [8080]
  vpc2:
    cidr: 10.2.0.0/16
    subnets:
      public:  { cidr: 10.2.1.0/24, type: public, webservers: [8080] }
      private: { cidr: 10.2.2.0/24 }

peerings:
  - vpcs: [vpc1, vpc2]
    allow:                         # subnet names or CIDRs; leave allow out to open the whole VPCs
      vpc1: [public]
      vpc2: [public]

policies:                          # security group files, same JSON format as apply-policy
  - policies/web_subnet.json
```

| Setting | Required | Default | Meaning |
|---|---|---|---|
| `interface` (top level or per VPC) | no | detected from the default route | Host interface used for internet access |
| `vpcs.<name>.cidr` | yes | | The VPC range |
| `subnets.<name>.cidr` | yes | | Must be inside the VPC and not overlap another subnet |
| `subnets.<name>.type` | no | `private` | `public` or `private` |
| `subnets.<name>.ip` | no | the 10th address (e.g. `10.1.1.10/24`) | The subnet's host address |
| `subnets.<name>.gateway` | no | the 1st address (e.g. `10.1.1.1/24`) | The gateway IP on the bridge |
| `subnets.<name>.webservers` | no | none | Ports to run the test web server on |
| `peerings[].vpcs` | yes, per peering | | The two VPCs to peer |
| `peerings[].allow.<vpc>` | no | the whole VPC | Subnet names or CIDRs allowed across the peering |
| `policies` | no | none | Security group policy files, relative to the config file |

You no longer write `--first_usable_ip` and `--gateway_cidr` by hand: they're worked out from the CIDR.

### How `apply` behaves

- **It checks the whole file before changing anything.** That covers overlapping VPCs or subnets, subnets outside their VPC, bad types or ports, unknown settings (typos), peerings to VPCs that aren't defined, and missing policy files. Every problem is listed at once, nothing is built, and the exit code is 1.
- **It checks the file against what already exists.** Changing an existing VPC's or subnet's CIDR, or a peering's allowed subnets, is refused with "delete it first" or "unpeer first".
- **It runs steps in a fixed order:** VPCs → subnets → public/private → peerings → web servers → security groups. Each step calls the same function as the matching CLI command.
- **It's safe to re-run.** Parts that already match are skipped. If something drifted, for example a web server died or a subnet was switched to private by hand, only that part gets fixed.
- **It stops at the first failure.** Fix the problem and run `apply` again: finished steps are skipped.

### Limitations (for now)

- **Nothing is ever deleted.** A VPC removed from the file stays on the host. Use `delete` for that.
- **Security group rules are checked late.** The rules in a policy file are only checked when they're applied, at the last step.
- **`version_2/` has its own `vpcctl_state.json`.** Don't build networks from the top-level folder and `version_2/` on the same host at the same time.

### What's in `version_2/`

```
vpc.py           The original CLI plus the `apply` command
vpc_config.py    New: reads vpcctl.yaml, checks it, fills in defaults, plans the steps
vpcctl.yaml      Example config (the demo.sh setup)
vpc_lib.py       Unchanged copy
colors.py        Unchanged copy
cleanup.sh       Unchanged copy
policies/        web_subnet.json, used by the example config
```
