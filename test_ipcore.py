import time
import json
import os
import tempfile
import unittest

import ipcore


class FakeResponse:
    def __init__(self, payload=None, text="", status=200):
        self._payload, self.text, self.status = payload, text, status

    def raise_for_status(self):
        if self.status >= 400:
            raise RuntimeError(f"HTTP {self.status}")

    def json(self):
        if self._payload is None:
            raise ValueError("no json")
        return self._payload


class FakeHttp:
    """Answers each URL from a dict; anything missing counts as a network error."""

    def __init__(self, answers):
        self.answers, self.calls = answers, []

    def get(self, url, **kwargs):
        self.calls.append(url)
        answer = self.answers.get(url)
        if answer is None:
            raise ConnectionError("offline")
        return answer


class SettingsTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.dir.name, "settings.json")

    def tearDown(self):
        self.dir.cleanup()

    def test_defaults_when_file_missing(self):
        s = ipcore.Settings(self.path).load()
        self.assertEqual(s.data, ipcore.DEFAULT_SETTINGS)

    def test_roundtrip(self):
        s = ipcore.Settings(self.path)
        s.set("x", 120)
        s.set("opacity", 0.5)
        again = ipcore.Settings(self.path).load()
        self.assertEqual(again.get("x"), 120)
        self.assertEqual(again.get("opacity"), 0.5)

    def test_bad_values_are_replaced(self):
        with open(self.path, "w") as fh:
            json.dump({"opacity": "abc", "interval": 1, "x": True, "show_details": "yes",
                       "pinned": "yes", "unknown": 1}, fh)
        s = ipcore.Settings(self.path).load()
        self.assertEqual(s.get("opacity"), 0.7)
        self.assertEqual(s.get("interval"), 5)  # clamped
        self.assertIsNone(s.get("x"))
        self.assertTrue(s.get("show_details"))
        self.assertFalse(s.get("pinned"))
        self.assertNotIn("unknown", s.data)

    def test_popup_is_the_default(self):
        self.assertFalse(ipcore.Settings(self.path).load().get("pinned"))

    def test_pinned_is_remembered(self):
        ipcore.Settings(self.path).set("pinned", True)
        self.assertTrue(ipcore.Settings(self.path).load().get("pinned"))

    def test_corrupt_file_is_ignored(self):
        with open(self.path, "w") as fh:
            fh.write("{not json")
        self.assertEqual(ipcore.Settings(self.path).load().data, ipcore.DEFAULT_SETTINGS)


class UpdateTests(unittest.TestCase):
    def test_versions_are_compared_as_numbers(self):
        self.assertTrue(ipcore.is_newer("v1.10.0", "1.9.0"))
        self.assertTrue(ipcore.is_newer("1.2", "1.1.9"))
        self.assertFalse(ipcore.is_newer("v1.1.0", "1.1.0"))
        self.assertFalse(ipcore.is_newer("v1.0.0", "1.1.0"))
        self.assertFalse(ipcore.is_newer("", "1.1.0"))
        self.assertFalse(ipcore.is_newer("latest", "1.1.0"))

    def test_check_reads_the_tag(self):
        http = FakeHttp({ipcore.RELEASES_API: FakeResponse({"tag_name": "v1.10.0"})})
        self.assertEqual(ipcore.check_for_update(http), {"tag": "v1.10.0"})

    def test_no_release_and_failure_are_different(self):
        http = FakeHttp({ipcore.RELEASES_API: FakeResponse({}, status=404)})
        self.assertEqual(ipcore.check_for_update(http), {"tag": ""})
        self.assertIsNone(ipcore.check_for_update(FakeHttp({})))


class PublicIpTests(unittest.TestCase):
    def test_first_source_works(self):
        http = FakeHttp({ipcore.IP_ENDPOINTS[0]: FakeResponse({"ip": "8.8.8.8"})})
        self.assertEqual(ipcore.fetch_public_ip(http), "8.8.8.8")
        self.assertEqual(len(http.calls), 1)

    def test_ip_api_answer_uses_query_field(self):
        http = FakeHttp({ipcore.IP_ENDPOINTS[0]: FakeResponse({"query": "5.6.7.8"})})
        self.assertEqual(ipcore.fetch_public_ip(http), "5.6.7.8")

    def test_falls_back_to_next_source(self):
        http = FakeHttp({ipcore.IP_ENDPOINTS[2]: FakeResponse(text="1.2.3.4\n")})
        self.assertEqual(ipcore.fetch_public_ip(http), "1.2.3.4")

    def test_garbage_answer_is_rejected(self):
        http = FakeHttp({url: FakeResponse(text="<html>captive portal</html>")
                         for url in ipcore.IP_ENDPOINTS[1:]})
        self.assertIsNone(ipcore.fetch_public_ip(http))

    def test_offline(self):
        self.assertIsNone(ipcore.fetch_public_ip(FakeHttp({})))

    def test_ipv6_is_accepted(self):
        http = FakeHttp({ipcore.IP_ENDPOINTS[0]: FakeResponse({"ip": "2001:4860:4860::8888"})})
        self.assertEqual(ipcore.fetch_public_ip(http), "2001:4860:4860::8888")


