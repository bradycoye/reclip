#!/bin/sh
set -eu

network="${RECLIP_DOCKER_NETWORK:-reclip-net}"
subnet="${RECLIP_DOCKER_SUBNET:-172.30.89.0/24}"
marker_dir="/run/reclip-egress-guard"
marker="$marker_dir/ready"

mkdir -p "$marker_dir"
cleanup_on_failure() {
    rm -f "$marker"
    docker stop reclip >/dev/null 2>&1 || true
}
trap cleanup_on_failure EXIT HUP INT TERM

case "$subnet" in
    *.*/*) ;;
    *)
        echo "Could not find an IPv4 subnet for Docker network: $network" >&2
        exit 1
        ;;
esac

if docker network inspect "$network" >/dev/null 2>&1; then
    actual_subnet="$(docker network inspect --format '{{(index .IPAM.Config 0).Subnet}}' "$network")"
    ipv6_enabled="$(docker network inspect --format '{{.EnableIPv6}}' "$network")"
    if [ "$actual_subnet" != "$subnet" ] || [ "$ipv6_enabled" = "true" ]; then
        echo "Docker network $network does not match the guarded IPv4-only subnet" >&2
        exit 1
    fi
fi

chain="RECLIP-EGRESS"
iptables -N "$chain" 2>/dev/null || true
if ! iptables -C "$chain" -m conntrack --ctstate ESTABLISHED,RELATED -j RETURN 2>/dev/null; then
    iptables -I "$chain" 1 -m conntrack --ctstate ESTABLISHED,RELATED -j RETURN
fi

for destination in \
    0.0.0.0/8 \
    10.0.0.0/8 \
    100.64.0.0/10 \
    127.0.0.0/8 \
    169.254.0.0/16 \
    172.16.0.0/12 \
    192.0.0.0/24 \
    192.0.2.0/24 \
    192.168.0.0/16 \
    198.18.0.0/15 \
    198.51.100.0/24 \
    203.0.113.0/24 \
    224.0.0.0/4 \
    240.0.0.0/4
do
    if ! iptables -C "$chain" -d "$destination" -j REJECT 2>/dev/null; then
        iptables -I "$chain" 2 -d "$destination" -j REJECT
    fi
done
if ! iptables -C "$chain" -j RETURN 2>/dev/null; then
    iptables -A "$chain" -j RETURN
fi

if ! iptables -C DOCKER-USER -s "$subnet" -j "$chain" 2>/dev/null; then
    iptables -I DOCKER-USER 1 -s "$subnet" -j "$chain"
fi

iptables -C DOCKER-USER -s "$subnet" -j "$chain"
printf '%s\n' "$subnet" > "$marker.tmp"
mv "$marker.tmp" "$marker"
trap - EXIT HUP INT TERM
docker start reclip >/dev/null 2>&1 || true
