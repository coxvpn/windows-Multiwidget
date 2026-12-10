"""Core (non-graphical) logic of Mostafa-MultiWidget.

Kept free of any tkinter / tray imports so it can be tested anywhere.
"""
import datetime
import ipaddress
import json
import logging
import os
import queue
import re
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from collections import Counter
from logging.handlers import RotatingFileHandler
from urllib.parse import urlparse

import requests

__version__ = "1.2.1"
__author__ = "Mostafa Mandegari"

APP_NAME = "Mostafa MultiWidget"
LEGACY_STARTUP_NAMES = ("MyIP Widget", "Mostafa-IP-Widget")  # older versions used this name in the Windows start-up list
APP_DIR_NAME = "MyIPWidget"
REQUEST_TIMEOUT = 6
FAST_TIMEOUT = (3, 4)  # (connect, read) for the quick one-request IP check
OFFLINE_AFTER_FAILURES = 2  # consecutive failed checks before showing "No Internet"

HEADERS = {"User-Agent": f"Mostafa-MultiWidget/{__version__}", "Connection": "close"}  # no kept-open sockets

log = logging.getLogger("myip")


# --------------------------------------------------------------------------
# Files / settings
# --------------------------------------------------------------------------
def app_data_dir():
    base = os.environ.get("APPDATA") or os.path.join(os.path.expanduser("~"), ".config")
    path = os.path.join(base, APP_DIR_NAME)
    try:
        os.makedirs(path, exist_ok=True)
        return path
    except OSError:
        fallback = os.path.join(tempfile.gettempdir(), APP_DIR_NAME)
        os.makedirs(fallback, exist_ok=True)
        return fallback


def setup_logging():
    """Write a small rotating log file (the app has no console window)."""
    if log.handlers:
        return log
    log.setLevel(logging.INFO)
    try:
        handler = RotatingFileHandler(
            os.path.join(app_data_dir(), "myip-widget.log"),
            maxBytes=200_000, backupCount=1, encoding="utf-8",
        )
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
        log.addHandler(handler)
    except OSError:
        log.addHandler(logging.NullHandler())
    return log


DEFAULT_SETTINGS = {
    "x": None,
    "y": None,
    "opacity": 0.7,
    "interval": 5,
    "show_details": True,
    "pinned": False,   # False: pop-up from the tray icon; True: stays on the desktop
    "show_speed": True,
    "show_usage": True,     # today's downloaded / uploaded volume
    "show_weather": True,   # only shown once a city has been chosen
    "show_strip": True,     # the small always-visible bar beside the clock
    "strip_embed": True,    # Windows 10: build the bar into the taskbar itself (falls back to a floating bar)
    "show_rate": True,      # the dollar rate (Toman)
    "show_ping": True,      # response time of the connection (ms)
    "notify_change": True,  # a notification when the IP (or its country) changes
    "rate_api_key": "",     # optional: key of a second price service (used only when the first source fails)
    "city_auto": True,      # find the city by itself (from the IP) while no city has been chosen
    "strip_x": None,
    "strip_y": None,
    "city_name": "",
    "city_lat": None,
    "city_lon": None,
}


def _validate(key, value):
    """Return a safe value for a setting, or the default if it is invalid."""
    default = DEFAULT_SETTINGS[key]
    try:
        if key in ("x", "y", "strip_x", "strip_y"):
            if value is None:
                return None
            if isinstance(value, bool):
                return default
            return int(value)
        if key == "opacity":
            return min(1.0, max(0.2, float(value)))
        if key == "interval":
            return min(300, max(5, int(value)))
        if key in ("show_details", "pinned", "show_speed", "show_usage", "show_weather", "show_strip", "strip_embed",
                   "show_rate", "show_ping", "notify_change", "city_auto"):
            return value if isinstance(value, bool) else default
        if key == "city_name":
            return _clean(value, 60) if isinstance(value, str) else default
        if key == "rate_api_key":
            return _clean(value, 200) if isinstance(value, str) else default
        if key in ("city_lat", "city_lon"):
            if value is None or isinstance(value, bool):
                return None
            number = float(value)
            limit = 90 if key == "city_lat" else 180
            return number if -limit <= number <= limit else None
    except (TypeError, ValueError):
        pass
    return default


class Settings:
    def __init__(self, path=None):
        self.path = path or os.path.join(app_data_dir(), "settings.json")
        self.data = dict(DEFAULT_SETTINGS)

    def load(self):
        try:
            with open(self.path, "r", encoding="utf-8") as fh:
                raw = json.load(fh)
        except (OSError, ValueError):
            return self
        if isinstance(raw, dict):
            for key in DEFAULT_SETTINGS:
                if key in raw:
                    self.data[key] = _validate(key, raw[key])
        return self

    def save(self):
        tmp = self.path + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(self.data, fh, indent=2)
            os.replace(tmp, self.path)
        except OSError:
            log.exception("Could not save settings")

    def get(self, key):
        return self.data[key]

    def set(self, key, value, save=True):
        self.data[key] = _validate(key, value)
        if save:
            self.save()


# --------------------------------------------------------------------------
# Network lookups
# --------------------------------------------------------------------------
# Step 1: a cheap request that only returns the public IP (tried in order).
# ip-api.com comes first: it is the same service the original program used, and it answers over
# plain http. With a VPN / proxy that routes some sites differently from others, https services
# may see a different address than the one you actually browse with.
IP_ENDPOINTS = [
    "http://ip-api.com/json/?fields=query",
    "https://api.ipify.org?format=json",
    "https://ipv4.icanhazip.com",
    "https://ifconfig.me/ip",
]

_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f]")


def _clean(value, limit=60):
    if value is None:
        return ""
    return _CONTROL_CHARS.sub("", str(value)).strip()[:limit]


def _clean_code(value):
    value = _clean(value, 8)
    return value.upper() if re.fullmatch(r"[A-Za-z]{2}", value) else ""


def _parse_ip(text):
    text = (text or "").strip()
    return str(ipaddress.ip_address(text))  # raises ValueError if not an IP