class LocationTests(unittest.TestCase):
    def test_ipwho(self):
        payload = {"success": True, "country": "Germany", "country_code": "de",
                   "city": "Berlin", "connection": {"isp": "Example ISP"},
                   "latitude": 52.52, "longitude": 13.405}
        http = FakeHttp({"https://ipwho.is/1.1.1.1": FakeResponse(payload)})
        self.assertEqual(ipcore.lookup_location("1.1.1.1", http),
                         {"country": "Germany", "code": "DE", "city": "Berlin", "isp": "Example ISP",
                          "lat": 52.52, "lon": 13.405})

    def test_position_from_each_source(self):
        ip_api = ipcore._from_ip_api({"status": "success", "country": "Iran", "countryCode": "IR",
                                      "city": "Tehran", "isp": "X", "lat": 35.69, "lon": 51.42})
        self.assertEqual((ip_api["lat"], ip_api["lon"]), (35.69, 51.42))
        co = ipcore._from_ipapi_co({"country_name": "Iran", "country_code": "IR", "city": "Karaj",
                                    "org": "X", "latitude": "35.83", "longitude": "50.99"})
        self.assertEqual((co["lat"], co["lon"]), (35.83, 50.99))

    def test_missing_or_wrong_position_is_none(self):
        for lat, lon in ((None, None), ("x", 1), (91, 0), (0, 181), (0, 0)):
            self.assertEqual(ipcore._coords(lat, lon), (None, None))

    def test_state_carries_the_position(self):
        loc = {"country": "Iran", "code": "IR", "city": "Tehran", "isp": "X", "lat": 35.69, "lon": 51.42}
        state = ipcore.make_state("1.2.3.4", loc)
        self.assertEqual((state["lat"], state["lon"]), (35.69, 51.42))
        offline = ipcore.make_state()
        self.assertEqual((offline["lat"], offline["lon"]), (None, None))

    def test_fallback_to_second_source(self):
        http = FakeHttp({
            "https://ipwho.is/1.1.1.1": FakeResponse({"success": False}),
            "https://ipapi.co/1.1.1.1/json/": FakeResponse(
                {"country_name": "France", "country_code": "FR", "city": "Paris", "org": "Org"}),
        })
        self.assertEqual(ipcore.lookup_location("1.1.1.1", http)["code"], "FR")

    def test_all_sources_fail(self):
        self.assertIsNone(ipcore.lookup_location("1.1.1.1", FakeHttp({})))

    def test_strange_values_are_cleaned(self):
        payload = {"success": True, "country": "Ger\x00many", "country_code": "../x",
                   "city": "A" * 500, "connection": {}}
        http = FakeHttp({"https://ipwho.is/1.1.1.1": FakeResponse(payload)})
        info = ipcore.lookup_location("1.1.1.1", http)
        self.assertEqual(info["country"], "Germany")
        self.assertEqual(info["code"], "")  # never used to build a file path
        self.assertEqual(len(info["city"]), 60)


class MonitorTests(unittest.TestCase):
    def make(self, ips, location=None):
        """A monitor whose IP answers come from the list `ips` (None = offline)."""
        seen, looked = [], []
        answers = iter(ips)

        def lookup(ip):
            looked.append(ip)
            return location

        mon = ipcore.IPMonitor(seen.append, lambda: 10, fetch_ip=lambda: next(answers), lookup=lookup)
        return mon, seen, looked

    LOC = {"country": "Germany", "code": "DE", "city": "Berlin", "isp": "X"}

    def test_reports_once_and_looks_up_once(self):
        mon, seen, looked = self.make(["1.1.1.1", "1.1.1.1", "1.1.1.1"], self.LOC)
        for _ in range(3):
            mon.poll_once()
        self.assertEqual(len(seen), 1)
        self.assertEqual(looked, ["1.1.1.1"])
        self.assertEqual(seen[0]["country"], "Germany")

    def test_new_ip_triggers_new_lookup(self):
        mon, seen, looked = self.make(["1.1.1.1", "2.2.2.2"], self.LOC)
        mon.poll_once()
        mon.poll_once()
        self.assertEqual(looked, ["1.1.1.1", "2.2.2.2"])
        self.assertEqual(len(seen), 2)

    def test_failed_details_are_retried(self):
        mon, seen, looked = self.make(["1.1.1.1", "1.1.1.1"], None)
        mon.poll_once()
        mon.poll_once()
        self.assertEqual(looked, ["1.1.1.1", "1.1.1.1"])
        self.assertFalse(seen[0]["located"])

    def test_one_failed_check_does_not_show_offline(self):
        mon, seen, _ = self.make(["1.1.1.1", None, "1.1.1.1"], self.LOC)
        for _ in range(3):
            mon.poll_once()
        self.assertEqual([s["online"] for s in seen], [True])

    def test_two_failed_checks_show_offline(self):
        mon, seen, _ = self.make(["1.1.1.1", None, None], self.LOC)
        for _ in range(3):
            mon.poll_once()
        self.assertEqual([s["online"] for s in seen], [True, False])

    def test_offline_at_startup_is_shown_immediately(self):
        mon, seen, _ = self.make([None])
        mon.poll_once()
        self.assertEqual([s["online"] for s in seen], [False])

    def test_force_always_reports(self):
        mon, seen, looked = self.make(["1.1.1.1", "1.1.1.1"], self.LOC)
        mon.poll_once()
        mon.poll_once(force=True)
        self.assertEqual(len(seen), 2)
        self.assertEqual(len(looked), 2)


class MiscTests(unittest.TestCase):
    def test_startup_helpers_are_safe_off_windows(self):
        if not ipcore.IS_WINDOWS:
            self.assertFalse(ipcore.is_startup_enabled())
            self.assertFalse(ipcore.set_startup(True))
            self.assertTrue(ipcore.acquire_single_instance())

    def test_startup_command_is_quoted(self):
        self.assertTrue(ipcore.startup_command().startswith('"'))


