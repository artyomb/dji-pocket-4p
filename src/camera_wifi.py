"""Join the paired Pocket to the laptop's shared Wi-Fi and locate it for preview."""
import asyncio
import contextlib
import ipaddress
import itertools
import json
import socket
import subprocess
import time

from wire import packed
from diagnostics import display_text


def wlan(profile, iface, *, activate=True):
    def nm(*args):
        p = subprocess.run(["nmcli", "--escape", "no", *args], capture_output=True, timeout=30)
        if p.returncode:
            raise RuntimeError(f"NetworkManager could not use Wi-Fi profile {profile}.")
        return p.stdout.rstrip(b"\n")

    if iface is None:
        devices = nm("-t", "-f", "DEVICE,TYPE", "device").decode().splitlines()
        wifi = [row.rsplit(":", 1)[0] for row in devices if row.endswith(":wifi")]
        if len(wifi) != 1:
            raise RuntimeError("Select the Wi-Fi adapter with --interface.")
        iface = wifi[0]
    active = nm("-g", "GENERAL.CONNECTION", "device", "show", iface).decode()
    if not profile:
        if active in ("", "--"):
            raise RuntimeError("Connect to the shared Wi-Fi or specify its saved profile with --network.")
        profile = active
    if active != profile and not activate:
        raise ConnectionError(f"Ожидание сети Wi-Fi {profile}.")
    ssid = nm("-g", "802-11-wireless.ssid", "connection", "show", "id", profile)
    password = nm("--show-secrets", "-g", "802-11-wireless-security.psk", "connection", "show", "id", profile)
    if not ssid or not password:
        raise RuntimeError(f"Missing SSID or saved WPA password for {profile}.")
    if active != profile:
        nm("--wait", "25", "connection", "up", "id", profile, "ifname", iface)
    deadline = time.monotonic() + 45
    while time.monotonic() < deadline:
        info = nm("-g", "GENERAL.STATE,GENERAL.CONNECTION,IP4.ADDRESS", "device", "show", iface)
        state, connection, *addresses = info.decode().splitlines()
        if state.split()[0] == "100" and connection == profile and addresses and addresses[0]:
            return ssid, password, ipaddress.IPv4Interface(addresses[0]), iface
        time.sleep(.3)
    raise RuntimeError(f"No active IPv4 connection to {profile} on {iface}.")


async def join_camera_wifi(exchange, ssid, password, *, retry_delays=(2, 2)):
    for attempt in range(len(retry_delays) + 1):
        print(f"Joining camera to {display_text(ssid)} (attempt {attempt+1})…", flush=True)
        reply = await exchange(7, 7, 0x47, packed(ssid) + packed(password), seconds=25)
        if reply in (b"\0\0", b"\0\0\0"):
            return
        if reply[:2] != b"\1\xff" or attempt == len(retry_delays):
            raise RuntimeError(f"Camera WLAN join refused ({reply[:2].hex()}).")
        await asyncio.sleep(retry_delays[attempt])


async def wifi_identity(exchange):
    identity = await exchange(7, 7, 7)
    if len(identity) < 3 or identity[:1] != b"\0" or identity[1] != len(identity) - 2:
        raise RuntimeError("The paired camera did not report its Wi-Fi identity.")
    return identity


async def join_for_preview(exchange, ssid, password, *, expected_identity=None):
    identity = await wifi_identity(exchange)
    if expected_identity is not None and identity != expected_identity:
        raise ConnectionError("Ответила другая камера Pocket.")
    # Select the shooting mode first; changing it after association can drop Wi-Fi.
    with contextlib.suppress(TimeoutError):
        result = await exchange(8, 2, 0xe1, b"\1", seconds=3)
        # This body returns DA when leaving a stopped RTMP session, then
        # joins in Video mode and delivers 720p. Verify that path on LAN.
        if result != b"\xda" and result[:1] != b"\0":
            raise RuntimeError(f"Video mode request refused ({result[:2].hex()}).")
    role = await exchange(7, 7, 0x39, b"\0")
    if role != b"\0\1":
        if len(role) != 2 or role[0] != 0:
            raise RuntimeError(f"Unknown camera Wi-Fi role ({role.hex()}).")
        if await exchange(7, 7, 0x48, b"\1") != b"\0\0":
            raise RuntimeError("The Pocket refused Wi-Fi station mode.")
        deadline = asyncio.get_running_loop().time() + 12
        while asyncio.get_running_loop().time() < deadline:
            if await exchange(7, 7, 0x39, b"\0") == b"\0\1":
                break
            await asyncio.sleep(.2)
        else:
            raise RuntimeError("The Pocket did not enter Wi-Fi station mode.")
    # The role readback signals readiness. Allow the radio its old settling
    # window only if the camera actually reports a transient join refusal.
    await join_camera_wifi(exchange, ssid, password, retry_delays=(1, 3, 6))
    return identity


def bind_wifi(sock, local, iface):
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_BINDTODEVICE, iface.encode() + b"\0")
    sock.bind((str(local.ip), 0))
    sock.setblocking(False)


async def preview_hosts(local, iface, identity, hint):
    network = local.network
    if hint:
        if hint not in network or hint in (local.ip, network.network_address, network.broadcast_address):
            raise ValueError(f"--camera-ip must be a camera address on {network}.")
        yield str(hint)
        return

    # Check the matching DHCP neighbor first. The suffix is a hint only;
    # the datalink verifies the complete BLE identity before enabling video.
    neighbors = await asyncio.create_subprocess_exec("ip", "-j", "-4", "neigh", "show",
                                                     "dev", iface, stdout=asyncio.subprocess.PIPE)
    data, _ = await neighbors.communicate()
    suffix = identity[2:].decode(errors="ignore").rsplit("-", 1)[-1].lower()
    seen = set()
    for entry in json.loads(data or b"[]"):
        mac = entry.get("lladdr", "").replace(":", "")
        if len(suffix) == 4 and mac.endswith(suffix) and ipaddress.IPv4Address(entry["dst"]) in network:
            seen.add(entry["dst"])
            yield entry["dst"]

    if network.num_addresses > 1024:
        raise ValueError(f"Specify --camera-ip for a network larger than /22 ({network}).")

    async def has_camera_service(host):
        with socket.socket() as sock:
            bind_wifi(sock, local, iface)
            try:
                await asyncio.wait_for(asyncio.get_running_loop().sock_connect(sock, (host, 7001)), .8)
            except OSError:
                return None
            return host

    hosts = (str(h) for h in network.hosts() if h != local.ip and str(h) not in seen)
    for batch in itertools.batched(hosts, 32):
        for host in await asyncio.gather(*(has_camera_service(h) for h in batch)):
            if host:
                yield host
