#!/usr/bin/env python3
"""GeoIP country lookup from MaxMind GeoLite2 Country CSV files.

Standard library only. No pip package, no network call at lookup time.

Files expected in GEOIP_DIR (free download from MaxMind, see the
install guide):
  GeoLite2-Country-Blocks-IPv4.csv   (network, geoname_id, ...)
  GeoLite2-Country-Locations-en.csv  (geoname_id -> country code/name)

Lookup returns {"country": "US", "country_name": "United States"} or
{"country": None, "country_name": None} when the IP is private/reserved
or not found in the database. A None result is honest, never invented:
callers record country as unknown in that case.

Usage as a self-test:
    python3 geoip.py <geoip_dir> 8.8.8.8 192.168.1.50 93.184.216.34
"""

import bisect
import csv
import ipaddress
import os
import sys


class GeoIP:
    def __init__(self, geoip_dir):
        self.ranges = []  # sorted list of (start_int, end_int, iso, name)
        self.loaded = False
        if not geoip_dir:
            return
        blocks = os.path.join(geoip_dir, "GeoLite2-Country-Blocks-IPv4.csv")
        locations = os.path.join(geoip_dir, "GeoLite2-Country-Locations-en.csv")
        if not (os.path.isfile(blocks) and os.path.isfile(locations)):
            return
        loc = {}
        with open(locations, newline="", encoding="utf-8") as fh:
            for row in csv.DictReader(fh):
                gid = row.get("geoname_id", "")
                if gid:
                    loc[gid] = (
                        row.get("country_iso_code") or None,
                        row.get("country_name") or None,
                    )
        tmp = []
        with open(blocks, newline="", encoding="utf-8") as fh:
            for row in csv.DictReader(fh):
                net = row.get("network", "")
                if not net:
                    continue
                try:
                    network = ipaddress.ip_network(net, strict=False)
                except ValueError:
                    continue
                if network.version != 4:
                    continue
                gid = (
                    row.get("represented_country_geoname_id")
                    or row.get("registered_country_geoname_id")
                    or row.get("geoname_id")
                    or ""
                )
                iso, name = loc.get(gid, (None, None))
                tmp.append(
                    (int(network.network_address), int(network.broadcast_address), iso, name)
                )
        tmp.sort()
        self.ranges = tmp
        self.starts = [r[0] for r in tmp]
        self.loaded = True

    def lookup(self, ip_str):
        """Return {"country": iso|None, "country_name": name|None}."""
        try:
            ip = ipaddress.ip_address(ip_str)
        except ValueError:
            return {"country": None, "country_name": None}
        if ip.version != 4:
            return {"country": None, "country_name": None}
        if (
            ip.is_private
            or ip.is_reserved
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_multicast
            or ip.is_unspecified
        ):
            return {"country": None, "country_name": None}
        if not self.loaded:
            return {"country": None, "country_name": None}
        n = int(ip)
        idx = bisect.bisect_right(self.starts, n) - 1
        if idx < 0:
            return {"country": None, "country_name": None}
        start, end, iso, name = self.ranges[idx]
        if start <= n <= end:
            return {"country": iso, "country_name": name}
        return {"country": None, "country_name": None}


def main(argv):
    if len(argv) < 3:
        print("usage: geoip.py <geoip_dir> <ip> [ip ...]")
        return 2
    g = GeoIP(argv[1])
    print("database loaded:", g.loaded, "| ranges:", len(g.ranges))
    for ip in argv[2:]:
        print(ip, "->", g.lookup(ip))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