def fetch_public_ip(http=requests, endpoints=None):
    """Return the current public IP as a string, or None if it cannot be found."""
    for url in endpoints or IP_ENDPOINTS:
        try:
            resp = http.get(url, timeout=REQUEST_TIMEOUT, headers=HEADERS)
            resp.raise_for_status()
            if "json" in url:
                data = resp.json()
                return _parse_ip(data.get("ip") or data.get("query") or "")
            return _parse_ip(resp.text)
        except Exception as exc:  # network errors, bad data, ...
            log.debug("IP source %s failed: %s", url, exc)
    return None


# Step 2: details (country, city, provider) - only asked when the IP changes.
def _coords(lat, lon):
    """(lat, lon) as floats, or (None, None) when they are missing or out of range."""
    try:
        lat, lon = float(lat), float(lon)
    except (TypeError, ValueError):
        return None, None
    if -90 <= lat <= 90 and -180 <= lon <= 180 and (lat or lon):
        return lat, lon
    return None, None


def _from_ipwho(d):
    if not d.get("success"):
        raise ValueError("ipwho.is returned an error")
    conn = d.get("connection") or {}
    lat, lon = _coords(d.get("latitude"), d.get("longitude"))
    return {
        "country": _clean(d.get("country")),
        "code": _clean_code(d.get("country_code")),
        "city": _clean(d.get("city")),
        "isp": _clean(conn.get("isp") or conn.get("org")),
        "lat": lat, "lon": lon,
    }


def _from_ipapi_co(d):
    if d.get("error"):
        raise ValueError("ipapi.co returned an error")
    lat, lon = _coords(d.get("latitude"), d.get("longitude"))
    return {
        "country": _clean(d.get("country_name")),
        "code": _clean_code(d.get("country_code")),
        "city": _clean(d.get("city")),
        "isp": _clean(d.get("org")),
        "lat": lat, "lon": lon,
    }


def _from_ip_api(d):
    if d.get("status") != "success":
        raise ValueError("ip-api returned an error")
    lat, lon = _coords(d.get("lat"), d.get("lon"))
    return {
        "country": _clean(d.get("country")),
        "code": _clean_code(d.get("countryCode")),
        "city": _clean(d.get("city")),
        "isp": _clean(d.get("isp")),
        "lat": lat, "lon": lon,
    }


DETAIL_SOURCES = [
    ("http://ip-api.com/json/{ip}", _from_ip_api),  # first: same service as the original program
    ("https://ipwho.is/{ip}", _from_ipwho),
    ("https://ipapi.co/{ip}/json/", _from_ipapi_co),
]


def lookup_location(ip, http=requests, sources=None):
    """Return {'country','code','city','isp'} for an IP, or None if all sources fail."""
    for template, parser in sources or DETAIL_SOURCES:
        try:
            resp = http.get(template.format(ip=ip), timeout=REQUEST_TIMEOUT, headers=HEADERS)
            resp.raise_for_status()
            info = parser(resp.json())
            if info["country"] or info["code"]:
                return info
        except Exception as exc:
            log.debug("Details source %s failed: %s", template, exc)
    return None


# One request for everything (same call the original program made): ip-api returns the IP, the
# country and the city together, so the flag appears after ONE round trip instead of two.
COMBINED_URL = "http://ip-api.com/json/?fields=status,query,country,countryCode,city,isp,lat,lon"


def fetch_ip_with_location(http=requests, url=COMBINED_URL):
    """(ip, location) from a single request, or None if it did not work.

    The caller falls back to the slower two-step way (IP first, details after) on None.
    """
    try:
        resp = http.get(url, timeout=FAST_TIMEOUT, headers=HEADERS)
        resp.raise_for_status()
        data = resp.json()
        info = _from_ip_api(data)
        ip = _parse_ip(data.get("query"))
        if info["country"] or info["code"]:
            return ip, info
    except Exception as exc:
        log.debug("Combined IP lookup failed: %s", exc)
    return None


def _combined_ip_api(d):
    return _parse_ip(d.get("query")), _from_ip_api(d)


def _combined_ipwho(d):
    return _parse_ip(d.get("ip")), _from_ipwho(d)


def _combined_ipapi_co(d):
    return _parse_ip(d.get("ip")), _from_ipapi_co(d)


# Services that tell the IP *and* the place in one answer, first = the one the original program used.
COMBINED_SOURCES = [
    (COMBINED_URL, _combined_ip_api),
    ("https://ipwho.is/", _combined_ipwho),
    ("https://ipapi.co/json/", _combined_ipapi_co),
]


class CombinedLookup:
    """One request for (ip, location), with backup services.

    Normal case: exactly one request per check, to the service that worked last time, so the
    speed is the same as before and no service gets more requests than before.
    Only when that service fails, the other ones are asked all at once (first good answer wins),
    so a blocked or rate-limited service no longer costs seconds of waiting.
    """

    def __init__(self, http=requests, sources=None):
        self._http = http
        self._sources = list(sources or COMBINED_SOURCES)
        self._preferred = 0

    def _ask(self, index):
        url, parser = self._sources[index]
        resp = self._http.get(url, timeout=FAST_TIMEOUT, headers=HEADERS)
        resp.raise_for_status()
        ip, info = parser(resp.json())
        if not (info["country"] or info["code"]):
            raise ValueError("no location in the answer")
        return index, ip, dict(info, source=urlparse(url).hostname)

    def __call__(self):
        from concurrent.futures import ThreadPoolExecutor, as_completed
        try:
            index, ip, info = self._ask(self._preferred)
            return ip, info
        except Exception as exc:
            log.debug("Preferred IP service failed: %s", exc)
        others = [i for i in range(len(self._sources)) if i != self._preferred]
        if not others:
            return None
        pool = ThreadPoolExecutor(max_workers=len(others))
        try:
            futures = [pool.submit(self._ask, i) for i in others]
            for done in as_completed(futures):
                try:
                    index, ip, info = done.result()
                except Exception as exc:
                    log.debug("Backup IP service failed: %s", exc)
                    continue
                self._preferred = index        # keep using the one that works
                return ip, info
        finally:
            pool.shutdown(wait=False)
        return None