class SpeedTests(unittest.TestCase):
    def meter(self, readings, times):
        readings, times = iter(readings), iter(times)
        return ipcore.SpeedMeter(reader=lambda: next(readings), clock=lambda: next(times))

    def test_first_reading_is_zero(self):
        m = self.meter([{"Wi-Fi": (0, 0)}], [0.0])
        self.assertEqual(m.update(), (0.0, 0.0))

    def test_speed_is_bytes_per_second(self):
        m = self.meter([{"Wi-Fi": (0, 0)}, {"Wi-Fi": (2000, 10000)}], [0.0, 2.0])
        m.update()
        down, up = m.update()
        self.assertEqual((down, up), (5000.0, 1000.0))

    def test_loopback_is_ignored(self):
        m = self.meter([{"Loopback Pseudo-Interface 1": (0, 0), "lo": (0, 0), "Wi-Fi": (0, 0)},
                        {"Loopback Pseudo-Interface 1": (9e9, 9e9), "lo": (9e9, 9e9),
                         "Wi-Fi": (100, 300)}], [0.0, 1.0])
        m.update()
        self.assertEqual(m.update(), (300.0, 100.0))

    def test_vpn_traffic_is_not_counted_twice(self):
        m = self.meter([{"Wi-Fi": (0, 0), "VPN": (0, 0)},
                        {"Wi-Fi": (1100, 5200), "VPN": (1000, 5000)}], [0.0, 1.0])
        m.update()
        self.assertEqual(m.update(), (5200.0, 1100.0))

    def test_counter_reset_does_not_go_negative(self):
        m = self.meter([{"Wi-Fi": (5000, 5000)}, {"Wi-Fi": (10, 10)}], [0.0, 1.0])
        m.update()
        self.assertEqual(m.update(), (0.0, 0.0))

    def test_new_adapter_is_skipped_once(self):
        m = self.meter([{"Wi-Fi": (0, 0)}, {"Wi-Fi": (0, 0), "USB": (999, 999)}], [0.0, 1.0])
        m.update()
        self.assertEqual(m.update(), (0.0, 0.0))

    def test_reader_returning_nothing(self):
        m = self.meter([{}, {}], [0.0, 1.0])
        m.update()
        self.assertEqual(m.update(), (0.0, 0.0))

    def test_format(self):
        self.assertEqual(ipcore.format_speed(0), "0 B/s")
        self.assertEqual(ipcore.format_speed(999), "999 B/s")
        self.assertEqual(ipcore.format_speed(1536), "1.5 KB/s")
        self.assertEqual(ipcore.format_speed(5 * 1024 ** 2), "5.00 MB/s")
        self.assertEqual(ipcore.format_speed(-5), "0 B/s")

    def test_real_counters_are_readable(self):
        self.assertIsInstance(ipcore.read_counters(), dict)


class NewSettingsTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.dir.name, "settings.json")

    def tearDown(self):
        self.dir.cleanup()

    def test_defaults(self):
        s = ipcore.Settings(self.path).load()
        self.assertTrue(s.get("show_speed"))
        self.assertTrue(s.get("show_usage"))
        self.assertTrue(s.get("show_weather"))
        self.assertEqual(s.get("city_name"), "")
        self.assertIsNone(s.get("city_lat"))

    def test_city_roundtrip(self):
        s = ipcore.Settings(self.path)
        s.set("city_name", "\u062a\u0647\u0631\u0627\u0646")
        s.set("city_lat", 35.69)
        s.set("city_lon", 51.42)
        again = ipcore.Settings(self.path).load()
        self.assertEqual(again.get("city_name"), "\u062a\u0647\u0631\u0627\u0646")
        self.assertEqual((again.get("city_lat"), again.get("city_lon")), (35.69, 51.42))

    def test_bad_city_values(self):
        with open(self.path, "w") as fh:
            json.dump({"city_lat": 999, "city_lon": "abc", "city_name": 5, "show_speed": "no"}, fh)
        s = ipcore.Settings(self.path).load()
        self.assertIsNone(s.get("city_lat"))
        self.assertIsNone(s.get("city_lon"))
        self.assertEqual(s.get("city_name"), "")
        self.assertTrue(s.get("show_speed"))


class UsageTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.dir.name, "usage.json")
        self.day = ["2026-11-15"]
        self.now = [0.0]

    def tearDown(self):
        self.dir.cleanup()

    def make(self):
        return ipcore.DailyUsage(self.path, today=lambda: self.day[0], clock=lambda: self.now[0])

    def test_adds_up(self):
        u = self.make()
        u.add(1000, 10)
        u.add(500, 5)
        self.assertEqual((u.down, u.up), (1500, 15))

    def test_survives_restart_same_day(self):
        u = self.make()
        u.add(1000, 10)
        u.save(force=True)
        again = self.make()
        self.assertEqual((again.down, again.up), (1000, 10))

    def test_new_day_starts_at_zero(self):
        u = self.make()
        u.add(1000, 10)
        u.save(force=True)
        self.day[0] = "2026-11-16"
        self.assertEqual((self.make().down, self.make().up), (0, 0))
        u.add(7, 1)
        self.assertEqual((u.down, u.up), (7, 1))

    def test_save_is_throttled(self):
        u = self.make()
        u.add(1, 1)
        u.save()
        self.assertFalse(os.path.exists(self.path))
        self.now[0] = 31
        u.save()
        self.assertTrue(os.path.exists(self.path))

    def test_negative_and_corrupt_input(self):
        u = self.make()
        u.add(-5, -5)
        self.assertEqual((u.down, u.up), (0, 0))
        with open(self.path, "w") as fh:
            fh.write("garbage")
        self.assertEqual(self.make().down, 0)

    def test_speed_meter_reports_bytes_for_the_total(self):
        readings = iter([{"Wi-Fi": (0, 0), "VPN": (0, 0)}, {"Wi-Fi": (110, 520), "VPN": (100, 500)}])
        times = iter([0.0, 2.0])
        m = ipcore.SpeedMeter(reader=lambda: next(readings), clock=lambda: next(times))
        m.update()
        down, up = m.update()
        self.assertEqual((m.down_bytes, m.up_bytes), (520, 110))
        self.assertEqual((down, up), (260.0, 55.0))

    def test_format_bytes(self):
        self.assertEqual(ipcore.format_bytes(0), "0 B")
        self.assertEqual(ipcore.format_bytes(1536), "1.5 KB")
        self.assertEqual(ipcore.format_bytes(5 * 1024 ** 2), "5.0 MB")
        self.assertEqual(ipcore.format_bytes(3 * 1024 ** 3), "3.00 GB")


class WeatherTests(unittest.TestCase):
    CITY = {"results": [
        {"name": "Tehran", "latitude": 35.69, "longitude": 51.42, "country": "Iran", "admin1": "Tehran"},
        {"name": "Bad", "latitude": 999, "longitude": 0},
        {"name": "", "latitude": 1, "longitude": 1},
        {"latitude": 1},
    ]}

    def test_search_keeps_only_valid_results(self):
        http = FakeHttp({ipcore.GEOCODE_URL: FakeResponse(self.CITY)})
        found = ipcore.search_cities("Tehran", http)
        self.assertEqual(len(found), 1)
        self.assertEqual((found[0]["name"], found[0]["lat"], found[0]["lon"]), ("Tehran", 35.69, 51.42))

    def test_search_no_match_vs_failure(self):
        self.assertEqual(ipcore.search_cities("zzzz", FakeHttp({ipcore.GEOCODE_URL: FakeResponse({})})), [])
        self.assertIsNone(ipcore.search_cities("Tehran", FakeHttp({})))
        self.assertEqual(ipcore.search_cities(" a ", FakeHttp({})), [])

    def test_weather(self):
        payload = {"current": {"temperature_2m": 12.6, "weather_code": 3}}
        http = FakeHttp({ipcore.FORECAST_URL: FakeResponse(payload)})
        self.assertEqual(ipcore.fetch_weather(35.69, 51.42, http), {"temp": 12.6, "code": 3})

    def test_weather_failures(self):
        self.assertIsNone(ipcore.fetch_weather(1, 1, FakeHttp({})))
        self.assertIsNone(ipcore.fetch_weather(1, 1, FakeHttp({ipcore.FORECAST_URL: FakeResponse({"x": 1})})))

    def test_symbols_and_temperature(self):
        self.assertEqual(ipcore.weather_symbol(0), "\u2600")
        self.assertEqual(ipcore.weather_symbol(63), "\u2602")
        self.assertEqual(ipcore.weather_symbol(75), "\u2744")
        self.assertEqual(ipcore.weather_symbol(95), "\u26A1")
        self.assertEqual(ipcore.weather_symbol(12345), "\u2601")
        self.assertEqual(ipcore.format_temp(12.6), "13\u00B0C")
        self.assertEqual(ipcore.format_temp(-0.4), "0\u00B0C")
        self.assertEqual(ipcore.format_temp(-7.2), "-7\u00B0C")

    def test_monitor(self):
        seen = []
        result = {"temp": 1.0, "code": 0}
        m = ipcore.WeatherMonitor(seen.append, lambda: (1.0, 2.0), fetch=lambda lat, lon: result)
        self.assertTrue(m.poll_once())
        self.assertEqual(seen, [result])
        failing = ipcore.WeatherMonitor(seen.append, lambda: (1.0, 2.0), fetch=lambda lat, lon: None)
        self.assertFalse(failing.poll_once())
        nothing = ipcore.WeatherMonitor(seen.append, lambda: None)
        self.assertTrue(nothing.poll_once())
        self.assertEqual(seen[-1], None)


