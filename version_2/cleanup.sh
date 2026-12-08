#!/bin/bash
# Tear down every virtual network created by vpcctl:
# web servers, namespaces, veth pairs, bridges, iptables rules and the state entries.
# Usage: sudo ./cleanup.sh        (inside the Docker container: ./cleanup.sh)

cd "$(dirname "$0")" || exit 1

if [ "$EUID" -ne 0 ]; then
    echo "cleanup.sh must run as root (try: sudo ./cleanup.sh)"
    exit 1
fi

python3 vpc.py delete --all

echo
echo "── Verification ──"
LEFT_NS=$(ip netns list | awk '{print $1}' | grep "_ns_")
LEFT_BR=$(ip -o link show type bridge | awk -F': ' '{print $2}' | grep "^br_")
LEFT_RULES=$( (iptables -S FORWARD; iptables -S OUTPUT; iptables -t nat -S POSTROUTING) | grep "br_")

[ -z "$LEFT_NS" ]    && echo "✅ no vpcctl namespaces left"   || echo "❌ namespaces left: $LEFT_NS"
[ -z "$LEFT_BR" ]    && echo "✅ no vpcctl bridges left"      || echo "❌ bridges left: $LEFT_BR"
[ -z "$LEFT_RULES" ] && echo "✅ no vpcctl iptables rules left" || echo "❌ iptables rules left: $LEFT_RULES"