def fetch_public_ip_fast(http=requests, endpoints=None):
    """Like fetch_public_ip, but asks every source at once and takes the first good answer.

    One slow or blocked source can no longer hold the others up (before: up to 4 x 6 seconds).
    """
    from concurrent.futures import ThreadPoolExecutor, as_completed
    urls = list(endpoints or IP_ENDPOINTS)

    def one(url):
        resp = http.get(url, timeout=FAST_TIMEOUT, headers=HEADERS)
        resp.raise_for_status()
        if "json" in url:
            data = resp.json()
            return _parse_ip(data.get("ip") or data.get("query") or "")
        return _parse_ip(resp.text)

    pool = ThreadPoolExecutor(max_workers=len(urls))
    try:
        futures = [pool.submit(one, url) for url in urls]
        for done in as_completed(futures):
            try:
                return done.result()
            except Exception as exc:
                log.debug("IP source failed: %s", exc)
    finally:
        pool.shutdown(wait=False)   # do not wait for the slow ones
    return None


# --------------------------------------------------------------------------
# Deciding the country (same rule as the Android app)
# --------------------------------------------------------------------------
# IP location databases only guess from the address range, and one of them can place an Iranian
# range abroad. So several are asked: an Iranian operator in the provider field of any of them
# settles it; otherwise the country most of them agree on wins (a tie: the first one asked).
IRAN_OPERATOR = re.compile(
    r"\b(iran|irancell|rightel|shatel|asiatech|parsonline|pars online|mokhaberat|hamrah)\b", re.I)


def _from_ipinfo(d):
    if d.get("error") or d.get("bogon"):
        raise ValueError("ipinfo.io returned an error")
    code = _clean_code(d.get("country"))
    if not code:
        raise ValueError("no country in the answer")
    lat = lon = None
    try:
        lat, lon = _coords(*str(d.get("loc", "")).split(","))
    except Exception:
        pass
    return {"country": "", "code": code, "city": _clean(d.get("city")),
            "isp": _clean(d.get("org")), "lat": lat, "lon": lon}


def _from_geojs(d):
    code = _clean_code(d.get("country_code"))
    if not code:
        raise ValueError("no country in the answer")
    lat, lon = _coords(d.get("latitude"), d.get("longitude"))
    return {"country": _clean(d.get("country")), "code": code, "city": _clean(d.get("city")),
            "isp": _clean(d.get("organization_name")), "lat": lat, "lon": lon}


VOTE_SOURCES = [
    ("https://ipapi.co/{ip}/json/", _from_ipapi_co),
    ("https://ipinfo.io/{ip}/json", _from_ipinfo),
    ("https://get.geojs.io/v1/ip/geo/{ip}.json", _from_geojs),
]


def _self_ipapi_co(d):
    return _parse_ip(d.get("ip")), _from_ipapi_co(d)


def _self_ipinfo(d):
    return _parse_ip(d.get("ip")), _from_ipinfo(d)


def _self_geojs(d):
    return _parse_ip(d.get("ip")), _from_geojs(d)


# The same databases asked about "my own address", so no IP is needed first: all can be asked at once.
VOTE_SELF_SOURCES = [
    ("https://ipapi.co/json/", _self_ipapi_co),
    ("https://ipinfo.io/json", _self_ipinfo),
    ("https://get.geojs.io/v1/ip/geo.json", _self_geojs),
]


def decide_location(opinions):
    """One location out of the answers of several databases (see the rule above), or None."""
    opinions = [o for o in opinions if o]
    usable = [o for o in opinions if o.get("code")]
    if not usable:
        return opinions[0] if opinions else None
    iranian = next((o for o in usable if IRAN_OPERATOR.search(o.get("isp") or "")), None)
    if iranian is not None:
        if iranian["code"] == "IR":
            return iranian
        return {"country": "Iran", "code": "IR", "city": "", "isp": iranian.get("isp", ""),
                "lat": None, "lon": None}
    votes = Counter(o["code"] for o in usable)
    most = max(votes.values())
    chosen = dict(next(o for o in usable if votes[o["code"]] == most))
    if not chosen.get("country"):          # some databases give only the code: borrow a name
        chosen["country"] = next((o["country"] for o in usable
                                  if o["code"] == chosen["code"] and o.get("country")), chosen["code"])
    return chosen