class DollarRateTests(unittest.TestCase):
    def test_newest_line_wins_and_persian_digits_work(self):
        html = "<p>\u062f\u0644\u0627\u0631: 98,500 \u062a\u0648\u0645\u0627\u0646</p><p>\u062f\u0644\u0627\u0631: \u06f9\u06f9\u066c\u06f1\u06f0\u06f0 \u062a\u0648\u0645\u0627\u0646</p>"
        self.assertEqual(ipcore.parse_dollar_rate(html), "99100")

    def test_number_after_the_word_is_the_fallback(self):
        self.assertEqual(ipcore.parse_dollar_rate("<b>\u0642\u06cc\u0645\u062a \u062f\u0644\u0627\u0631 \u0627\u0645\u0631\u0648\u0632 105,200</b>"), "105200")

    def test_nothing_or_nonsense(self):
        self.assertIsNone(ipcore.parse_dollar_rate("hello"))
        self.assertIsNone(ipcore.parse_dollar_rate(""))
        self.assertIsNone(ipcore.parse_dollar_rate(None))
        self.assertIsNone(ipcore.parse_dollar_rate("\u062f\u0644\u0627\u0631: 12,3"))

    def test_fetch(self):
        page = "\u062f\u0644\u0627\u0631: 98,500 \u062a\u0648\u0645\u0627\u0646"
        http = FakeHttp({ipcore.RATE_URL: FakeResponse(text=page)})
        self.assertEqual(ipcore.fetch_dollar_rate(http), "98500")
        self.assertIsNone(ipcore.fetch_dollar_rate(FakeHttp({})))
        self.assertIsNone(ipcore.fetch_dollar_rate(FakeHttp({ipcore.RATE_URL: FakeResponse(status=500)})))

    def test_format(self):
        self.assertEqual(ipcore.format_rate("98500"), "$ 98,500")
        self.assertEqual(ipcore.format_rate(None), "$ ...")
        self.assertEqual(ipcore.format_rate("abc"), "$ ...")

    def test_monitor(self):
        seen = []
        ok = ipcore.RateMonitor(seen.append, fetch=lambda: "98500")
        self.assertTrue(ok.poll_once())
        self.assertEqual(seen, ["98500"])
        failing = ipcore.RateMonitor(seen.append, fetch=lambda: None)
        self.assertFalse(failing.poll_once())
        self.assertEqual(seen, ["98500"])          # a failed read tells nobody: the old value stays
        off = ipcore.RateMonitor(seen.append, enabled_fn=lambda: False, fetch=lambda: "1")
        self.assertTrue(off.poll_once())
        self.assertEqual(seen, ["98500"])


class RateFallbackTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.path = os.path.join(self.dir.name, "rate.json")

    def test_json_wrapper_does_not_matter(self):
        flat = [{"assetId": "eur", "price": 311690}, {"assetId": "usd", "price": 284200}]
        wrapped = {"data": {"rates": flat}, "meta": {"source": "live"}}
        self.assertEqual(ipcore.parse_rate_json(flat), "284200")
        self.assertEqual(ipcore.parse_rate_json(wrapped), "284200")
        self.assertEqual(ipcore.parse_rate_json([{"assetId": "usd", "price": "284,200"}]), "284200")

    def test_json_nonsense(self):
        self.assertIsNone(ipcore.parse_rate_json({"data": []}))
        self.assertIsNone(ipcore.parse_rate_json([{"assetId": "eur", "price": 1000}]))
        self.assertIsNone(ipcore.parse_rate_json([{"assetId": "usd", "price": "abc"}]))
        self.assertIsNone(ipcore.parse_rate_json([{"assetId": "usd", "price": 12}]))
        self.assertIsNone(ipcore.parse_rate_json(None))

    def test_api_needs_a_key_and_sends_it(self):
        http = FakeHttp({ipcore.RATE_API_URL: FakeResponse(payload=[{"assetId": "usd", "price": 284200}])})
        self.assertIsNone(ipcore.fetch_dollar_rate_api("", http))
        self.assertEqual(http.calls, [])                       # no key: nothing is even asked
        self.assertEqual(ipcore.fetch_dollar_rate_api("k", http), "284200")
        self.assertIsNone(ipcore.fetch_dollar_rate_api("k", FakeHttp({})))
        self.assertIsNone(ipcore.fetch_dollar_rate_api("k", FakeHttp({ipcore.RATE_API_URL: FakeResponse(status=403)})))

    def test_fallback_runs_only_when_the_main_source_fails(self):
        seen, saved = [], []
        both = ipcore.RateMonitor(seen.append, fetch=lambda: "98500", fallback=lambda: "1", save=saved.append)
        self.assertTrue(both.poll_once())
        self.assertEqual((seen, saved), (["98500"], ["98500"]))
        backup = ipcore.RateMonitor(seen.append, fetch=lambda: None, fallback=lambda: "99000", save=saved.append)
        self.assertTrue(backup.poll_once())
        self.assertEqual((seen[-1], saved[-1]), ("99000", "99000"))
        none = ipcore.RateMonitor(seen.append, fetch=lambda: None, fallback=lambda: None, save=saved.append)
        self.assertFalse(none.poll_once())
        self.assertEqual(len(seen), 2)

    def test_cache_round_trip_and_age(self):
        self.assertIsNone(ipcore.load_cached_rate(self.path))
        ipcore.save_cached_rate("98500", self.path, now=lambda: 1000.0)
        self.assertEqual(ipcore.load_cached_rate(self.path, now=lambda: 1000.0 + 3600), "98500")
        self.assertIsNone(ipcore.load_cached_rate(self.path, now=lambda: 1000.0 + 3 * 24 * 3600))   # too old
        self.assertIsNone(ipcore.load_cached_rate(self.path, now=lambda: 500.0))                     # clock went back

    def test_broken_cache_file_is_ignored(self):
        with open(self.path, "w", encoding="utf-8") as fh:
            fh.write("{not json")
        self.assertIsNone(ipcore.load_cached_rate(self.path))
        with open(self.path, "w", encoding="utf-8") as fh:
            json.dump({"digits": "abc", "time": 1}, fh)
        self.assertIsNone(ipcore.load_cached_rate(self.path, now=lambda: 2.0))

    def test_key_setting_is_a_clean_string(self):
        self.assertEqual(ipcore._validate("rate_api_key", " abc\n"), "abc")
        self.assertEqual(ipcore._validate("rate_api_key", 5), "")
        self.assertEqual(ipcore.DEFAULT_SETTINGS["rate_api_key"], "")


