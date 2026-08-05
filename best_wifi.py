#!/usr/bin/env python3
"""Find and connect to the best saved Wi-Fi network on Windows.

The program has no third-party dependencies.  It uses the Windows Native Wi-Fi
API instead of parsing localized ``netsh`` output.
"""

from __future__ import annotations

import argparse
import ctypes
from ctypes import wintypes
import json
import math
import os
import socket
import statistics
import sys
import time
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass
from typing import Iterable


if os.name != "nt":
    raise SystemExit("This tool supports Windows only.")


ERROR_SUCCESS = 0
WLAN_MAX_NAME_LENGTH = 256
DOT11_SSID_MAX_LENGTH = 32
WLAN_AVAILABLE_NETWORK_CONNECTED = 0x00000001
WLAN_AVAILABLE_NETWORK_HAS_PROFILE = 0x00000002
WLAN_INTERFACE_STATE_CONNECTED = 1
WLAN_INTF_OPCODE_CURRENT_CONNECTION = 7


class GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", wintypes.DWORD),
        ("Data2", wintypes.WORD),
        ("Data3", wintypes.WORD),
        ("Data4", ctypes.c_ubyte * 8),
    ]


class DOT11_SSID(ctypes.Structure):
    _fields_ = [
        ("uSSIDLength", wintypes.ULONG),
        ("ucSSID", ctypes.c_ubyte * DOT11_SSID_MAX_LENGTH),
    ]


class WLAN_INTERFACE_INFO(ctypes.Structure):
    _fields_ = [
        ("InterfaceGuid", GUID),
        ("strInterfaceDescription", wintypes.WCHAR * WLAN_MAX_NAME_LENGTH),
        ("isState", ctypes.c_int),
    ]


class WLAN_INTERFACE_INFO_LIST(ctypes.Structure):
    _fields_ = [
        ("dwNumberOfItems", wintypes.DWORD),
        ("dwIndex", wintypes.DWORD),
        ("InterfaceInfo", WLAN_INTERFACE_INFO * 1),
    ]


class WLAN_AVAILABLE_NETWORK(ctypes.Structure):
    _fields_ = [
        ("strProfileName", wintypes.WCHAR * WLAN_MAX_NAME_LENGTH),
        ("dot11Ssid", DOT11_SSID),
        ("dot11BssType", ctypes.c_int),
        ("uNumberOfBssids", wintypes.ULONG),
        ("bNetworkConnectable", wintypes.BOOL),
        ("wlanNotConnectableReason", wintypes.DWORD),
        ("uNumberOfPhyTypes", wintypes.ULONG),
        ("dot11PhyTypes", ctypes.c_int * 8),
        ("bMorePhyTypes", wintypes.BOOL),
        ("wlanSignalQuality", wintypes.ULONG),
        ("bSecurityEnabled", wintypes.BOOL),
        ("dot11DefaultAuthAlgorithm", ctypes.c_int),
        ("dot11DefaultCipherAlgorithm", ctypes.c_int),
        ("dwFlags", wintypes.DWORD),
        ("dwReserved", wintypes.DWORD),
    ]


class WLAN_AVAILABLE_NETWORK_LIST(ctypes.Structure):
    _fields_ = [
        ("dwNumberOfItems", wintypes.DWORD),
        ("dwIndex", wintypes.DWORD),
        ("Network", WLAN_AVAILABLE_NETWORK * 1),
    ]


class WLAN_ASSOCIATION_ATTRIBUTES(ctypes.Structure):
    _fields_ = [
        ("dot11Ssid", DOT11_SSID),
        ("dot11BssType", ctypes.c_int),
        ("dot11Bssid", ctypes.c_ubyte * 6),
        ("dot11PhyType", ctypes.c_int),
        ("uDot11PhyIndex", wintypes.ULONG),
        ("wlanSignalQuality", wintypes.ULONG),
        ("ulRxRate", wintypes.ULONG),
        ("ulTxRate", wintypes.ULONG),
    ]