class LocationVoter:
    """Asks the other databases at the same time and decides; remembers the decision for each IP.

    It stops waiting as soon as the result can no longer change (an Iranian operator was seen, or
    the first answer is confirmed by a second one), so the usual wait is about one round trip.
    """

    def __init__(self, http=requests, sources=None, ttl=6 * 3600, wait=6, clock=time.time, self_sources=None):
        self._http = http
        self._sources = list(sources or VOTE_SOURCES)
        self._self_sources = list(self_sources or VOTE_SELF_SOURCES)
        self._ttl = ttl
        self._wait = wait
        self._clock = clock
        self._cache = {}          # ip -> (time, location)

    def cached(self, ip):
        entry = self._cache.get(ip)
        if entry and self._clock() - entry[0] < self._ttl:
            return entry[1]
        return None

    def forget(self, ip):
        self._cache.pop(ip, None)

    def _ask(self, template, parser, ip):
        resp = self._http.get(template.format(ip=ip), timeout=FAST_TIMEOUT, headers=HEADERS)
        resp.raise_for_status()
        info = parser(resp.json())
        if not info.get("code"):
            raise ValueError("no country in the answer")
        return dict(info, source=urlparse(template).hostname)

    @staticmethod
    def _settled(opinions, first_code):
        usable = [o for o in opinions if o.get("code")]
        if any(IRAN_OPERATOR.search(o.get("isp") or "") for o in usable):
            return True
        votes = Counter(o["code"] for o in usable)
        if not votes:
            return False
        code, count = votes.most_common(1)[0]
        # 3 agree: nobody can catch up. 2 agree and the first-asked one is among them: a tie would go to it.
        return count >= 3 or (count >= 2 and code == first_code)

    def decide_all(self, quick_fn):
        """Everything at the same moment: the first service (quick_fn -> (ip, location)) and the other
        databases, all asked about this PC's own address. About one round trip instead of two.
        Returns (ip, location) or None when nothing answered (then the normal way is used)."""
        answers = queue.Queue()

        def work(tag, fn):
            try:
                answers.put((tag, fn()))
            except Exception as exc:
                log.debug("Location source %s failed: %s", tag, exc)
                answers.put((tag, None))

        def ask_self(template, parser):
            resp = self._http.get(template, timeout=FAST_TIMEOUT, headers=HEADERS)
            resp.raise_for_status()
            ip, info = parser(resp.json())
            if not (ip and info.get("code")):
                raise ValueError("no IP or country in the answer")
            return ip, dict(info, source=urlparse(template).hostname)

        jobs = [("quick", quick_fn)] + [
            (t, (lambda t=t, p=p: ask_self(t, p))) for t, p in self._self_sources]
        for tag, fn in jobs:
            threading.Thread(target=work, args=(tag, fn), daemon=True).start()

        arrived = []                      # (ip, info), the first service always first in the list
        quick_ip = quick_code = None
        quick_done = False
        deadline = time.monotonic() + self._wait
        for _ in jobs:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            try:
                tag, got = answers.get(timeout=remaining)
            except queue.Empty:
                break
            if tag == "quick":
                quick_done = True
            if not got or not got[0]:
                continue
            ip, info = got
            if tag == "quick":
                arrived.insert(0, (ip, info))
                quick_ip, quick_code = ip, info.get("code")
            else:
                arrived.append((ip, info))
            # only answers about the same address count together (the VPN may switch in between)
            top_ip = Counter(a[0] for a in arrived).most_common(1)[0][0]
            if quick_ip and quick_ip in {a[0] for a in arrived}:
                top_ip = quick_ip
            same = [a[1] for a in arrived if a[0] == top_ip]
            if top_ip == quick_ip:
                first_code = quick_code
            else:        # the first service failed: the earliest answer takes its place in a tie
                first_code = same[0].get("code") if quick_done else None
            if self._settled(same, first_code):
                break
        if not arrived:
            return None
        top_ip = quick_ip if quick_ip else Counter(a[0] for a in arrived).most_common(1)[0][0]
        result = decide_location([a[1] for a in arrived if a[0] == top_ip])
        if result and result.get("code"):
            self._cache[top_ip] = (self._clock(), result)
        return top_ip, result

    def decide(self, ip, quick=None):
        opinions = [quick] if quick and (quick.get("code") or quick.get("country")) else []
        first_code = quick.get("code") if quick else None
        skip = quick.get("source") if quick else None
        todo = [(t, p) for t, p in self._sources if urlparse(t).hostname != skip]
        answers = queue.Queue()

        def work(template, parser):
            try:
                answers.put(self._ask(template, parser, ip))
            except Exception as exc:
                log.debug("Location database %s failed: %s", template, exc)
                answers.put(None)

        for template, parser in todo:
            threading.Thread(target=work, args=(template, parser), daemon=True).start()
        deadline = time.monotonic() + self._wait
        for _ in todo:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            try:
                info = answers.get(timeout=remaining)
            except queue.Empty:
                break
            if info:
                opinions.append(info)
                if self._settled(opinions, first_code):
                    break
        result = decide_location(opinions)
        if result and result.get("code"):
            self._cache[ip] = (self._clock(), result)
        return result


# --------------------------------------------------------------------------
# Background monitor
# --------------------------------------------------------------------------
def make_state(ip=None, location=None, locating=False):
    """The dictionary the user interface displays."""
    if not ip:
        return {"online": False, "ip": "", "country": "", "code": "",
                "city": "", "isp": "", "lat": None, "lon": None, "located": False,
                "locating": bool(locating)}   # locating without an IP: the network just changed
    loc = location or {}
    return {
        "online": True,
        "ip": ip,
        "country": loc.get("country", ""),
        "code": loc.get("code", ""),
        "city": loc.get("city", ""),
        "isp": loc.get("isp", ""),
        "lat": loc.get("lat"),
        "lon": loc.get("lon"),
        "located": bool(location),
        "locating": bool(locating),   # the IP is new and the country is still being decided
    }


def network_signature():
    """A cheap fingerprint of 'the way this PC reaches the internet'.

    It changes when a VPN adapter appears/disappears, a network goes up/down, an address changes,
    or the Windows proxy setting is switched (proxy-style VPNs). The monitor watches it every
    second and checks the IP at once when it changes, instead of waiting for the next timer.
    """
    parts = []
    try:
        import psutil
        stats = psutil.net_if_stats()
        for name, addrs in sorted(psutil.net_if_addrs().items()):
            st = stats.get(name)
            found = tuple(sorted(
                a.address for a in addrs
                if a.family == socket.AF_INET and not a.address.startswith("169.254.")))
            parts.append((name, bool(st and st.isup), found))
    except Exception:
        pass
    try:
        parts.append(tuple(sorted(urllib.request.getproxies().items())))
    except Exception:
        pass
    return tuple(parts)