class FirstRunDefaultTests(unittest.TestCase):
    def test_new_install_shows_everything_by_itself(self):
        d = ipcore.DEFAULT_SETTINGS
        for key in ("show_strip", "strip_embed", "show_speed", "show_usage", "show_weather",
                    "show_rate", "city_auto"):
            self.assertTrue(d[key], key)
        self.assertIsNone(d["city_lat"])

    def test_new_switches_are_validated(self):
        self.assertTrue(ipcore._validate("show_rate", "yes"))      # not a bool: back to the default
        self.assertFalse(ipcore._validate("city_auto", False))


class CombinedLookupTests(unittest.TestCase):
    GOOD = {"status": "success", "query": "1.2.3.4", "country": "Iran", "countryCode": "IR",
            "city": "Tehran", "isp": "X", "lat": 35.7, "lon": 51.4}

    def test_one_request_gives_ip_and_location(self):
        http = FakeHttp({ipcore.COMBINED_URL: FakeResponse(self.GOOD)})
        ip, loc = ipcore.fetch_ip_with_location(http)
        self.assertEqual(ip, "1.2.3.4")
        self.assertEqual(loc["code"], "IR")
        self.assertEqual(len(http.calls), 1)

    def test_failure_returns_none(self):
        self.assertIsNone(ipcore.fetch_ip_with_location(FakeHttp({})))

    def test_monitor_uses_single_request_and_skips_second_step(self):
        states = []
        def boom(*a):
            raise AssertionError("two-step path must not run")
        mon = ipcore.IPMonitor(states.append, lambda: 10, fetch_ip=boom, lookup=boom,
                               fetch_all=lambda: ("1.2.3.4", {"country": "Iran", "code": "IR"}))
        mon.poll_once()
        self.assertEqual(states[-1]["ip"], "1.2.3.4")
        self.assertTrue(states[-1]["located"])

    def test_monitor_falls_back_when_combined_fails(self):
        states = []
        mon = ipcore.IPMonitor(states.append, lambda: 10, fetch_ip=lambda: "5.6.7.8",
                               lookup=lambda ip: {"country": "Iran", "code": "IR"},
                               fetch_all=lambda: None)
        mon.poll_once()
        self.assertEqual(states[-1]["ip"], "5.6.7.8")

    def test_parallel_ip_fallback_takes_first_good_answer(self):
        http = FakeHttp({"https://b": FakeResponse(text="9.9.9.9")})
        self.assertEqual(ipcore.fetch_public_ip_fast(http, ["https://a", "https://b"]), "9.9.9.9")
        self.assertIsNone(ipcore.fetch_public_ip_fast(FakeHttp({}), ["https://a"]))


class NetworkChangeTests(unittest.TestCase):
    def test_network_change_triggers_immediate_check(self):
        polls, sig = [], ["a"]
        mon = ipcore.IPMonitor(lambda s: None, lambda: 1000, fetch_ip=lambda: polls.append(1) or "1.1.1.1",
                               lookup=lambda ip: {"country": "X", "code": "XX"}, signature_fn=lambda: sig[0])
        mon.TICK = 0.05
        mon.CHANGE_RECHECKS = (0.1,)
        mon.start()
        try:
            time.sleep(0.3)
            before = len(polls)
            sig[0] = "b"                      # e.g. the VPN was switched on
            time.sleep(0.5)
            self.assertGreater(len(polls), before)   # checked long before the 1000 s timer
        finally:
            mon.stop()
            mon.join(2)

    def test_signature_is_comparable(self):
        self.assertEqual(ipcore.network_signature() == ipcore.network_signature(), True)


class BackupSourceTests(unittest.TestCase):
    IPAPI = {"status": "success", "query": "1.2.3.4", "country": "Iran", "countryCode": "IR", "city": "Tehran", "isp": "A"}
    IPWHO = {"success": True, "ip": "5.6.7.8", "country": "Germany", "country_code": "DE", "city": "Berlin",
             "connection": {"isp": "B"}}

    def test_primary_only_one_request(self):
        http = FakeHttp({ipcore.COMBINED_URL: FakeResponse(self.IPAPI)})
        ip, loc = ipcore.CombinedLookup(http)()
        self.assertEqual((ip, loc["code"]), ("1.2.3.4", "IR"))
        self.assertEqual(len(http.calls), 1)

    def test_backup_used_when_primary_fails_and_then_remembered(self):
        http = FakeHttp({"https://ipwho.is/": FakeResponse(self.IPWHO)})
        lookup = ipcore.CombinedLookup(http)
        ip, loc = lookup()
        self.assertEqual((ip, loc["code"]), ("5.6.7.8", "DE"))
        http.calls.clear()
        lookup()
        self.assertEqual(http.calls, ["https://ipwho.is/"])     # now it goes straight to the one that works

    def test_all_fail_returns_none(self):
        self.assertIsNone(ipcore.CombinedLookup(FakeHttp({}))())

    def test_bad_answer_is_not_accepted(self):
        http = FakeHttp({ipcore.COMBINED_URL: FakeResponse({"status": "fail"})})
        self.assertIsNone(ipcore.CombinedLookup(http)())


