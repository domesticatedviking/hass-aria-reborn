#!/bin/bash
# Behavioural test of the Wi-Fi Bridge's firewall, in network namespaces.
# Needs root and iproute2 with nft and/or iptables. Run from the repository:
#   sudo tools/firewall-netns-test.sh            # nftables
#   sudo tools/firewall-netns-test.sh iptables   # the iptables fallback
# It uses the real Firewall class from aria_bridge/app/bridge.py.
#   host  : the HA machine. wlan1 = scale's network (10.240.0.1), eth0 = LAN (192.168.1.50)
#   scale : a device on AriaBridge (10.240.0.50)
#   lan   : a LAN machine (192.168.1.26) with a static route to 10.240.0.0/24 via HA
set -u
BACKEND=${1:-nftables}
BRIDGE_PY=$(cd "$(dirname "$0")/.." && pwd)/aria_bridge/app/bridge.py
firewall() {  # firewall apply|remove
  ip netns exec fw_host python3 - "$1" "$BACKEND" "$BRIDGE_PY" <<'PY'
import importlib.util, logging, pathlib, sys, tempfile
logging.basicConfig(level=logging.INFO, format="  [bridge] %(message)s")
spec = importlib.util.spec_from_file_location("bridge", sys.argv[3])
bridge = importlib.util.module_from_spec(spec); sys.modules["bridge"] = bridge; spec.loader.exec_module(bridge)
class Runner(bridge.Runner):
    def run(self, *cmd, **kw):
        if sys.argv[2] == "iptables" and cmd[0] == "nft":
            raise bridge.BridgeError("nft disabled for this test")
        return super().run(*cmd, **kw)
fw = bridge.Firewall(Runner(), pathlib.Path(tempfile.mkdtemp()))
fw.backend = {"nftables": "nftables", "iptables": "iptables"}[sys.argv[2]]
fw.apply("wlan1") if sys.argv[1] == "apply" else fw.remove()
if fw.error: sys.exit(1)
PY
}
cleanup() { for n in host scale lan; do ip netns del fw_$n 2>/dev/null; done; }
cleanup
for n in host scale lan; do ip netns add fw_$n; ip -n fw_$n link set lo up; done
ip link add wlan1 netns fw_host type veth peer name s0 netns fw_scale
ip link add eth0 netns fw_host type veth peer name l0 netns fw_lan
ip -n fw_host addr add 10.240.0.1/24 dev wlan1; ip -n fw_host link set wlan1 up
ip -n fw_host addr add 192.168.1.50/24 dev eth0; ip -n fw_host link set eth0 up
ip -n fw_scale addr add 10.240.0.50/24 dev s0; ip -n fw_scale link set s0 up
ip -n fw_scale route add default via 10.240.0.1
ip -n fw_lan addr add 192.168.1.26/24 dev l0; ip -n fw_lan link set l0 up
ip -n fw_lan route add 10.240.0.0/24 via 192.168.1.50
ip netns exec fw_host sysctl -qw net.ipv4.ip_forward=1
# Someone else's rules (stand-in for Docker/HA): must survive.
ip netns exec fw_host nft add table ip other
ip netns exec fw_host nft add chain ip other c '{ type filter hook input priority 0; policy accept; }'
ip netns exec fw_host nft add rule ip other c tcp dport 9999 counter
# Listeners on the host: relay (80), HA (8123), SSH-ish (22), DNS (53/udp+tcp)
for p in 80 8123 22 53; do ip netns exec fw_host python3 -c "
import socket,sys
s=socket.socket();s.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1);s.bind(('0.0.0.0',$p));s.listen()
while True:
  c,_=s.accept();c.sendall(b'ok');c.close()" & done
for p in 53 67 123; do ip netns exec fw_host python3 -c "
import socket
s=socket.socket(socket.AF_INET,socket.SOCK_DGRAM);s.bind(('0.0.0.0',$p))
while True:
  d,a=s.recvfrom(100);s.sendto(b'ok',a)" & done
# A LAN service the scale must not reach (forwarding)
ip netns exec fw_lan python3 -c "
import socket
s=socket.socket();s.bind(('0.0.0.0',8080));s.listen()
while True:
  c,_=s.accept();c.sendall(b'ok');c.close()" &
sleep 1
tcp() { ip netns exec fw_$1 python3 -c "
import socket,sys
s=socket.socket();s.settimeout(1.5)
try:
  s.connect(('$2',$3));print('OPEN' if s.recv(2)==b'ok' else 'OPEN?')
except Exception as e: print('blocked')"; }
udp() { ip netns exec fw_$1 python3 -c "
import socket
s=socket.socket(socket.AF_INET,socket.SOCK_DGRAM);s.settimeout(1.5);s.sendto(b'q',('$2',$3))
try: s.recv(2);print('OPEN')
except Exception: print('blocked')"; }
report() {
  echo "  scale -> relay 10.240.0.1:80        : $(tcp scale 10.240.0.1 80)"
  echo "  scale -> DNS 10.240.0.1:53/udp      : $(udp scale 10.240.0.1 53)"
  echo "  scale -> DNS 10.240.0.1:53/tcp      : $(tcp scale 10.240.0.1 53)"
  echo "  scale -> DHCP 10.240.0.1:67/udp     : $(udp scale 10.240.0.1 67)"
  echo "  scale -> NTP 10.240.0.1:123/udp     : $(udp scale 10.240.0.1 123)"
  echo "  scale -> HA 10.240.0.1:8123         : $(tcp scale 10.240.0.1 8123)"
  echo "  scale -> SSH 10.240.0.1:22          : $(tcp scale 10.240.0.1 22)"
  echo "  scale -> HA's LAN IP :8123          : $(tcp scale 192.168.1.50 8123)"
  echo "  scale -> LAN machine :8080 (routed) : $(tcp scale 192.168.1.26 8080)"
  echo "  LAN -> relay 10.240.0.1:80 (route)  : $(tcp lan 10.240.0.1 80)"
  echo "  LAN -> scale 10.240.0.50 (routed)   : $(tcp lan 10.240.0.50 80)"
  echo "  LAN -> HA 192.168.1.50:8123         : $(tcp lan 192.168.1.50 8123)"
}
echo "Without the firewall:"; report
ip netns exec fw_host iptables -N OTHER_CHAIN 2>/dev/null
ip netns exec fw_host iptables -A INPUT -p tcp --dport 9998 -j OTHER_CHAIN
firewall apply || echo "APPLY FAILED"
firewall apply || echo "RE-APPLY FAILED"
echo "With the firewall ($BACKEND):"; report
firewall remove
echo "After stopping:"
echo "  nft tables : $(ip netns exec fw_host nft list tables | tr '\n' ' ')"
echo "  INPUT rules: $(ip netns exec fw_host iptables -S INPUT | grep -v '^-P' | tr '\n' ' ')"
echo "  FORWARD    : $(ip netns exec fw_host iptables -S FORWARD | grep -v '^-P' | tr '\n' ' ')"
echo "  ARIA chains: $(ip netns exec fw_host iptables -S 2>/dev/null | grep -c ARIA) (v4), $(ip netns exec fw_host ip6tables -S 2>/dev/null | grep -c ARIA) (v6)"
echo "  scale -> HA 10.240.0.1:8123 again  : $(tcp scale 10.240.0.1 8123)"
kill $(jobs -p) 2>/dev/null; wait 2>/dev/null
cleanup
