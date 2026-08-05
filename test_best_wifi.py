import unittest
from unittest.mock import patch
import urllib.error

from best_wifi import (
    WLAN_INTERFACE_INFO,
    Network,
    _copy_structure,
    _http_probe,
    _wait_for_reachable,
    quality_score,
    test_connection,
)


class QualityScoreTests(unittest.TestCase):
    def test_score_is_bounded(self):
        self.assertGreaterEqual(quality_score(0, 10_000, 0, 0), 0)
        self.assertLessEqual(quality_score(100, 0, 1, 10_000), 100)

    def test_better_measurements_score_higher(self):
        weak = quality_score(35, 250, 0.5, 2)
        strong = quality_score(85, 25, 1.0, 100)
        self.assertGreater(strong, weak)

    def test_missing_speed_is_reweighted(self):
        score = quality_score(80, 30, 1.0, None)
        self.assertGreater(score, 70)
        self.assertLessEqual(score, 100)


class ProbeTests(unittest.TestCase):
    @patch("best_wifi.urllib.request.urlopen")
    def test_http_error_still_proves_reachability(self, urlopen):
        urlopen.side_effect = urllib.error.HTTPError(
            "https://probe.example/", 503, "Service Unavailable", {}, None
        )
        elapsed = _http_probe("https://probe.example/", timeout=1.0)
        self.assertGreaterEqual(elapsed, 0)

    @patch("best_wifi._http_probe")
    def test_wait_retries_until_network_is_ready(self, probe):
        probe.side_effect = [OSError("route not ready"), 12.0]
        url, errors = _wait_for_reachable(
            ["https://probe.example/"],
            per_probe_timeout=0.1,
            total_timeout=1.0,
            retry_delay=0,
        )
        self.assertEqual(url, "https://probe.example/")
        self.assertIn("https://probe.example/", errors)
        self.assertEqual(probe.call_count, 2)

    @patch("best_wifi._download_speed", return_value=40.0)
    @patch("best_wifi._http_probe")
    def test_jitter_uses_repeated_samples_of_one_target(self, probe, _download):
        # One readiness call, then three measurements of the selected URL.
        probe.side_effect = [10.0, 20.0, 22.0, 18.0]
        network = Network("demo", "demo", 80, True, True, True, "WLAN", 1)
        result = test_connection(
            network,
            ["https://probe.example/"],
            "https://download.example/",
            2_000_000,
            timeout=1.0,
            internet_wait=2.0,
            latency_samples=3,
        )
        self.assertTrue(result.internet)
        self.assertEqual(result.latency_ms, 20.0)
        self.assertAlmostEqual(result.jitter_ms, 1.6, places=1)
        self.assertEqual(result.success_rate, 1.0)


class NativeWifiMemoryTests(unittest.TestCase):
    def test_interface_copy_survives_source_overwrite(self):
        source = WLAN_INTERFACE_INFO()
        source.InterfaceGuid.Data1 = 0x12345678
        source.strInterfaceDescription = "WLAN test adapter"

        copied = _copy_structure(source, WLAN_INTERFACE_INFO)
        source.InterfaceGuid.Data1 = 0
        source.strInterfaceDescription = "overwritten"

        self.assertEqual(copied.InterfaceGuid.Data1, 0x12345678)
        self.assertEqual(copied.strInterfaceDescription, "WLAN test adapter")


if __name__ == "__main__":
    unittest.main()