class PingTests(unittest.TestCase):
    def test_measure_and_format(self):
        ticks = iter([10.0, 10.045])
        http = FakeHttp({"http://x": FakeResponse(text="")})
        http.answers["http://x"].status_code = 204
        ms = ipcore.measure_ping(http, ["http://x"], clock=lambda: next(ticks))
        self.assertEqual(ms, 45)
        self.assertEqual(ipcore.format_ping(45), "Ping 45 ms")
        self.assertEqual(ipcore.format_ping(45, short=True), "45 ms")
        self.assertEqual(ipcore.format_ping(ipcore.PING_TIMEOUT, short=True), "timeout")
        self.assertEqual(ipcore.format_ping(None, short=True), "...")

    def test_unreachable_is_none(self):
        self.assertIsNone(ipcore.measure_ping(FakeHttp({}), ["http://x", "http://y"]))

    def test_monitor_reports_and_respects_switch(self):
        got, on = [], [True]
        mon = ipcore.PingMonitor(got.append, enabled_fn=lambda: on[0], measure=lambda: 30)
        mon.poll_once()
        on[0] = False
        mon.poll_once()
        self.assertEqual(got, [30])
        on[0] = True
        mon._measure = lambda: None
        mon.poll_once()
        self.assertEqual(got, [30, ipcore.PING_TIMEOUT])

    def test_new_settings_are_booleans(self):
        self.assertIs(ipcore.DEFAULT_SETTINGS["show_ping"], True)
        self.assertIs(ipcore.DEFAULT_SETTINGS["notify_change"], True)
        self.assertEqual(ipcore._validate("show_ping", "yes"), True)   # invalid -> default
        self.assertEqual(ipcore._validate("notify_change", False), False)


class VotingTests(unittest.TestCase):
    def info(self, code, country="", isp="X", source=None):
        d = {"country": country, "code": code, "city": "", "isp": isp, "lat": None, "lon": None}
        if source:
            d["source"] = source
        return d

    def test_majority_wins_and_name_is_borrowed(self):
        got = ipcore.decide_location([self.info("DE", "Germany"), self.info("NL"), self.info("NL")])
        self.assertEqual(got["code"], "NL")
        self.assertEqual(got["country"], "NL")           # no database gave a name: the code is shown
        got = ipcore.decide_location([self.info("NL"), self.info("NL", "Netherlands"), self.info("DE", "Germany")])
        self.assertEqual(got["country"], "Netherlands")

    def test_tie_goes_to_the_first_asked(self):
        got = ipcore.decide_location([self.info("DE", "Germany"), self.info("NL", "Netherlands")])
        self.assertEqual(got["code"], "DE")

    def test_iranian_operator_overrides_everything(self):
        got = ipcore.decide_location([self.info("DE", "Germany"), self.info("DE", "Germany"),
                                      self.info("DE", "Germany", isp="Irancell Telecom")])
        self.assertEqual((got["code"], got["country"]), ("IR", "Iran"))

    def test_nothing_usable(self):
        self.assertIsNone(ipcore.decide_location([]))
        self.assertEqual(ipcore.decide_location([{"country": "Iran", "code": ""}])["country"], "Iran")

    def test_voter_asks_others_decides_and_caches(self):
        http = FakeHttp({
            "https://ipapi.co/9.9.9.9/json/": FakeResponse({"country_name": "Germany", "country_code": "DE", "org": "A"}),
            "https://ipinfo.io/9.9.9.9/json": FakeResponse({"country": "DE", "org": "B"}),
            "https://get.geojs.io/v1/ip/geo/9.9.9.9.json": FakeResponse({"country_code": "FR", "country": "France"}),
        })
        voter = ipcore.LocationVoter(http)
        got = voter.decide("9.9.9.9", self.info("DE", "Germany", source="ipwho.is"))
        self.assertEqual(got["code"], "DE")
        self.assertEqual(voter.cached("9.9.9.9")["code"], "DE")
        voter.forget("9.9.9.9")
        self.assertIsNone(voter.cached("9.9.9.9"))

    def test_voter_skips_the_database_that_gave_the_first_answer(self):
        http = FakeHttp({"https://ipinfo.io/9.9.9.9/json": FakeResponse({"country": "DE"}),
                         "https://get.geojs.io/v1/ip/geo/9.9.9.9.json": FakeResponse({"country_code": "DE"})})
        ipcore.LocationVoter(http, wait=2).decide("9.9.9.9", self.info("DE", "Germany", source="ipapi.co"))
        self.assertFalse(any("ipapi.co" in c for c in http.calls))

    def test_voter_cache_expires(self):
        now = [1000.0]
        voter = ipcore.LocationVoter(FakeHttp({}), ttl=10, wait=1, clock=lambda: now[0])
        voter.decide("1.2.3.4", self.info("DE", "Germany"))
        self.assertIsNotNone(voter.cached("1.2.3.4"))
        now[0] += 11
        self.assertIsNone(voter.cached("1.2.3.4"))


