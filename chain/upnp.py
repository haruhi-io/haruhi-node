"""UPnP IGD port mapping, so a home node opens its own port on the router.

Pure Python, no native library: SSDP discovery over UDP multicast, read the
router's device description, then SOAP calls to its WANIPConnection (or
WANPPPConnection) service:

    AddPortMapping       open external TCP port -> this machine's port
    GetExternalIPAddress what the internet sees (detects carrier-grade NAT)
    DeletePortMapping    on shutdown

The mapping is leased and renewed every half lease, so a crashed node's
mapping expires on its own. Many routers ship with UPnP off; then the node
just stays outbound-only and the explorer tells the user to forward the port
by hand. Disable with UPNP=0.
"""

from __future__ import annotations

import ipaddress
import os
import socket
import threading
import time
import xml.etree.ElementTree as ET
from dataclasses import asdict, dataclass
from typing import Any
from urllib.parse import urljoin, urlsplit

import httpx

SSDP_ADDR = ("239.255.255.250", 1900)
SEARCH_TARGETS = (
    "urn:schemas-upnp-org:device:InternetGatewayDevice:2",
    "urn:schemas-upnp-org:device:InternetGatewayDevice:1",
    "urn:schemas-upnp-org:service:WANIPConnection:1",
)
WAN_SERVICES = (
    "urn:schemas-upnp-org:service:WANIPConnection:2",
    "urn:schemas-upnp-org:service:WANIPConnection:1",
    "urn:schemas-upnp-org:service:WANPPPConnection:1",
)
DESCRIPTION = os.getenv("UPNP_DESCRIPTION", "Haruhi node")
LEASE_S = int(os.getenv("UPNP_LEASE_S", "3600"))
MAX_XML = 256 * 1024
_CGNAT = ipaddress.ip_network("100.64.0.0/10")


class UpnpError(RuntimeError):
    pass


@dataclass
class UpnpStatus:
    # disabled | skipped | searching | mapped | no-router | failed
    state: str = "disabled"
    detail: str = ""
    router: str = ""
    internal: str = ""  # lan_ip:port the router forwards to
    external_ip: str = ""
    external_port: int = 0
    behind_cgnat: bool = False  # router's own WAN address is not public
    updated_at: float = 0.0

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class Gateway:
    control_url: str
    service_type: str
    location: str


# ------------------------------------------------------------------ discovery


def discover(timeout: float = 2.0) -> list[str]:
    """SSDP M-SEARCH; returns the LOCATION URLs of answering gateways."""
    found: list[str] = []
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP) as s:
        s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 2)
        s.settimeout(0.25)
        for st in SEARCH_TARGETS:
            msg = (
                "M-SEARCH * HTTP/1.1\r\n"
                f"HOST: {SSDP_ADDR[0]}:{SSDP_ADDR[1]}\r\n"
                'MAN: "ssdp:discover"\r\n'
                "MX: 1\r\n"
                f"ST: {st}\r\n\r\n"
            )
            try:
                s.sendto(msg.encode(), SSDP_ADDR)
            except OSError:
                return found  # no network / multicast blocked
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                data, _ = s.recvfrom(4096)
            except socket.timeout:
                continue
            except OSError:
                break
            for line in data.decode("latin-1").split("\r\n"):
                key, _, value = line.partition(":")
                if key.strip().lower() == "location":
                    loc = value.strip()
                    if loc.startswith("http") and loc not in found:
                        found.append(loc)
    return found


def _tag(el: ET.Element) -> str:
    return el.tag.rsplit("}", 1)[-1]


def _child_text(el: ET.Element, name: str) -> str:
    for c in el:
        if _tag(c) == name:
            return (c.text or "").strip()
    return ""