class IPMonitor(threading.Thread):
    """Checks the public IP regularly and reports changes through on_update(state)."""

    TICK = 0.5                       # how often the loop looks at the clock and the network
    CHANGE_RECHECKS = (0, 2.5, 6)    # seconds after a network change at which the IP is checked again
    BURST_GAP = 15                   # at most one all-at-once check this often (the databases limit requests)
    SIGN_PATIENCE = 8                # seconds the 'deciding' sign may stay when nothing answers

    def __init__(self, on_update, interval_fn, fetch_ip=fetch_public_ip, lookup=lookup_location, fetch_all=None,
                 signature_fn=None, voter=None):
        super().__init__(daemon=True, name="ip-monitor")
        self._on_update = on_update
        self._interval_fn = interval_fn
        self._fetch_ip = fetch_ip
        self._lookup = lookup
        self._fetch_all = fetch_all      # optional: one request that gives (ip, location) together
        self._signature_fn = signature_fn  # optional: notices network changes (VPN on/off) at once
        self._voter = voter              # optional: decides the country by asking several databases
        self._stop_evt = threading.Event()
        self._wake = threading.Event()
        self._force = False
        self._ip = None
        self._location = None
        self._failures = 0
        self._last_state = None
        self._burst = True               # the next check asks everything at once (start, network change)
        self._last_burst = -1e9
        self._sign_deadline = 0.0

    # -- control ----------------------------------------------------------
    def refresh(self):
        self._force = True
        self._wake.set()

    def stop(self):
        self._stop_evt.set()
        self._wake.set()

    # -- work -------------------------------------------------------------
    def _read(self, force):
        """(ip, location) as far as one look can tell, or None when there is no connection."""
        if self._fetch_all is not None:
            combined = self._fetch_all()
            if combined:
                return combined
        ip = self._fetch_ip()
        if ip is None:
            return None
        if self._voter is not None:
            if force:
                self._voter.forget(ip)
            if self._voter.cached(ip) is not None:
                return ip, None                  # already decided: no need to ask again
            return ip, self._lookup(ip)
        if force or ip != self._ip or self._location is None:
            self._location = self._lookup(ip)    # the old way: look up only when the IP changed
        return ip, self._location

    def _burst_once(self, force):
        """The fast, accurate way: ask every service at the same moment. True when it gave an answer."""
        if not (self._burst and self._voter is not None and self._fetch_all is not None
                and hasattr(self._voter, "decide_all")):
            return False
        self._burst = False
        now = time.monotonic()
        if now - self._last_burst < self.BURST_GAP and not force:
            return False
        self._last_burst = now
        got = self._voter.decide_all(self._fetch_all)
        if not got:
            return False
        ip, location = got
        self._failures = 0
        self._ip, self._location = ip, location
        self._emit(make_state(ip, location), force)
        return True

    def poll_once(self, force=False):
        if self._burst_once(force):
            return
        result = self._read(force)
        if result is None:
            self._failures += 1
            sign_expired = (bool(self._last_state and self._last_state.get("locating"))
                            and time.monotonic() > self._sign_deadline)
            if self._failures >= OFFLINE_AFTER_FAILURES or self._last_state is None or force or sign_expired:
                self._ip = None
                self._location = None
                self._emit(make_state(), force)
            return
        ip, quick = result
        self._failures = 0
        if self._voter is None:
            self._ip, self._location = ip, quick
            self._emit(make_state(ip, quick), force)
            return
        if force:
            self._voter.forget(ip)
        decided = self._voter.cached(ip)
        if decided is None:
            # a new IP: show the "deciding" sign at once, the flag follows when the databases agree
            self._ip, self._location = ip, None
            self._emit(make_state(ip, None, locating=True), force)
            decided = self._voter.decide(ip, quick)
        self._ip, self._location = ip, decided
        self._emit(make_state(ip, decided), force)

    def _emit(self, state, force=False):
        if force or state != self._last_state:
            self._last_state = state
            self._on_update(state)

    def _signature(self):
        if self._signature_fn is None:
            return None
        try:
            return self._signature_fn()
        except Exception:
            return None

    def run(self):
        last_sig = self._signature()
        due = 0.0        # when the regular check is next due (0 = right away)
        extra = []       # follow-up checks after a network change (the route needs a moment to settle)
        while not self._stop_evt.is_set():
            now = time.monotonic()
            if self._force or now >= due or (extra and now >= extra[0]):
                force, self._force = self._force, False
                extra = [t for t in extra if t > now]
                started = time.monotonic()
                try:
                    self.poll_once(force)
                except Exception:
                    log.exception("Unexpected error while checking the IP")
                try:
                    wait = max(5, int(self._interval_fn()))
                except Exception:
                    wait = 10
                due = started + wait     # the time a check takes no longer adds to the wait
            self._wake.wait(timeout=self.TICK)
            self._wake.clear()
            sig = self._signature()
            if sig != last_sig:
                last_sig = sig
                t = time.monotonic()
                extra = [t + d for d in self.CHANGE_RECHECKS]
                self._burst = True
                # the old flag belongs to the old network: take it away now, the new one follows
                self._sign_deadline = t + self.SIGN_PATIENCE
                self._emit(make_state(None, locating=True))


# --------------------------------------------------------------------------
# Ping (response time)
# --------------------------------------------------------------------------
PING_URLS = [
    "http://cp.cloudflare.com/generate_204",
    "http://www.gstatic.com/generate_204",
]
PING_TIMEOUT = -1       # value reported when nothing answered


def measure_ping(http=requests, urls=None, clock=time.perf_counter):
    """Milliseconds a tiny web request takes (it follows the system proxy / VPN like the browser), or None."""
    for url in urls or PING_URLS:
        try:
            started = clock()
            resp = http.get(url, timeout=(3, 3), headers=HEADERS, allow_redirects=False)
            elapsed = clock() - started
            if getattr(resp, "status_code", 204) < 500:
                return max(1, int(round(elapsed * 1000)))
        except Exception as exc:
            log.debug("Ping to %s failed: %s", url, exc)
    return None


def format_ping(value, short=False):
    """None -> '...', PING_TIMEOUT -> 'timeout', 45 -> '45 ms' (long form: 'Ping 45 ms')."""
    if value is None:
        text = "..."
    elif value == PING_TIMEOUT:
        text = "timeout"
    else:
        text = f"{int(value)} ms"
    return text if short else f"Ping {text}"


class PingMonitor(threading.Thread):
    """Measures the response time every few seconds and reports it through on_update(ms or PING_TIMEOUT)."""

    def __init__(self, on_update, enabled_fn=lambda: True, measure=measure_ping, interval=4):
        super().__init__(daemon=True, name="ping-monitor")
        self._on_update = on_update
        self._enabled_fn = enabled_fn
        self._measure = measure
        self._interval = interval
        self._stop_evt = threading.Event()
        self._wake = threading.Event()

    def refresh(self):
        self._wake.set()

    def stop(self):
        self._stop_evt.set()
        self._wake.set()

    def poll_once(self):
        if not self._enabled_fn():
            return
        ms = self._measure()
        self._on_update(PING_TIMEOUT if ms is None else ms)

    def run(self):
        while not self._stop_evt.is_set():
            try:
                self.poll_once()
            except Exception:
                log.exception("Unexpected error while measuring the ping")
            self._wake.wait(timeout=self._interval)
            self._wake.clear()