class WLAN_SECURITY_ATTRIBUTES(ctypes.Structure):
    _fields_ = [
        ("bSecurityEnabled", wintypes.BOOL),
        ("bOneXEnabled", wintypes.BOOL),
        ("dot11AuthAlgorithm", ctypes.c_int),
        ("dot11CipherAlgorithm", ctypes.c_int),
    ]


class WLAN_CONNECTION_ATTRIBUTES(ctypes.Structure):
    _fields_ = [
        ("isState", ctypes.c_int),
        ("wlanConnectionMode", ctypes.c_int),
        ("strProfileName", wintypes.WCHAR * WLAN_MAX_NAME_LENGTH),
        ("wlanAssociationAttributes", WLAN_ASSOCIATION_ATTRIBUTES),
        ("wlanSecurityAttributes", WLAN_SECURITY_ATTRIBUTES),
    ]


class WLAN_CONNECTION_PARAMETERS(ctypes.Structure):
    _fields_ = [
        ("wlanConnectionMode", ctypes.c_int),
        ("strProfile", wintypes.LPCWSTR),
        ("pDot11Ssid", ctypes.POINTER(DOT11_SSID)),
        ("pDesiredBssidList", ctypes.c_void_p),
        ("dot11BssType", ctypes.c_int),
        ("dwFlags", wintypes.DWORD),
    ]


@dataclass
class Network:
    ssid: str
    profile: str
    signal: int
    secure: bool
    connectable: bool
    connected: bool
    interface: str
    bss_type: int


@dataclass
class TestResult:
    ssid: str
    profile: str
    signal: int
    connected: bool
    internet: bool
    latency_ms: float | None
    jitter_ms: float | None
    success_rate: float
    download_mbps: float | None
    score: float
    error: str | None = None


def _array_from_list(pointer: ctypes.c_void_p, struct_type, field_name: str, count: int):
    header_type = type(pointer.contents)
    offset = getattr(header_type, field_name).offset
    address = ctypes.addressof(pointer.contents) + offset
    return (struct_type * count).from_address(address)


def _copy_structure(value, struct_type):
    """Copy a ctypes structure that may point into API-owned temporary memory."""
    copied = struct_type()
    ctypes.memmove(ctypes.byref(copied), ctypes.byref(value), ctypes.sizeof(struct_type))
    return copied


