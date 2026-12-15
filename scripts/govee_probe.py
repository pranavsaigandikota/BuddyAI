"""Look for Govee devices with LAN control enabled: multicast scan on every IPv4 interface plus a unicast sweep."""
import json
import socket
import struct
import sys
import time


def local_ipv4s() -> list[str]:
    ips = {i[4][0] for i in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET)}
    return sorted(ip for ip in ips if not ip.startswith(("127.", "169.254.")))


MSG = json.dumps({"msg": {"cmd": "scan", "data": {"account_topic": "reserve"}}}).encode()
sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
sock.bind(("", 4002))
ips = local_ipv4s()
print("interfaces:", ips)
for ip in ips:
    try:
        sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP,
                        socket.inet_aton("239.255.255.250") + socket.inet_aton(ip))
    except OSError as e:
        print("join failed on", ip, e)
sock.settimeout(0.3)
found = {}
end = time.time() + 4
sweep = [f"{ip.rsplit('.', 1)[0]}.{n}" for ip in ips for n in range(1, 255)]
while time.time() < end:
    for ip in ips:
        sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, socket.inet_aton(ip))
        sock.sendto(MSG, ("239.255.255.250", 4001))
    for target in sweep:
        sock.sendto(MSG, (target, 4001))
    sweep = []
    try:
        data, addr = sock.recvfrom(4096)
        found[addr[0]] = json.loads(data)["msg"]["data"]
    except (socket.timeout, ConnectionResetError):
        pass
print(json.dumps(found, indent=1) if found else "no Govee LAN devices answered")