# --------------------------------------------------------------------------
# About / updates
# --------------------------------------------------------------------------
REPO_URL = "https://github.com/coxvpn/windows-Multiwidget"
RELEASES_PAGE = REPO_URL + "/releases"
RELEASES_API = "https://api.github.com/repos/coxvpn/windows-Multiwidget/releases/latest"


def version_tuple(text):
    """'v1.2.3' -> (1, 2, 3); None if there is no number in it."""
    numbers = re.findall(r"\d+", str(text or ""))
    return tuple(int(n) for n in numbers[:3]) if numbers else None


def is_newer(latest, current):
    a, b = version_tuple(latest), version_tuple(current)
    return bool(a and b and a > b)


def check_for_update(http=requests):
    """Asks GitHub for the newest release.

    Returns {'tag': 'v1.2.1'}; {'tag': ''} when no release exists yet; None if it could not be asked.
    """
    try:
        resp = http.get(RELEASES_API, timeout=REQUEST_TIMEOUT,
                        headers={**HEADERS, "Accept": "application/vnd.github+json"})
        if getattr(resp, "status_code", getattr(resp, "status", 200)) == 404:
            return {"tag": ""}
        resp.raise_for_status()
        return {"tag": _clean(resp.json().get("tag_name"), 40)}
    except Exception as exc:
        log.debug("Update check failed: %s", exc)
        return None


# --------------------------------------------------------------------------
# Live network speed
# --------------------------------------------------------------------------
_LOOPBACK = re.compile(r"loopback|^lo\d*$", re.IGNORECASE)


def format_speed(bytes_per_second):
    """1536 -> '1.5 KB/s'."""
    value = max(0.0, float(bytes_per_second))
    if value < 1024:
        return f"{int(value)} B/s"
    if value < 1024 ** 2:
        return f"{value / 1024:.1f} KB/s"
    if value < 1024 ** 3:
        return f"{value / 1024 ** 2:.2f} MB/s"
    return f"{value / 1024 ** 3:.2f} GB/s"


def read_counters():
    """{interface: (bytes_sent, bytes_received)} - empty if it cannot be read."""
    try:
        import psutil
        return {name: (c.bytes_sent, c.bytes_recv)
                for name, c in psutil.net_io_counters(pernic=True).items()}
    except Exception:
        return {}


class SpeedMeter:
    """Current download / upload speed, worked out from the adapters' byte counters.

    With a VPN the same traffic passes through two adapters (the real one and the
    tunnel). Adding them would show double the real speed, so only the busiest
    adapter is used for each direction.
    """

    def __init__(self, reader=read_counters, clock=time.monotonic):
        self._reader = reader
        self._clock = clock
        self._prev = None
        self._prev_time = 0.0
        self.down_bytes = 0   # bytes moved during the last interval (for the daily total)
        self.up_bytes = 0

    def update(self):
        """Call about once a second. Returns (download, upload) in bytes per second."""
        now = self._clock()
        current = {name: values for name, values in self._reader().items()
                   if not _LOOPBACK.search(name)}
        down_b = up_b = 0
        seconds = 0.0
        if self._prev is not None and now > self._prev_time:
            seconds = now - self._prev_time
            for name, (sent, received) in current.items():
                before = self._prev.get(name)
                if before is None:
                    continue
                up_b = max(up_b, max(0, sent - before[0]))
                down_b = max(down_b, max(0, received - before[1]))
        self._prev, self._prev_time = current, now
        self.down_bytes, self.up_bytes = down_b, up_b
        if seconds <= 0:
            return 0.0, 0.0
        return down_b / seconds, up_b / seconds


def format_bytes(count):
    """1536 -> '1.5 KB'."""
    value = max(0.0, float(count))
    if value < 1024:
        return f"{int(value)} B"
    if value < 1024 ** 2:
        return f"{value / 1024:.1f} KB"
    if value < 1024 ** 3:
        return f"{value / 1024 ** 2:.1f} MB"
    return f"{value / 1024 ** 3:.2f} GB"


class DailyUsage:
    """Downloaded / uploaded bytes for today, kept in a small file so a restart does not lose them.

    It counts while the program is running; the total starts again at zero after midnight.
    """

    SAVE_EVERY = 30  # seconds

    def __init__(self, path=None, today=None, clock=time.monotonic):
        self.path = path or os.path.join(app_data_dir(), "usage.json")
        self._today = today or (lambda: datetime.date.today().isoformat())
        self._clock = clock
        self.date = self._today()
        self.down = 0
        self.up = 0
        self._dirty = False
        self._last_save = clock()
        self._load()

    def _load(self):
        try:
            with open(self.path, "r", encoding="utf-8") as fh:
                raw = json.load(fh)
            if isinstance(raw, dict) and raw.get("date") == self.date:
                self.down = max(0, int(raw.get("down", 0)))
                self.up = max(0, int(raw.get("up", 0)))
        except (OSError, ValueError, TypeError):
            pass

    def add(self, down_bytes, up_bytes):
        day = self._today()
        if day != self.date:
            self.date, self.down, self.up = day, 0, 0
        if down_bytes or up_bytes:
            self.down += max(0, int(down_bytes))
            self.up += max(0, int(up_bytes))
            self._dirty = True

    def save(self, force=False):
        if not self._dirty:
            return
        if not force and self._clock() - self._last_save < self.SAVE_EVERY:
            return
        tmp = self.path + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump({"date": self.date, "down": self.down, "up": self.up}, fh)
            os.replace(tmp, self.path)
            self._dirty = False
            self._last_save = self._clock()
        except OSError:
            log.exception("Could not save the daily usage")


