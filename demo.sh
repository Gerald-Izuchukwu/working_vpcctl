#!/bin/bash
# End-to-end demonstration of every scenario in the brief, with a ✅/❌ check for each.
# Builds two VPCs, runs the tests, inspects, then tears everything down.
# Usage: sudo ./demo.sh            DEMO_PAUSE=3 sudo ./demo.sh   (pause between sections, for recording)
#        TEST_IP=1.1.1.1 sudo ./demo.sh                          (internet address used for NAT tests)

cd "$(dirname "$0")" || exit 1
[ "$EUID" -ne 0 ] && { echo "demo.sh must run as root (try: sudo ./demo.sh)"; exit 1; }

TEST_IP=${TEST_IP:-8.8.8.8}
PAUSE=${DEMO_PAUSE:-0}
PASS=0; FAIL=0
B=$'\033[1m'; G=$'\033[32m'; R=$'\033[31m'; C=$'\033[36m'; N=$'\033[0m'

section() { sleep "$PAUSE"; echo; echo "${B}${C}════ $1 ════${N}"; }
vpcctl()  { echo "${B}\$ vpcctl $*${N}"; python3 vpc.py "$@"; }
quiet()   { python3 vpc.py "$@" > /dev/null; }
# expect "<description>" works|blocked <command...>
expect() {
    local description=$1 wanted=$2; shift 2
    if "$@" > /dev/null 2>&1; then got=works; else got=blocked; fi
    if [ "$got" = "$wanted" ]; then echo "${G}✅ $description — $got (expected)${N}"; PASS=$((PASS+1))
    else echo "${R}❌ $description — $got, expected $wanted${N}"; FAIL=$((FAIL+1)); fi
}
ping_from() { ip netns exec "$1" ping -c2 -W1 "$2"; }
curl_from() { ip netns exec "$1" curl -s -m3 -o /dev/null "$2"; }
host_curl() { curl -s -m3 -o /dev/null "$1"; }
tcp_from()  { ip netns exec "$1" timeout 3 bash -c "</dev/tcp/$2/$3"; }

section "0. Start clean"
./cleanup.sh > /dev/null; rm -f vpcctl_state.json

section "1. Create two VPCs, each with a public and a private subnet"
vpcctl create-vpc --name vpc1 --cidr 10.1.0.0/16
vpcctl create-subnet --vpc vpc1 --name public  --cidr 10.1.1.0/24 --first_usable_ip 10.1.1.10/24 --gateway_cidr 10.1.1.1/24
vpcctl create-subnet --vpc vpc1 --name private --cidr 10.1.2.0/24 --first_usable_ip 10.1.2.10/24 --gateway_cidr 10.1.2.1/24
quiet  create-vpc --name vpc2 --cidr 10.2.0.0/16
quiet  create-subnet --vpc vpc2 --name public  --cidr 10.2.1.0/24 --first_usable_ip 10.2.1.10/24 --gateway_cidr 10.2.1.1/24
quiet  create-subnet --vpc vpc2 --name private --cidr 10.2.2.0/24 --first_usable_ip 10.2.2.10/24 --gateway_cidr 10.2.2.1/24
vpcctl enable-public-subnet --cidr 10.1.1.0/24
quiet  enable-public-subnet --cidr 10.2.1.0/24
echo "(vpc2 created the same way)"

section "2. Communication between subnets in the same VPC"
expect "vpc1 public -> vpc1 private"  works ping_from vpc1_ns_public 10.1.2.10
expect "vpc1 private -> vpc1 public"  works ping_from vpc1_ns_private 10.1.1.10
expect "vpc2 public -> vpc2 private"  works ping_from vpc2_ns_public 10.2.2.10

section "3. NAT gateway: outbound internet ($TEST_IP)"
expect "public subnet -> internet"    works   ping_from vpc1_ns_public  "$TEST_IP"
expect "private subnet -> internet"   blocked ping_from vpc1_ns_private "$TEST_IP"

section "4. Apps in the public and the private subnet"
vpcctl deploy-webserver --vpc_name vpc1 --subnet_name public  --port 8080
vpcctl deploy-webserver --vpc_name vpc1 --subnet_name private --port 8080
expect "host -> app in public subnet"               works   host_curl http://10.1.1.10:8080
expect "host -> app in private subnet"              blocked host_curl http://10.1.2.10:8080
expect "same VPC -> app in private subnet"          works   curl_from vpc1_ns_public http://10.1.2.10:8080

section "5. Different VPCs are isolated by default"
quiet  deploy-webserver --vpc_name vpc2 --subnet_name public --port 8080
expect "vpc1 public -> vpc2 public (ping)"  blocked ping_from vpc1_ns_public 10.2.1.10
expect "vpc1 public -> vpc2 app (http)"     blocked curl_from vpc1_ns_public http://10.2.1.10:8080
expect "vpc2 public -> vpc1 app (http)"     blocked curl_from vpc2_ns_public http://10.1.1.10:8080

section "6. VPC peering: only the public subnets may talk"
vpcctl peer-vpc --vpc1 vpc1 --vpc2 vpc2 --vpc1_allow 10.1.1.0/24 --vpc2_allow 10.2.1.0/24
expect "vpc1 public -> vpc2 app (allowed pair)"     works   curl_from vpc1_ns_public  http://10.2.1.10:8080
expect "vpc2 public -> vpc1 app (allowed pair)"     works   curl_from vpc2_ns_public  http://10.1.1.10:8080
expect "vpc1 private -> vpc2 public (not allowed)"  blocked ping_from vpc1_ns_private 10.2.1.10
expect "vpc2 public -> vpc1 private (not allowed)"  blocked ping_from vpc2_ns_public  10.1.2.10
vpcctl unpeer-vpc --vpc1 vpc1 --vpc2 vpc2
expect "after unpeer: vpc1 -> vpc2 app"             blocked curl_from vpc1_ns_public  http://10.2.1.10:8080

section "7. Security group policy: allow tcp/80, deny tcp/22 on the vpc1 public subnet"
quiet  deploy-webserver --vpc_name vpc1 --subnet_name public --port 80
quiet  deploy-webserver --vpc_name vpc1 --subnet_name public --port 22
expect "before policy: private -> public:22"        works   tcp_from vpc1_ns_private 10.1.1.10 22
cat policies/web_subnet.json
vpcctl apply-policy --file policies/web_subnet.json
expect "private -> public:80 (allow)"               works   tcp_from vpc1_ns_private 10.1.1.10 80
expect "private -> public:22 (deny)"                blocked tcp_from vpc1_ns_private 10.1.1.10 22
expect "private -> public:8080 (not listed)"        works   tcp_from vpc1_ns_private 10.1.1.10 8080

section "8. Inspection"
vpcctl list
vpcctl show --vpc vpc1

section "9. Teardown"
echo "${B}\$ ./cleanup.sh${N}"; ./cleanup.sh
expect "no vpcctl namespaces left"                  blocked bash -c 'ip netns list | grep -q _ns_'
expect "no vpcctl bridges left"                     blocked bash -c 'ip -o link show type bridge | grep -q " br_"'

section "10. Activity log (vpcctl.log, last lines)"
tail -n 12 vpcctl.log

echo; echo "${B}Demo result: ${G}$PASS passed${N}${B}, $([ $FAIL -eq 0 ] && echo "${G}" || echo "${R}")$FAIL failed${N}"
[ "$FAIL" -eq 0 ]