def _decode_ssid(ssid: DOT11_SSID) -> str:
    raw = bytes(ssid.ucSSID[: ssid.uSSIDLength])
    for encoding in ("utf-8", "gb18030", "mbcs"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            pass
    return raw.decode("utf-8", errors="replace")


class WlanClient:
    def __init__(self) -> None:
        self.api = ctypes.WinDLL("wlanapi.dll")
        self.handle = wintypes.HANDLE()
        negotiated = wintypes.DWORD()
        result = self.api.WlanOpenHandle(2, None, ctypes.byref(negotiated), ctypes.byref(self.handle))
        self._check(result, "WlanOpenHandle")

    def __enter__(self):
        return self

    def __exit__(self, *_args) -> None:
        if self.handle:
            self.api.WlanCloseHandle(self.handle, None)

    @staticmethod
    def _check(code: int, operation: str) -> None:
        if code != ERROR_SUCCESS:
            raise OSError(code, f"{operation} failed: {ctypes.FormatError(code)}")

    def interfaces(self) -> list[WLAN_INTERFACE_INFO]:
        raw = ctypes.POINTER(WLAN_INTERFACE_INFO_LIST)()
        result = self.api.WlanEnumInterfaces(self.handle, None, ctypes.byref(raw))
        self._check(result, "WlanEnumInterfaces")
        try:
            count = raw.contents.dwNumberOfItems
            items = _array_from_list(raw, WLAN_INTERFACE_INFO, "InterfaceInfo", count)
            # ctypes array items are views into the WlanEnumInterfaces buffer,
            # not independent values.  Copy them before WlanFreeMemory or the
            # GUIDs can become corrupted during later API calls.
            return [_copy_structure(item, WLAN_INTERFACE_INFO) for item in items]
        finally:
            self.api.WlanFreeMemory(raw)

    def scan(self, interface: WLAN_INTERFACE_INFO) -> None:
        result = self.api.WlanScan(self.handle, ctypes.byref(interface.InterfaceGuid), None, None, None)
        self._check(result, "WlanScan")

    def networks(self, interface: WLAN_INTERFACE_INFO) -> list[Network]:
        raw = ctypes.POINTER(WLAN_AVAILABLE_NETWORK_LIST)()
        result = self.api.WlanGetAvailableNetworkList(
            self.handle, ctypes.byref(interface.InterfaceGuid), 0, None, ctypes.byref(raw)
        )
        if result == 5:
            raise PermissionError(
                5,
                "Windows blocked Wi-Fi scanning. Open Settings > Privacy & security > "
                "Location, turn on Location services and 'Let desktop apps access your "
                "location', then run this command again. Settings URI: "
                "ms-settings:privacy-location",
            )
        self._check(result, "WlanGetAvailableNetworkList")
        try:
            count = raw.contents.dwNumberOfItems
            items = _array_from_list(raw, WLAN_AVAILABLE_NETWORK, "Network", count)
            result_networks: list[Network] = []
            for item in items:
                result_networks.append(
                    Network(
                        ssid=_decode_ssid(item.dot11Ssid) or "<hidden>",
                        profile=item.strProfileName,
                        signal=int(item.wlanSignalQuality),
                        secure=bool(item.bSecurityEnabled),
                        connectable=bool(item.bNetworkConnectable),
                        connected=bool(item.dwFlags & WLAN_AVAILABLE_NETWORK_CONNECTED),
                        interface=interface.strInterfaceDescription,
                        bss_type=int(item.dot11BssType),
                    )
                )
            return result_networks
        finally:
            self.api.WlanFreeMemory(raw)

    def current_profile(self, interface: WLAN_INTERFACE_INFO) -> str | None:
        data_size = wintypes.DWORD()
        raw = ctypes.c_void_p()
        opcode_type = ctypes.c_int()
        result = self.api.WlanQueryInterface(
            self.handle,
            ctypes.byref(interface.InterfaceGuid),
            WLAN_INTF_OPCODE_CURRENT_CONNECTION,
            None,
            ctypes.byref(data_size),
            ctypes.byref(raw),
            ctypes.byref(opcode_type),
        )
        if result != ERROR_SUCCESS:
            return None
        try:
            attrs = ctypes.cast(raw, ctypes.POINTER(WLAN_CONNECTION_ATTRIBUTES)).contents
            if attrs.isState != WLAN_INTERFACE_STATE_CONNECTED:
                return None
            return attrs.strProfileName or None
        finally:
            self.api.WlanFreeMemory(raw)

    def connect(
        self,
        interface: WLAN_INTERFACE_INFO,
        profile: str,
        timeout: float = 20.0,
        bss_type: int = 1,
    ) -> bool:
        params = WLAN_CONNECTION_PARAMETERS(
            wlanConnectionMode=0,  # wlan_connection_mode_profile
            strProfile=profile,
            pDot11Ssid=None,
            pDesiredBssidList=None,
            dot11BssType=bss_type,
            dwFlags=0,
        )
        result = self.api.WlanConnect(
            self.handle, ctypes.byref(interface.InterfaceGuid), ctypes.byref(params), None
        )
        self._check(result, f"WlanConnect({profile})")
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.current_profile(interface) == profile:
                return True
            time.sleep(0.5)
        return False


def scan_networks(client: WlanClient, scan_wait: float = 2.5):
    interfaces = client.interfaces()
    if not interfaces:
        raise RuntimeError("No Wi-Fi adapter was found.")
    for interface in interfaces:
        try:
            client.scan(interface)
        except OSError:
            # Scanning can be refused while an adapter is changing state; cached
            # scan results are still useful.
            pass
    time.sleep(scan_wait)
    pairs: list[tuple[WLAN_INTERFACE_INFO, Network]] = []
    for interface in interfaces:
        for network in client.networks(interface):
            pairs.append((interface, network))
    return interfaces, pairs


def _http_probe(url: str, timeout: float) -> float:
    started = time.perf_counter()
    request = urllib.request.Request(url, headers={"User-Agent": "BestWiFi/1.0", "Cache-Control": "no-cache"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            response.read(1)
    except urllib.error.HTTPError:
        # Any HTTP response proves that routing, DNS, and the remote server are
        # reachable.  A captive portal or proxy may replace the expected status.
        pass
    return (time.perf_counter() - started) * 1000


def _wait_for_reachable(
    urls: list[str],
    per_probe_timeout: float,
    total_timeout: float,
    retry_delay: float = 0.75,
) -> tuple[str | None, dict[str, str]]:
    """Wait for DHCP, routing, and DNS to become usable after Wi-Fi association."""
    deadline = time.monotonic() + total_timeout
    last_errors: dict[str, str] = {}
    while time.monotonic() < deadline:
        for url in urls:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            try:
                _http_probe(url, min(per_probe_timeout, remaining))
            except (OSError, urllib.error.URLError, socket.timeout) as exc:
                last_errors[url] = str(exc)
            else:
                return url, last_errors
        remaining = deadline - time.monotonic()
        if remaining > 0 and retry_delay > 0:
            time.sleep(min(retry_delay, remaining))
    return None, last_errors


def _select_latency_target(
    urls: list[str], timeout: float
) -> tuple[str | None, float | None, list[str]]:
    """Use the first reachable URL so every Wi-Fi normally gets the same target."""
    errors: list[str] = []
    for url in urls:
        try:
            sample = _http_probe(url, timeout)
        except (OSError, urllib.error.URLError, socket.timeout) as exc:
            errors.append(f"{url}: {exc}")
        else:
            return url, sample, errors
    return None, None, errors


def _download_speed(url: str, byte_limit: int, timeout: float) -> float:
    separator = "&" if "?" in url else "?"
    actual_url = f"{url}{separator}bytes={byte_limit}&cache={time.time_ns()}"
    request = urllib.request.Request(actual_url, headers={"User-Agent": "BestWiFi/1.0", "Cache-Control": "no-cache"})
    started = time.perf_counter()
    received = 0
    with urllib.request.urlopen(request, timeout=timeout) as response:
        while received < byte_limit:
            chunk = response.read(min(65536, byte_limit - received))
            if not chunk:
                break
            received += len(chunk)
    elapsed = time.perf_counter() - started
    if received < 32_768 or elapsed <= 0:
        raise OSError("download sample was too small")
    return received * 8 / elapsed / 1_000_000


def quality_score(
    signal: int,
    latency_ms: float | None,
    success_rate: float,
    download_mbps: float | None,
) -> float:
    """Return a transparent, bounded 0..100 quality score."""
    parts: list[tuple[float, float]] = [(signal, 0.15), (success_rate * 100, 0.20)]
    if latency_ms is not None:
        parts.append((100 * math.exp(-latency_ms / 150), 0.35))
    if download_mbps is not None:
        parts.append((100 * (1 - math.exp(-download_mbps / 30)), 0.30))
    total_weight = sum(weight for _, weight in parts)
    return round(sum(value * weight for value, weight in parts) / total_weight, 1)


def test_connection(
    network: Network,
    probe_urls: list[str],
    download_url: str,
    download_bytes: int,
    timeout: float,
    internet_wait: float,
    latency_samples: int,
) -> TestResult:
    ready_url, ready_errors = _wait_for_reachable(probe_urls, timeout, internet_wait)
    if ready_url is None:
        detail = "; ".join(f"{url}: {error}" for url, error in ready_errors.items())
        return TestResult(
            ssid=network.ssid,
            profile=network.profile,
            signal=network.signal,
            connected=True,
            internet=False,
            latency_ms=None,
            jitter_ms=None,
            success_rate=0.0,
            download_mbps=None,
            score=0.0,
            error=f"internet was not ready within {internet_wait:g}s" + (f"; {detail}" if detail else ""),
        )

    # Readiness probes are not measurements: their early failures often just
    # mean DHCP was still settling.  Measure one chosen endpoint repeatedly so
    # that jitter is not polluted by differences between unrelated websites.
    target_url, first_sample, errors = _select_latency_target(probe_urls, timeout)
    if target_url is None:
        target_url = ready_url
    samples: list[float] = [first_sample] if first_sample is not None else []
    attempts = 1 if first_sample is not None else 0
    while attempts < latency_samples:
        attempts += 1
        try:
            samples.append(_http_probe(target_url, timeout))
        except (OSError, urllib.error.URLError, socket.timeout) as exc:
            errors.append(f"latency sample {attempts}: {exc}")
        if attempts < latency_samples:
            time.sleep(0.15)

    success_rate = len(samples) / latency_samples
    latency = statistics.median(samples) if samples else None
    jitter = statistics.pstdev(samples) if len(samples) > 1 else (0.0 if samples else None)
    speed = None
    try:
        speed = _download_speed(download_url, download_bytes, max(timeout, 15.0))
    except (OSError, urllib.error.URLError, socket.timeout) as exc:
        errors.append(f"speed test: {exc}")
    internet = True
    return TestResult(
        ssid=network.ssid,
        profile=network.profile,
        signal=network.signal,
        connected=True,
        internet=internet,
        latency_ms=round(latency, 1) if latency is not None else None,
        jitter_ms=round(jitter, 1) if jitter is not None else None,
        success_rate=round(success_rate, 3),
        download_mbps=round(speed, 2) if speed is not None else None,
        score=quality_score(network.signal, latency, success_rate, speed) if internet else 0.0,
        error="; ".join(errors) if errors else None,
    )


def _display_width(text: str) -> int:
    return sum(2 if ord(ch) > 127 else 1 for ch in text)


def _pad(text: object, width: int) -> str:
    value = str(text)
    return value + " " * max(0, width - _display_width(value))


def print_scan(networks: Iterable[Network]) -> None:
    rows = []
    for index, item in enumerate(networks, 1):
        rows.append(
            [
                index,
                item.ssid,
                f"{item.signal}%",
                "yes" if item.profile else "no",
                "yes" if item.secure else "no",
                "connected" if item.connected else "",
            ]
        )
    headers = ["#", "SSID", "Signal", "Saved", "Secure", "State"]
    widths = [max(_display_width(str(row[i])) for row in [headers, *rows]) for i in range(len(headers))]
    print("  ".join(_pad(value, widths[i]) for i, value in enumerate(headers)))
    print("  ".join("-" * width for width in widths))
    for row in rows:
        print("  ".join(_pad(value, widths[i]) for i, value in enumerate(row)))


def print_results(results: list[TestResult]) -> None:
    rows = []
    for index, result in enumerate(results, 1):
        rows.append(
            [
                index,
                result.ssid,
                result.signal,
                result.latency_ms if result.latency_ms is not None else "-",
                result.jitter_ms if result.jitter_ms is not None else "-",
                f"{result.success_rate * 100:.0f}%",
                result.download_mbps if result.download_mbps is not None else "-",
                result.score,
            ]
        )
    headers = ["#", "SSID", "Signal%", "Latency ms", "Jitter ms", "Success", "Mbps", "Score"]
    widths = [max(_display_width(str(row[i])) for row in [headers, *rows]) for i in range(len(headers))]
    print("  ".join(_pad(value, widths[i]) for i, value in enumerate(headers)))
    print("  ".join("-" * width for width in widths))
    for row in rows:
        print("  ".join(_pad(value, widths[i]) for i, value in enumerate(row)))


def deduplicate_candidates(pairs: list[tuple[WLAN_INTERFACE_INFO, Network]]):
    # One available-network record per profile is enough; prefer the strongest.
    unique: dict[tuple[str, str], tuple[WLAN_INTERFACE_INFO, Network]] = {}
    for interface, network in pairs:
        if not network.connectable or not network.profile:
            continue
        key = (interface.strInterfaceDescription, network.profile)
        if key not in unique or network.signal > unique[key][1].signal:
            unique[key] = (interface, network)
    return sorted(unique.values(), key=lambda pair: pair[1].signal, reverse=True)


def benchmark(
    client: WlanClient,
    candidates: list[tuple[WLAN_INTERFACE_INFO, Network]],
    args: argparse.Namespace,
) -> tuple[list[TestResult], tuple[WLAN_INTERFACE_INFO, Network] | None]:
    original: dict[str, str | None] = {}
    results: list[TestResult] = []
    keep_winner = False
    winner = None
    try:
        for interface, network in candidates:
            original.setdefault(interface.strInterfaceDescription, client.current_profile(interface))
            print(f"\nTesting {network.ssid!r} (signal {network.signal}%) ...", flush=True)
            try:
                connected = client.connect(
                    interface,
                    network.profile,
                    args.connect_timeout,
                    bss_type=network.bss_type,
                )
            except OSError as exc:
                connected = False
                error = str(exc)
            else:
                error = "connection timed out" if not connected else None
            if not connected:
                failed = TestResult(
                    network.ssid,
                    network.profile,
                    network.signal,
                    False,
                    False,
                    None,
                    None,
                    0,
                    None,
                    0,
                    error,
                )
                results.append(failed)
                print(f"  Connection failed: {error}", flush=True)
                continue
            # Give DHCP, routing, and DNS a brief moment to settle.
            time.sleep(args.settle_time)
            try:
                measured = test_connection(
                    network,
                    args.probe_url,
                    args.download_url,
                    args.download_bytes,
                    args.timeout,
                    args.internet_wait,
                    args.latency_samples,
                )
            except Exception as exc:
                # A broken endpoint or unforeseen probe error should not abort
                # the other Wi-Fi candidates. KeyboardInterrupt is not caught.
                measured = TestResult(
                    network.ssid,
                    network.profile,
                    network.signal,
                    True,
                    False,
                    None,
                    None,
                    0,
                    None,
                    0,
                    f"unexpected probe error: {type(exc).__name__}: {exc}",
                )
            results.append(measured)
            if measured.internet:
                speed_text = f", {measured.download_mbps:.2f} Mbps" if measured.download_mbps is not None else ""
                print(
                    f"  Ready: latency {measured.latency_ms} ms, "
                    f"success {measured.success_rate * 100:.0f}%{speed_text}",
                    flush=True,
                )
                if measured.error:
                    print(f"  Warning: {measured.error}", flush=True)
            else:
                print(f"  Probe failed: {measured.error}", flush=True)
        results.sort(key=lambda item: (item.score, item.signal), reverse=True)
        if results and results[0].internet:
            best = results[0]
            winner = next(
                (
                    pair
                    for pair in candidates
                    if pair[1].profile == best.profile and pair[1].ssid == best.ssid
                ),
                None,
            )

        if args.command == "auto" and winner:
            print(f"\nConnecting to winner: {winner[1].ssid!r} ...", flush=True)
            keep_winner = client.connect(
                winner[0],
                winner[1].profile,
                args.connect_timeout,
                bss_type=winner[1].bss_type,
            )
            if not keep_winner:
                raise TimeoutError(f"Could not reconnect to winning profile {winner[1].profile!r}")
    finally:
        # Also runs on Ctrl+C or an unexpected probe error.
        if not keep_winner:
            for interface in client.interfaces():
                prior = original.get(interface.strInterfaceDescription)
                if prior and client.current_profile(interface) != prior:
                    print(f"\nRestoring original profile {prior!r} ...", flush=True)
                    try:
                        client.connect(interface, prior, args.connect_timeout)
                    except OSError as exc:
                        print(f"Warning: could not restore {prior!r}: {exc}", file=sys.stderr)
    return results, winner


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Scan, benchmark, and connect to the best saved Wi-Fi network on Windows."
    )
    subparsers = parser.add_subparsers(dest="command", required=True)
    subparsers.add_parser("scan", help="List visible networks; do not switch connections.")
    for command, help_text in (
        ("test", "Benchmark saved visible networks, then restore the original connection."),
        ("auto", "Benchmark saved visible networks and stay connected to the winner."),
    ):
        subparser = subparsers.add_parser(command, help=help_text)
        subparser.add_argument(
            "--probe-url",
            action="append",
            default=None,
            help="Small URL used for availability/latency; repeat for multiple URLs.",
        )
        subparser.add_argument(
            "--download-url",
            default="https://speed.cloudflare.com/__down",
            help="Endpoint accepting a 'bytes' query parameter for the speed sample.",
        )
        subparser.add_argument("--download-bytes", type=int, default=2_000_000)
        subparser.add_argument("--timeout", type=float, default=5.0, help="Per-probe timeout in seconds.")
        subparser.add_argument("--connect-timeout", type=float, default=20.0)
        subparser.add_argument(
            "--internet-wait",
            type=float,
            default=30.0,
            help="Wait this long for DHCP/routing/DNS after each switch (default: 30).",
        )
        subparser.add_argument(
            "--latency-samples",
            type=int,
            default=5,
            help="Repeated requests to one endpoint for latency/jitter (default: 5).",
        )
        subparser.add_argument("--settle-time", type=float, default=1.0)
        subparser.add_argument("--top", type=int, default=0, help="Only test N strongest profiles; 0 tests all.")
        subparser.add_argument("--json", action="store_true", help="Also print machine-readable JSON.")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if hasattr(args, "probe_url") and args.probe_url is None:
        args.probe_url = [
            "http://www.msftconnecttest.com/connecttest.txt",
            "https://www.baidu.com/",
            "https://www.qq.com/",
        ]
    if hasattr(args, "download_bytes") and args.download_bytes < 32_768:
        raise SystemExit("--download-bytes must be at least 32768")
    if hasattr(args, "internet_wait") and args.internet_wait <= 0:
        raise SystemExit("--internet-wait must be greater than 0")
    if hasattr(args, "latency_samples") and args.latency_samples <= 0:
        raise SystemExit("--latency-samples must be greater than 0")

    with WlanClient() as client:
        _interfaces, pairs = scan_networks(client)
        visible = sorted((network for _, network in pairs), key=lambda item: item.signal, reverse=True)
        if args.command == "scan":
            if not visible:
                print("No visible Wi-Fi networks found.")
                return 2
            print_scan(visible)
            print("\nSignal is radio quality only. Run 'test' or 'auto' for actual internet quality.")
            return 0

        candidates = deduplicate_candidates(pairs)
        if args.top > 0:
            candidates = candidates[: args.top]
        if not candidates:
            print("No visible, connectable Wi-Fi network with a saved profile was found.", file=sys.stderr)
            return 2
        print(f"Found {len(candidates)} saved, connectable candidate(s). This will switch Wi-Fi temporarily.")
        results, winner = benchmark(client, candidates, args)
        print("\nResults (best first):")
        print_results(results)
        if args.json:
            print("\nJSON:")
            print(json.dumps([asdict(item) for item in results], ensure_ascii=False, indent=2))
        if winner:
            action = "Connected" if args.command == "auto" else "Recommended"
            print(f"\n{action}: {winner[1].ssid} (score {results[0].score}/100)")
            return 0
        print("\nNo candidate provided working internet access.", file=sys.stderr)
        return 3


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        print("\nCancelled.", file=sys.stderr)
        raise SystemExit(130)
    except OSError as exc:
        print(f"Wi-Fi error: {exc}", file=sys.stderr)
        raise SystemExit(1)
