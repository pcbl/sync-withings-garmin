"""Local scale detection: notice the scale joining the home network and sync.

A Withings Wi-Fi scale sleeps with its radio off and only joins the network for
a few seconds after a weigh-in. Seeing it appear is therefore a reliable "new
weigh-in" signal that needs no webhook and no internet-facing endpoint.

Two detectors feed the same trigger:

* Passive (preferred): listen for ARP frames sent by the scale's hardware
  address. A device announces itself with ARP the moment it joins, so this
  needs no IP address and sends nothing. It needs the CAP_NET_RAW capability,
  which the systemd unit grants.
* Active (fallback, unprivileged): a UDP datagram to the scale's last known
  address makes the kernel resolve it with ARP, and the neighbour table then
  says whether anything answered.

Requires Linux and the same layer-2 network as the scale (native install, or a
container using host networking).
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import re
import shutil
import socket
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from .state import State

log = logging.getLogger(__name__)

WITHINGS_MAC_PREFIXES = ("00:24:e4", "a4:7e:fa")
PROBE_INTERVAL_SECONDS = 4.0
ARP_SETTLE_SECONDS = 1.0
ABSENT_BEFORE_RETRIGGER_SECONDS = 120   # the scale must have been gone this long
SYNC_AFTER_SEEN_SECONDS = (25, 60, 180)  # the weigh-in needs a moment to reach Withings
DISCOVERY_SECONDS = 120
MAX_SUBNET_HOSTS = 254
AWAKE_WINDOW_SECONDS = 30
ETH_P_ARP = 0x0806
_MAC_RE = re.compile(r"^([0-9a-f]{2}:){5}[0-9a-f]{2}$")


def normalize_mac(text: str) -> str | None:
    """Accept aa:bb:.., AA-BB-.. or aabbcc.. and return aa:bb:cc:dd:ee:ff, or None."""
    digits = re.sub(r"[^0-9a-fA-F]", "", text or "").lower()
    if len(digits) != 12:
        return None
    return ":".join(digits[i:i + 2] for i in range(0, 12, 2))


class Net:
    """Thin wrapper around the OS network calls, so tests can replace it."""

    @staticmethod
    def available() -> bool:
        return shutil.which("ip") is not None

    async def _ip_json(self, *args: str) -> list[dict[str, Any]]:
        proc = await asyncio.create_subprocess_exec(
            "ip", "-j", "-4", *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL
        )
        out, _ = await proc.communicate()
        try:
            data = json.loads(out or b"[]")
        except ValueError:
            return []
        return data if isinstance(data, list) else []

    def poke(self, addresses: list[str]) -> None:
        """Send one tiny UDP datagram to each address to make the kernel ARP for it."""
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.setblocking(False)
            for address in addresses:
                try:
                    sock.sendto(b"\x00", (address, 9))  # discard port
                except OSError:
                    pass

    async def neighbours(self, address: str | None = None, *, confirmed_only: bool = True) -> dict[str, str]:
        """Return {ip: mac} of known neighbours.

        ``confirmed_only`` keeps just those that answered ARP moments ago (state
        REACHABLE). Without it, every device the kernel remembers is returned,
        including ones whose entry is stale or being re-verified.
        """
        args = ["neigh", "show"] + (["to", address] if address else [])
        result: dict[str, str] = {}
        for row in await self._ip_json(*args):
            if not (row.get("lladdr") and row.get("dst")):
                continue
            if confirmed_only and "REACHABLE" not in (row.get("state") or []):
                continue
            result[row["dst"]] = row["lladdr"].lower()
        return result

    def listen_arp(self, on_frame: Callable[[str, str], None]) -> bool:
        """Call ``on_frame(sender_mac, sender_ip)`` for every ARP frame seen.

        Returns False when raw sockets are not available or not permitted.
        """
        if not hasattr(socket, "AF_PACKET"):
            return False
        try:
            sock = socket.socket(socket.AF_PACKET, socket.SOCK_RAW, socket.htons(ETH_P_ARP))
        except (PermissionError, OSError):
            return False
        sock.setblocking(False)

        def readable() -> None:
            for _ in range(64):  # drain what is queued, without starving the loop
                try:
                    frame = sock.recv(64)
                except (BlockingIOError, InterruptedError):
                    return
                except OSError:
                    return
                if len(frame) >= 32:  # Ethernet header (14) + ARP up to the sender address
                    on_frame(frame[22:28].hex(":"), socket.inet_ntoa(frame[28:32]))

        asyncio.get_running_loop().add_reader(sock, readable)
        self._arp_socket = sock
        return True

    def stop_listening(self) -> None:
        sock = getattr(self, "_arp_socket", None)
        if sock is not None:
            try:
                asyncio.get_running_loop().remove_reader(sock)
            finally:
                sock.close()
                self._arp_socket = None

    async def subnet_hosts(self) -> list[str]:
        """Addresses of the home network (the one holding the default route)."""
        routes = await self._ip_json("route", "show", "default")
        device = routes[0].get("dev") if routes else None
        for link in await self._ip_json("addr", "show", *(["dev", device] if device else [])):
            for info in link.get("addr_info") or []:
                if info.get("family") != "inet" or info.get("scope") != "global":
                    continue
                prefix = max(int(info.get("prefixlen", 24)), 24)  # never sweep more than a /24
                network = ipaddress.ip_network(f"{info['local']}/{prefix}", strict=False)
                return [str(h) for h in network.hosts() if str(h) != info["local"]][:MAX_SUBNET_HOSTS]
        return []


@dataclass
class Discovery:
    phase: str = "idle"  # idle | scanning | done | failed
    started: float = 0.0
    candidates: list[dict[str, Any]] = field(default_factory=list)
    error: str | None = None

    @property
    def seconds_left(self) -> int:
        return max(0, int(self.started + DISCOVERY_SECONDS - time.time()))


class ScaleWatcher:
    def __init__(self, state: State, syncer: Any, net: Net | None = None) -> None:
        self._state = state
        self._syncer = syncer
        self._net = net or Net()
        self._last_present = 0.0
        self._burst: asyncio.Task | None = None
        self._discovery_task: asyncio.Task | None = None
        self.discovery = Discovery()
        self._active_present = False
        self.passive = False  # True while the ARP listener is running

    @property
    def present(self) -> bool:
        return self._active_present or time.time() - self._last_present < AWAKE_WINDOW_SECONDS

    # -- configuration -----------------------------------------------------------
    @property
    def scale(self) -> dict[str, str] | None:
        return self._state.get("scale")

    @property
    def last_seen(self) -> int | None:
        return self._state.get("scale_last_seen")

    def choose(self, address: str) -> bool:
        for candidate in self.discovery.candidates:
            if candidate["ip"] == address:
                self._state.set("scale", {"ip": candidate["ip"], "mac": candidate["mac"]})
                self.discovery = Discovery()
                self._last_present = time.time()  # it is awake right now: do not fire for this visit
                log.info("Scale selected at %s", address)
                return True
        return False

    def set_mac(self, text: str) -> bool:
        """Watch a scale known only by its hardware address (shown in the Withings app)."""
        mac = normalize_mac(text)
        if mac is None:
            return False
        self._state.set("scale", {"mac": mac, "ip": ""})
        self._state.data.pop("scale_last_seen", None)
        self._state.save()
        log.info("Scale set by hardware address")
        return True

    def forget(self) -> None:
        self._state.data.pop("scale", None)
        self._state.data.pop("scale_last_seen", None)
        self._state.save()
        self._active_present = False
        self._last_present = 0.0

    # -- watching ------------------------------------------------------------------
    def on_arp(self, mac: str, address: str) -> None:
        """Passive detector: an ARP frame from ``mac`` was seen on the network."""
        scale = self.scale
        if not scale or mac != scale.get("mac"):
            return
        if address != "0.0.0.0" and address != scale.get("ip"):  # noqa: S104 - ARP probe placeholder
            self._state.set("scale", {"mac": mac, "ip": address})
            log.info("Scale is using address %s", address)
        self._seen()

    def _seen(self) -> None:
        now = time.time()
        appeared = now - self._last_present > ABSENT_BEFORE_RETRIGGER_SECONDS
        self._last_present = now
        if appeared:
            self._on_appeared()

    async def run_forever(self) -> None:
        self.passive = self._net.listen_arp(self.on_arp)
        log.info("Scale detection: %s", "listening for the scale's announcements" if self.passive
                 else "probing only (no permission to listen; see README)")
        try:
            await self._probe_forever()
        finally:
            if self.passive:
                self._net.stop_listening()

    async def _probe_forever(self) -> None:
        while True:
            try:
                await self.probe_once()
            except Exception as exc:  # noqa: BLE001 - detection is best effort
                log.debug("Scale probe failed: %s", exc)
            await asyncio.sleep(PROBE_INTERVAL_SECONDS)

    async def probe_once(self) -> bool:
        scale = self.scale
        if not scale or not scale.get("ip") or self.discovery.phase == "scanning":
            self._active_present = False  # without an address only the listener can see it
            return False
        self._net.poke([scale["ip"]])
        await asyncio.sleep(ARP_SETTLE_SECONDS)
        mac = (await self._net.neighbours(scale["ip"])).get(scale["ip"])
        self._active_present = mac is not None and mac == scale.get("mac", mac)
        if self._active_present:
            self._seen()
        return self._active_present

    def _on_appeared(self) -> None:
        log.info("Scale appeared on the network: a weigh-in is probably on its way")
        self._state.set("scale_last_seen", int(time.time()))
        if self._burst is None or self._burst.done():
            self._burst = asyncio.create_task(self._sync_burst())

    async def _sync_burst(self) -> None:
        before = self._syncer.status.get("uploaded", 0)
        elapsed = 0
        for at in SYNC_AFTER_SEEN_SECONDS:
            await asyncio.sleep(at - elapsed)
            elapsed = at
            if self._syncer.status.get("uploaded", 0) > before:
                return  # the weigh-in arrived, no need to ask again
            self._syncer.trigger()

    # -- discovery -------------------------------------------------------------------
    def start_discovery(self) -> bool:
        if self.discovery.phase == "scanning":
            return False
        self.discovery = Discovery(phase="scanning", started=time.time())
        self._discovery_task = asyncio.create_task(self._discover())
        return True

    async def wait_discovery(self) -> None:
        if self._discovery_task:
            await self._discovery_task

    async def _sweep(self, hosts: list[str], *, confirmed_only: bool = True) -> dict[str, str]:
        self._net.poke(hosts)
        await asyncio.sleep(ARP_SETTLE_SECONDS * 2)
        return await self._net.neighbours(confirmed_only=confirmed_only)

    async def _discover(self) -> None:
        d = self.discovery
        try:
            hosts = await self._net.subnet_hosts()
            if not hosts:
                raise RuntimeError("could not determine the home network")
            # Everything that is awake before the weigh-in is not the scale.
            # Stale entries count too: such a device is merely being re-verified.
            known: set[str] = set()
            for _ in range(3):
                known |= set((await self._sweep(hosts, confirmed_only=False)).values())
            found: dict[str, dict[str, Any]] = {}
            while time.time() < d.started + DISCOVERY_SECONDS:
                for address, mac in (await self._sweep(hosts)).items():
                    if mac not in known and address in hosts and mac not in found:
                        found[mac] = {"ip": address, "mac": mac, "withings": mac.startswith(WITHINGS_MAC_PREFIXES)}
                        d.candidates = sorted(found.values(), key=lambda c: (not c["withings"], c["ip"]))
                        log.info("Scale search: new device at %s", address)
                await asyncio.sleep(PROBE_INTERVAL_SECONDS)
            d.phase = "done"
        except Exception as exc:  # noqa: BLE001
            log.error("Scale search failed: %s", exc)
            d.phase, d.error = "failed", str(exc)
