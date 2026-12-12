"""Start the console, trusting forwarded client addresses only from the Docker gateway.

Caddy on the host reaches the API through Docker's loopback port, so its connections arrive from
the network gateway. Other containers on the network connect from their own addresses, so they
cannot claim a client address (which the login throttle relies on).
"""

import logging
import os
import socket
import struct
import sys

import uvicorn


def default_gateway(route_table: str = "/proc/net/route") -> str | None:
    with open(route_table) as table:
        for line in table.readlines()[1:]:
            fields = line.split()
            if len(fields) > 2 and fields[1] == "00000000" and int(fields[3], 16) & 2:  # default route, RTF_GATEWAY
                return socket.inet_ntoa(struct.pack("<L", int(fields[2], 16)))
    return None


def main() -> None:
    # SANDING_FORWARDED_ALLOW_IPS overrides detection, for a proxy that reaches the API another way.
    trusted = os.getenv("SANDING_FORWARDED_ALLOW_IPS") or default_gateway()
    if not trusted:
        # Without a trusted proxy every client would share one throttle bucket and HTTPS forms would
        # fail their Origin check: refuse to start rather than run degraded.
        sys.exit("No default gateway found; set SANDING_FORWARDED_ALLOW_IPS to the reverse proxy's address.")
    logging.getLogger("sanding.web").warning("trusting forwarded client addresses from %s only", trusted)
    uvicorn.run("sanding.web.app:app", host="0.0.0.0", port=8000, proxy_headers=True,
                forwarded_allow_ips=trusted, server_header=False)


if __name__ == "__main__":
    main()