class LocatingStateTests(unittest.TestCase):
    def make(self, quick, voter):
        states = []
        mon = ipcore.IPMonitor(states.append, lambda: 10, fetch_all=lambda: ("1.2.3.4", quick), voter=voter)
        return mon, states

    def test_new_ip_shows_the_sign_first_then_the_decided_flag(self):
        class Voter:
            def __init__(s): s.cache = {}
            def cached(s, ip): return s.cache.get(ip)
            def forget(s, ip): s.cache.pop(ip, None)
            def decide(s, ip, quick):
                s.cache[ip] = {"country": "Germany", "code": "DE", "city": "", "isp": ""}
                return s.cache[ip]
        mon, states = self.make({"country": "Iran", "code": "IR", "city": "", "isp": ""}, Voter())
        mon.poll_once()
        self.assertEqual(len(states), 2)
        self.assertTrue(states[0]["locating"] and states[0]["code"] == "" and states[0]["ip"] == "1.2.3.4")
        self.assertFalse(states[1]["locating"])
        self.assertEqual(states[1]["code"], "DE")           # the vote beat the first answer
        mon.poll_once()                                      # same IP again: no sign, no new vote
        self.assertEqual(len(states), 2)

    def test_without_voter_nothing_changes(self):
        mon, states = self.make({"country": "Iran", "code": "IR", "city": "", "isp": ""}, None)
        mon.poll_once()
        self.assertEqual(len(states), 1)
        self.assertFalse(states[0]["locating"])

    def test_force_votes_again(self):
        calls = []
        class Voter:
            cache = {}
            def cached(s, ip): return s.cache.get(ip)
            def forget(s, ip): s.cache.pop(ip, None)
            def decide(s, ip, quick):
                calls.append(ip)
                s.cache[ip] = {"country": "Germany", "code": "DE", "city": "", "isp": ""}
                return s.cache[ip]
        mon, states = self.make({"country": "Germany", "code": "DE", "city": "", "isp": ""}, Voter())
        mon.poll_once()
        mon.poll_once(force=True)
        self.assertEqual(len(calls), 2)


class BurstAndSignTests(unittest.TestCase):
    def quick(self, ip, code, country=""):
        return lambda: (ip, {"country": country, "code": code, "city": "", "isp": "", "lat": None, "lon": None,
                             "source": "ip-api.com"})

    def selfs(self, ip, code):
        return {"https://ipapi.co/json/": FakeResponse({"ip": ip, "country_code": code, "country_name": code}),
                "https://ipinfo.io/json": FakeResponse({"ip": ip, "country": code}),
                "https://get.geojs.io/v1/ip/geo.json": FakeResponse({"ip": ip, "country_code": code})}

    def test_decide_all_one_round(self):
        voter = ipcore.LocationVoter(FakeHttp(self.selfs("8.8.8.8", "DE")), wait=2)
        ip, loc = voter.decide_all(self.quick("8.8.8.8", "DE", "Germany"))
        self.assertEqual((ip, loc["code"], loc["country"]), ("8.8.8.8", "DE", "Germany"))
        self.assertEqual(voter.cached("8.8.8.8")["code"], "DE")

    def test_decide_all_ignores_answers_about_another_address(self):
        http = FakeHttp({**self.selfs("7.7.7.7", "FR")})        # the VPN switched in between
        voter = ipcore.LocationVoter(http, wait=2)
        ip, loc = voter.decide_all(self.quick("8.8.8.8", "DE", "Germany"))
        self.assertEqual((ip, loc["code"]), ("8.8.8.8", "DE"))

    def test_decide_all_without_first_service(self):
        voter = ipcore.LocationVoter(FakeHttp(self.selfs("8.8.8.8", "NL")), wait=2)
        ip, loc = voter.decide_all(lambda: None)
        self.assertEqual((ip, loc["code"]), ("8.8.8.8", "NL"))

    def test_decide_all_nothing_answers(self):
        self.assertIsNone(ipcore.LocationVoter(FakeHttp({}), wait=1).decide_all(lambda: None))

    def test_iranian_operator_settles_a_burst(self):
        http = FakeHttp({"https://ipinfo.io/json": FakeResponse({"ip": "5.5.5.5", "country": "DE", "org": "AS1 Irancell"})})
        ip, loc = ipcore.LocationVoter(http, wait=2).decide_all(self.quick("5.5.5.5", "DE", "Germany"))
        self.assertEqual(loc["code"], "IR")

    def test_network_change_removes_the_old_flag_at_once(self):
        states, sig = [], ["a"]
        voter = ipcore.LocationVoter(FakeHttp(self.selfs("8.8.8.8", "DE")), wait=2)
        mon = ipcore.IPMonitor(states.append, lambda: 1000, fetch_all=self.quick("8.8.8.8", "DE", "Germany"),
                               voter=voter, signature_fn=lambda: sig[0])
        mon.TICK = 0.05
        mon.CHANGE_RECHECKS = (0,)
        mon.BURST_GAP = 0
        mon.start()
        try:
            time.sleep(0.5)
            self.assertEqual(states[-1]["code"], "DE")
            sig[0] = "b"                                   # the VPN was switched
            time.sleep(0.6)
            codes = [(s["locating"], s["code"]) for s in states]
            self.assertIn((True, ""), codes)               # the sign came first ...
            self.assertEqual(states[-1]["code"], "DE")     # ... then the flag again
            self.assertGreater(codes.index((True, "")), 0)
        finally:
            mon.stop()
            mon.join(2)

    def test_burst_is_used_once_and_then_normal_path(self):
        voter = ipcore.LocationVoter(FakeHttp(self.selfs("8.8.8.8", "DE")), wait=2)
        calls = []
        orig = voter.decide_all
        voter.decide_all = lambda fn: calls.append(1) or orig(fn)
        states = []
        mon = ipcore.IPMonitor(states.append, lambda: 10, fetch_all=self.quick("8.8.8.8", "DE", "Germany"), voter=voter)
        mon.poll_once()
        mon.poll_once()
        self.assertEqual(len(calls), 1)
        self.assertEqual(states[-1]["code"], "DE")


if __name__ == "__main__":
    unittest.main()
