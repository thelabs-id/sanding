"""Start the console, trusting forwarded client addresses only from the Docker gateway.

Caddy on the host reaches the API through Docker's loopback port, so its connections arrive from
the network gateway. Other containers on the network connect from their own addresses, so they
cannot claim a client address (which the login throttle relies on).
"""

import socket
import struct

import uvicorn


def default_gateway(route_table: str = "/proc/net/route") -> str | None:
    with open(route_table) as table:
        for line in table.readlines()[1:]:
            fields = line.split()
            if len(fields) > 2 and fields[1] == "00000000" and int(fields[3], 16) & 2:  # default route, RTF_GATEWAY
                return socket.inet_ntoa(struct.pack("<L", int(fields[2], 16)))
    return None


def main() -> None:
    gateway = default_gateway()
    uvicorn.run("sanding.web.app:app", host="0.0.0.0", port=8000, proxy_headers=bool(gateway),
                forwarded_allow_ips=gateway or "127.0.0.1", server_header=False)


if __name__ == "__main__":
    main()