# --------------------------------------------------------------------------
# Weather (Open-Meteo: free, no key) - for a city the user chooses
# --------------------------------------------------------------------------
GEOCODE_URL = "https://geocoding-api.open-meteo.com/v1/search"
FORECAST_URL = "https://api.open-meteo.com/v1/forecast"


def search_cities(query, http=requests, limit=8, language="fa"):
    """Cities matching a name: a list (maybe empty), or None if the search could not be made."""
    query = (query or "").strip()
    if len(query) < 2:
        return []
    try:
        resp = http.get(GEOCODE_URL, timeout=REQUEST_TIMEOUT, headers=HEADERS,
                        params={"name": query, "count": limit, "language": language, "format": "json"})
        resp.raise_for_status()
        data = resp.json()
    except Exception as exc:
        log.debug("City search failed: %s", exc)
        return None
    found = []
    for item in (data.get("results") or []) if isinstance(data, dict) else []:
        try:
            lat, lon = float(item["latitude"]), float(item["longitude"])
        except (KeyError, TypeError, ValueError):
            continue
        name = _clean(item.get("name"), 40)
        if not name or not (-90 <= lat <= 90 and -180 <= lon <= 180):
            continue
        found.append({"name": name, "region": _clean(item.get("admin1"), 40),
                      "country": _clean(item.get("country"), 40), "lat": lat, "lon": lon})
    return found


def fetch_weather(lat, lon, http=requests):
    """{'temp': degrees Celsius, 'code': WMO weather code} or None."""
    try:
        resp = http.get(FORECAST_URL, timeout=REQUEST_TIMEOUT, headers=HEADERS,
                        params={"latitude": f"{float(lat):.4f}", "longitude": f"{float(lon):.4f}",
                                "current": "temperature_2m,weather_code", "timezone": "auto"})
        resp.raise_for_status()
        current = resp.json()["current"]
        return {"temp": float(current["temperature_2m"]), "code": int(current["weather_code"])}
    except Exception as exc:
        log.debug("Weather lookup failed: %s", exc)
        return None


def weather_symbol(code):
    """A simple symbol for a WMO weather code (drawn by Segoe UI Symbol on Windows)."""
    if code == 0:
        return "\u2600"            # sun
    if code in (1, 2):
        return "\u26C5"            # sun behind cloud
    if code == 3:
        return "\u2601"            # cloud
    if code in (45, 48):
        return "\u224B"            # fog
    if code in (51, 53, 55, 56, 57, 61, 63, 65, 66, 67, 80, 81, 82):
        return "\u2602"            # rain (umbrella)
    if code in (71, 73, 75, 77, 85, 86):
        return "\u2744"            # snow
    if code in (95, 96, 99):
        return "\u26A1"            # thunderstorm
    return "\u2601"


def format_temp(celsius):
    return f"{int(round(celsius))}\u00B0C"


class WeatherMonitor(threading.Thread):
    """Looks up the weather of the chosen city now and then; reports through on_update(result)."""

    def __init__(self, on_update, location_fn, fetch=fetch_weather, interval=1800, retry=120):
        super().__init__(daemon=True, name="weather-monitor")
        self._on_update = on_update
        self._location_fn = location_fn
        self._fetch = fetch
        self._interval = interval
        self._retry = retry
        self._stop_evt = threading.Event()
        self._wake = threading.Event()

    def refresh(self):
        self._wake.set()

    def stop(self):
        self._stop_evt.set()
        self._wake.set()

    def poll_once(self):
        """Returns True when no retry is needed soon."""
        location = self._location_fn()
        if not location:
            self._on_update(None)
            return True
        result = self._fetch(*location)
        self._on_update(result)
        return result is not None

    def run(self):
        while not self._stop_evt.is_set():
            try:
                ok = self.poll_once()
            except Exception:
                log.exception("Unexpected error while checking the weather")
                ok = False
            self._wake.wait(timeout=self._interval if ok else self._retry)
            self._wake.clear()


# --------------------------------------------------------------------------
# Dollar rate (Toman) - same source and same reading rule as the Android app
# --------------------------------------------------------------------------
RATE_URL = "https://eitaa.com/talaclinic1"

_PERSIAN_DIGITS = {**{chr(0x06F0 + i): str(i) for i in range(10)},      # Persian digits
                   **{chr(0x0660 + i): str(i) for i in range(10)},      # Arabic-Indic digits
                   "\u066c": ",", "\u060c": ","}


def parse_dollar_rate(html):
    """The newest number written after the word "\u062f\u0644\u0627\u0631" on the page (digits only, e.g. '98500'), or None."""
    text = re.sub(r"<[^>]*>", " ", html or "")
    text = text.replace("&nbsp;", " ")
    text = re.sub(r"&[a-zA-Z#0-9]+;", " ", text)
    text = "".join(_PERSIAN_DIGITS.get(c, c) for c in text)
    # the line looks like "\u062f\u0644\u0627\u0631: 268,300 \u062a\u0648\u0645\u0627\u0646"; a number right after the word is the fallback
    matches = (re.findall("\u062f\u0644\u0627\u0631\\s*[:\uff1a]\\s*([0-9][0-9,.]{3,})", text)
               or re.findall("\u062f\u0644\u0627\u0631[^0-9]{0,40}([0-9][0-9,.]{3,})", text))
    if not matches:
        return None
    digits = "".join(ch for ch in matches[-1] if ch.isdigit())
    return digits if 4 <= len(digits) <= 9 else None


def fetch_dollar_rate(http=requests):
    """The dollar rate as digits, or None if the page could not be read."""
    try:
        resp = http.get(RATE_URL, timeout=REQUEST_TIMEOUT, headers=HEADERS)
        resp.raise_for_status()
        return parse_dollar_rate(resp.text)
    except Exception as exc:
        log.debug("Dollar rate lookup failed: %s", exc)
        return None


def format_rate(digits):
    """'98500' -> '$ 98,500'; '$ ...' while it is not known yet."""
    try:
        return f"$ {int(digits):,}"
    except (TypeError, ValueError):
        return "$ ..."


# Second source (only used when the key is set in settings.json and the first source failed).
RATE_API_URL = "https://arzhaam.ir/api/rates/latest"


