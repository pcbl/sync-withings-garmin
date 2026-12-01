"""Local scale detection: notice the scale joining the home network and sync.

A Withings Wi-Fi scale sleeps with its radio off and only joins the network for
a few seconds after a weigh-in. Seeing it appear is therefore a reliable "new
weigh-in" signal that needs no webhook and no internet-facing endpoint.

Detection is unprivileged: a UDP datagram to the scale's address makes the
kernel resolve it with ARP, and the neighbour table then says whether anything
answered. Requires Linux with iproute2 and the same layer-2 network as the scale
(native install, or a container using host networking).
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import shutil
import socket
import time
from dataclasses import dataclass, field
from typing import Any

from .state import State

log = logging.getLogger(__name__)

WITHINGS_MAC_PREFIXES = ("00:24:e4",)
PROBE_INTERVAL_SECONDS = 4.0
ARP_SETTLE_SECONDS = 1.0
ABSENT_BEFORE_RETRIGGER_SECONDS = 120   # the scale must have been gone this long
SYNC_AFTER_SEEN_SECONDS = (25, 60, 180)  # the weigh-in needs a moment to reach Withings
DISCOVERY_SECONDS = 120
MAX_SUBNET_HOSTS = 254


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
        self.present = False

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

    def forget(self) -> None:
        self._state.data.pop("scale", None)
        self._state.data.pop("scale_last_seen", None)
        self._state.save()
        self.present = False

    # -- watching ------------------------------------------------------------------
    async def run_forever(self) -> None:
        while True:
            try:
                await self.probe_once()
            except Exception as exc:  # noqa: BLE001 - detection is best effort
                log.debug("Scale probe failed: %s", exc)
            await asyncio.sleep(PROBE_INTERVAL_SECONDS)

    async def probe_once(self) -> bool:
        scale = self.scale
        if not scale or self.discovery.phase == "scanning":
            self.present = False
            return False
        self._net.poke([scale["ip"]])
        await asyncio.sleep(ARP_SETTLE_SECONDS)
        mac = (await self._net.neighbours(scale["ip"])).get(scale["ip"])
        self.present = mac is not None and mac == scale.get("mac", mac)
        if self.present:
            now = time.time()
            appeared = now - self._last_present > ABSENT_BEFORE_RETRIGGER_SECONDS
            self._last_present = now
            if appeared:
                self._on_appeared()
        return self.present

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
