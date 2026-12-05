#!/usr/bin/env python3
"""Shared geolocation cache for the R320 watcher.

Public IPs are looked up once against ip-api.com (free, no key,
45 requests/minute) and the result is cached on disk in
<data>/geoip_cache.json — the same IP is never looked up twice.
Failed lookups are cached too (ok=false) and retried only after 24h.

Private/LAN addresses (10/8, 172.16/12, 192.168/16, 169.254/16,
100.64/10 CGNAT — which includes the Tailscale range — loopback,
multicast, broadcast, unspecified) are LOCAL: they are never looked
up and never get a public location. A location is never invented:
an IP with no cached coordinates simply has lat/lon None, and the
globe draws no arc for it.
"""

import ipaddress
import json
import os
import time
import urllib.request

CACHE_FILE = "geoip_cache.json"
MAX_NEW_LOOKUPS_PER_RUN = 10
FAIL_RETRY_SECONDS = 24 * 3600
LOOKUP_TIMEOUT = 5


def is_local_ip(ip_str):
    """True for loopback, private/LAN, CGNAT/Tailscale, link-local,
    multicast, broadcast, and unspecified addresses."""
    try:
        ip = ipaddress.ip_address(ip_str)
    except ValueError:
        return True
    if (
        ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_unspecified
        or ip.is_reserved
    ):
        return True
    if ip.version == 4:
        # ipaddress.is_private does not cover 100.64/10 (CGNAT) on
        # every Python version, and that range is the Tailscale range
        # here — treat it as local explicitly.
        if ip in ipaddress.ip_network("100.64.0.0/10"):
            return True
        if ip.is_private:
            return True
        if str(ip) == "255.255.255.255":
            return True
    return False


def load_cache(path):
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, dict):
            return data
    except (OSError, ValueError):
        pass
    return {}


def save_cache(path, cache):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(cache, fh)
    os.replace(tmp, path)


def lookup_ip(ip_str):
    """One ip-api.com lookup. Returns a cache entry dict, or None if
    the request itself failed (caller decides whether to cache that)."""
    url = (
        "http://ip-api.com/json/%s"
        "?fields=status,message,country,countryCode,city,lat,lon,query"
        % ip_str
    )
    req = urllib.request.Request(url, headers={"User-Agent": "r320-watcher/2"})
    try:
        with urllib.request.urlopen(req, timeout=LOOKUP_TIMEOUT) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
    except Exception:
        return None
    if payload.get("status") != "success":
        return {"ok": False, "ts": int(time.time())}
    lat, lon = payload.get("lat"), payload.get("lon")
    if lat is None or lon is None:
        return {"ok": False, "ts": int(time.time())}
    return {
        "ok": True,
        "lat": lat,
        "lon": lon,
        "city": payload.get("city"),
        "country": payload.get("countryCode"),
        "country_name": payload.get("country"),
        "ts": int(time.time()),
    }


def enrich(ip_str, cache, budget):
    """Return (entry_dict, budget_left, changed).

    entry_dict is {"local": True} for local IPs, the cached entry for
    known public IPs, or {"ok": False, "pending": True} for a public IP
    that still needs a lookup (budget exhausted or lookup failed).
    A failed lookup is cached (ok=false) and only retried after 24h.
    """
    if is_local_ip(ip_str):
        return {"local": True}, budget, False
    now = int(time.time())
    hit = cache.get(ip_str)
    if hit and hit.get("ok"):
        return hit, budget, False
    if hit and not hit.get("ok") and now - hit.get("ts", 0) < FAIL_RETRY_SECONDS:
        return dict(hit, pending=False), budget, False
    if budget <= 0:
        return {"ok": False, "pending": True, "ts": now}, budget, False
    entry = lookup_ip(ip_str)
    if entry is None:
        # Transport failure: do not cache, retry next run.
        return {"ok": False, "pending": True, "ts": now}, budget, False
    cache[ip_str] = entry
    return entry, budget - 1, True


def country_from_cache(cache, ip_str):
    """(country_iso, country_name) for an IP already in the cache,
    or (None, None). Never performs a lookup."""
    hit = cache.get(ip_str) if cache else None
    if hit and hit.get("ok"):
        return hit.get("country"), hit.get("country_name")
    return None, None