def parse_rate_json(data):
    """The US dollar price (Toman, as digits) from a JSON answer, or None.

    Looks for the entry whose assetId is 'usd' anywhere in the answer, so a changed wrapper
    around the list does not break it.
    """
    stack = [data]
    while stack:
        item = stack.pop()
        if isinstance(item, dict):
            if item.get("assetId") == "usd" and "price" in item:
                try:
                    price = item["price"]
                    value = int(round(float(str(price).replace(",", "") if isinstance(price, str) else price)))
                except (TypeError, ValueError):
                    return None
                digits = str(value)
                return digits if 4 <= len(digits) <= 9 else None
            stack.extend(item.values())
        elif isinstance(item, list):
            stack.extend(item)
    return None


def fetch_dollar_rate_api(key, http=requests):
    """The dollar rate from the keyed second service, or None (no key, no network, bad answer)."""
    if not key:
        return None
    try:
        resp = http.get(RATE_API_URL, timeout=REQUEST_TIMEOUT, headers={**HEADERS, "X-App-Key": key})
        resp.raise_for_status()
        return parse_rate_json(resp.json())
    except Exception as exc:
        log.debug("Second dollar rate source failed: %s", exc)
        return None


RATE_CACHE_MAX_AGE = 2 * 24 * 3600   # a saved rate older than two days is not shown


def load_cached_rate(path=None, now=time.time, max_age=RATE_CACHE_MAX_AGE):
    """The last rate that was read (digits), so the bar is not empty after a restart; None if too old."""
    path = path or os.path.join(app_data_dir(), "rate.json")
    try:
        with open(path, "r", encoding="utf-8") as fh:
            raw = json.load(fh)
        digits = str(raw["digits"])
        age = now() - float(raw["time"])
        if digits.isdigit() and 4 <= len(digits) <= 9 and 0 <= age <= max_age:
            return digits
    except (OSError, ValueError, TypeError, KeyError):
        pass
    return None


def save_cached_rate(digits, path=None, now=time.time):
    path = path or os.path.join(app_data_dir(), "rate.json")
    tmp = path + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump({"digits": str(digits), "time": now()}, fh)
        os.replace(tmp, path)
    except OSError:
        log.exception("Could not save the dollar rate")


class RateMonitor(threading.Thread):
    """Reads the dollar rate now and then; reports the digits (or None) through on_update.

    If the main source fails, `fallback` (when given) is tried. Every good value goes to `save`.
    """

    def __init__(self, on_update, enabled_fn=lambda: True, fetch=fetch_dollar_rate,
                 interval=600, retry=120, fallback=None, save=None):
        super().__init__(daemon=True, name="rate-monitor")
        self._on_update = on_update
        self._enabled_fn = enabled_fn
        self._fetch = fetch
        self._fallback = fallback
        self._save = save
        self._interval = interval
        self._retry = retry
        self._stop_evt = threading.Event()
        self._wake = threading.Event()

    def refresh(self):
        self._wake.set()

    def stop(self):
        self._stop_evt.set()
        self._wake.set()

    def poll_once(self):
        """Returns True when no retry is needed soon."""
        if not self._enabled_fn():
            return True
        digits = self._fetch()
        if digits is None and self._fallback is not None:
            digits = self._fallback()
        if digits is not None:          # a failed read keeps the old value on screen
            if self._save is not None:
                self._save(digits)
            self._on_update(digits)
        return digits is not None

    def run(self):
        while not self._stop_evt.is_set():
            try:
                ok = self.poll_once()
            except Exception:
                log.exception("Unexpected error while reading the dollar rate")
                ok = False
            self._wake.wait(timeout=self._interval if ok else self._retry)
            self._wake.clear()


# --------------------------------------------------------------------------
# Windows helpers (safe no-ops elsewhere)
# --------------------------------------------------------------------------
IS_WINDOWS = sys.platform == "win32"
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
_mutex_handle = None


def system_is_dark():
    if not IS_WINDOWS:
        return False
    try:
        import winreg
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize",
        ) as key:
            return winreg.QueryValueEx(key, "AppsUseLightTheme")[0] == 0
    except OSError:
        return False


def startup_command():
    if getattr(sys, "frozen", False):
        return f'"{sys.executable}"'
    return f'"{sys.executable}" "{os.path.abspath(sys.argv[0])}"'


def is_startup_enabled():
    if not IS_WINDOWS:
        return False
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as key:
            for name in (APP_NAME,) + LEGACY_STARTUP_NAMES:
                try:
                    winreg.QueryValueEx(key, name)
                    return True
                except FileNotFoundError:
                    pass
            return False
    except OSError:
        return False


def set_startup(enabled):
    """Turn 'start with Windows' on or off. Returns True on success."""
    if not IS_WINDOWS:
        return False
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as key:
            for old in LEGACY_STARTUP_NAMES:   # no double start-up entry after the rename
                try:
                    winreg.DeleteValue(key, old)
                except FileNotFoundError:
                    pass
            if enabled:
                winreg.SetValueEx(key, APP_NAME, 0, winreg.REG_SZ, startup_command())
            else:
                try:
                    winreg.DeleteValue(key, APP_NAME)
                except FileNotFoundError:
                    pass
        return True
    except OSError:
        log.exception("Could not change the startup setting")
        return False


def acquire_single_instance():
    """Return False if another copy of the widget is already running."""
    global _mutex_handle
    if not IS_WINDOWS:
        return True
    import ctypes
    _mutex_handle = ctypes.windll.kernel32.CreateMutexW(None, False, "Local\\MyIPWidgetSingleInstance")
    return ctypes.windll.kernel32.GetLastError() != 183  # ERROR_ALREADY_EXISTS


def copy_to_clipboard(text):
    """Copy text with Windows' own 'clip' tool so it stays after the app quits."""
    if not IS_WINDOWS:
        return False
    try:
        subprocess.run(
            ["clip"], input=text.encode("ascii", "ignore"), check=True,
            creationflags=0x08000000,  # CREATE_NO_WINDOW
            timeout=5,
        )
        return True
    except Exception:
        return False