def parse_description(xml_bytes: bytes, location: str) -> Gateway | None:
    """Find the WAN connection service in a device description."""
    root = ET.fromstring(xml_bytes)
    base = location
    for el in root.iter():
        if _tag(el) == "URLBase" and (el.text or "").strip():
            base = el.text.strip()
    services = [el for el in root.iter() if _tag(el) == "service"]
    for wanted in WAN_SERVICES:
        for svc in services:
            if _child_text(svc, "serviceType") == wanted:
                ctrl = _child_text(svc, "controlURL")
                if ctrl:
                    return Gateway(urljoin(base, ctrl), wanted, location)
    return None


def _fetch(client: httpx.Client, url: str) -> bytes:
    r = client.get(url)
    r.raise_for_status()
    if len(r.content) > MAX_XML:
        raise UpnpError("device description too large")
    return r.content


def find_gateway(client: httpx.Client, timeout: float = 2.0) -> Gateway | None:
    for loc in discover(timeout):
        try:
            gw = parse_description(_fetch(client, loc), loc)
        except (httpx.HTTPError, ET.ParseError, UpnpError):
            continue
        if gw:
            return gw
    return None


# ----------------------------------------------------------------------- SOAP


def _soap(client: httpx.Client, gw: Gateway, action: str, args: list[tuple[str, Any]]) -> dict[str, str]:
    from xml.sax.saxutils import escape

    body = "".join(f"<{k}>{escape(str(v))}</{k}>" for k, v in args)
    envelope = (
        '<?xml version="1.0"?>'
        '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" '
        's:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/"><s:Body>'
        f'<u:{action} xmlns:u="{gw.service_type}">{body}</u:{action}>'
        "</s:Body></s:Envelope>"
    )
    r = client.post(
        gw.control_url,
        content=envelope.encode(),
        headers={"Content-Type": 'text/xml; charset="utf-8"', "SOAPAction": f'"{gw.service_type}#{action}"'},
    )
    if len(r.content) > MAX_XML:
        raise UpnpError("SOAP reply too large")
    try:
        root = ET.fromstring(r.content) if r.content else None
    except ET.ParseError as exc:
        raise UpnpError(f"{action}: unreadable reply") from exc
    if r.status_code != 200:
        code = desc = ""
        if root is not None:
            for el in root.iter():
                if _tag(el) == "errorCode":
                    code = (el.text or "").strip()
                elif _tag(el) == "errorDescription":
                    desc = (el.text or "").strip()
        raise UpnpError(f"{action} refused ({code or r.status_code}{': ' + desc if desc else ''})")
    out: dict[str, str] = {}
    if root is not None:
        for el in root.iter():
            if _tag(el).startswith("New"):
                out[_tag(el)] = (el.text or "").strip()
    return out


def add_mapping(client, gw: Gateway, ext_port: int, lan_ip: str, int_port: int, lease: int) -> None:
    args = [
        ("NewRemoteHost", ""),
        ("NewExternalPort", ext_port),
        ("NewProtocol", "TCP"),
        ("NewInternalPort", int_port),
        ("NewInternalClient", lan_ip),
        ("NewEnabled", 1),
        ("NewPortMappingDescription", DESCRIPTION),
        ("NewLeaseDuration", lease),
    ]
    try:
        _soap(client, gw, "AddPortMapping", args)
    except UpnpError as exc:
        if "725" in str(exc) and lease:  # OnlyPermanentLeasesSupported
            args[-1] = ("NewLeaseDuration", 0)
            _soap(client, gw, "AddPortMapping", args)
        else:
            raise


def delete_mapping(client, gw: Gateway, ext_port: int) -> None:
    _soap(client, gw, "DeletePortMapping",
          [("NewRemoteHost", ""), ("NewExternalPort", ext_port), ("NewProtocol", "TCP")])


def external_ip(client, gw: Gateway) -> str:
    return _soap(client, gw, "GetExternalIPAddress", []).get("NewExternalIPAddress", "")


def lan_ip_towards(router_url: str) -> str:
    """This machine's address on the router's network."""
    host = urlsplit(router_url).hostname or "192.168.1.1"
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.connect((host, 1900))  # UDP connect sends nothing; it just picks the route
        return s.getsockname()[0]


def is_cgnat(ip: str) -> bool:
    """True if the router's WAN address is private or carrier-grade NAT, so
    even a mapped port can't be reached from the internet."""
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return False
    return addr in _CGNAT or addr.is_private


# --------------------------------------------------------------------- mapper


class PortMapper:
    """Opens and keeps open one TCP port on the router. Thread-safe status."""

    def __init__(self, port: int, bind_host: str = "0.0.0.0", tries: int = 4, http=None,
                 on_mapped=None) -> None:
        self.port = port
        self.on_mapped = on_mapped  # called with the external port when it opens or changes
        self.bind_host = bind_host
        self.tries = tries  # external ports port, port+1, ... if the first is taken
        self.http = http
        self.status = UpnpStatus()
        self._gw: Gateway | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()

    def _set(self, **kw) -> None:
        with self._lock:
            for k, v in kw.items():
                setattr(self.status, k, v)
            self.status.updated_at = time.time()

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return self.status.as_dict()

    def map_once(self) -> bool:
        """Discover, map, read external IP. Returns True if mapped."""
        try:
            if ipaddress.ip_address(self.bind_host).is_loopback:
                self._set(state="skipped", detail="node listens on localhost only (HOST); nothing to forward")
                return False
        except ValueError:
            pass
        self._set(state="searching", detail="looking for a UPnP router")
        client = self.http or httpx.Client(timeout=5.0)
        gw = self._gw or find_gateway(client)
        if gw is None:
            self._set(state="no-router", detail="no UPnP router answered (off on the router, or not on a home LAN)")
            return False
        self._gw = gw
        router = urlsplit(gw.location).hostname or ""
        try:
            lan_ip = lan_ip_towards(gw.location)
        except OSError as exc:
            self._set(state="failed", router=router, detail=f"cannot find LAN address: {exc}")
            return False
        last = ""
        ports = [self.status.external_port] if self.status.external_port else []
        ports += [self.port + i for i in range(self.tries) if self.port + i not in ports]
        for ext in ports:
            try:
                add_mapping(client, gw, ext, lan_ip, self.port, LEASE_S)
            except (UpnpError, httpx.HTTPError) as exc:
                last = str(exc)
                continue
            try:
                wan = external_ip(client, gw)
            except (UpnpError, httpx.HTTPError):
                wan = ""
            cgnat = bool(wan) and is_cgnat(wan)
            changed = self.status.state != "mapped" or self.status.external_port != ext
            self._set(
                state="mapped", router=router, internal=f"{lan_ip}:{self.port}",
                external_ip=wan, external_port=ext, behind_cgnat=cgnat,
                detail=("router port opened, but your ISP puts the router behind carrier-grade NAT, "
                        "so it is still unreachable from the internet") if cgnat else "router port opened",
            )
            if changed and self.on_mapped:
                try:
                    self.on_mapped(ext)
                except Exception:  # noqa: BLE001 - never kill the renew loop
                    pass
            return True
        self._set(state="failed", router=router, detail=f"router refused the mapping: {last}")
        return False

    def _loop(self) -> None:
        while not self._stop.is_set():
            ok = self.map_once()
            # Renew at half the lease; after a failure, retry less often.
            if self._stop.wait(max(60, LEASE_S // 2) if ok else 600):
                break

    def start(self) -> "PortMapper":
        self._thread = threading.Thread(target=self._loop, name="upnp", daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        self._stop.set()
        gw, ext = self._gw, self.status.external_port
        if gw and ext and self.status.state == "mapped":
            try:
                delete_mapping(self.http or httpx.Client(timeout=3.0), gw, ext)
            except (UpnpError, httpx.HTTPError):
                pass  # the lease expires anyway
            self._set(state="disabled", detail="mapping removed on shutdown")
