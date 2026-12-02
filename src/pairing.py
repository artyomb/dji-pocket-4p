"""Pair with a selected Pocket, using its on-camera approval flow."""
import asyncio
import contextlib
import os
import uuid
from pathlib import Path

from bleak import BleakScanner

from diagnostics import ble_log, diagnostics
from gatt import camera_gatt
from wire import frame, pairing_frame, u16


def local_identity():
    # Give this Linux user a repeatable, installation-specific camera pairing ID.
    machine = Path("/etc/machine-id").read_text().strip()
    return uuid.uuid5(uuid.NAMESPACE_URL, f"pocket-webcam/{machine}/{os.getuid()}").hex.encode()


async def find_camera(target):
    ble_log("SCAN поиск камеры")
    seen = await BleakScanner.discover(timeout=8, return_adv=True)
    matches = []
    for device, advert in seen.values():
        name = advert.local_name or device.name or ""
        if target:
            if target.casefold() in (name.casefold(), device.address.casefold()):
                matches.append(device)
        elif "pocket4" in name.lower().replace(" ", ""):
            matches.append(device)
    if len(matches) != 1:
        raise RuntimeError("Power on the Pocket and close other camera apps." if not matches else
                           "Select one camera with --camera: " + ", ".join(d.address for d in matches))
    return matches[0]


@contextlib.asynccontextmanager
async def paired_link(device):
    ble_log(f"CONNECT {device.address}")
    async with camera_gatt(device) as (write, inbox):
        lock = asyncio.Lock()

        async def send(data):
            async with lock:
                await asyncio.sleep(.15)
                await write(data)

        async def receive(predicate, seconds):
            async with asyncio.timeout(seconds):
                while True:
                    reply = await inbox.get()
                    if isinstance(reply, OSError):
                        raise reply
                    if predicate(reply):
                        return reply

        def pairing_event(raw):
            return raw[4:6] == b"\x07\x02" and raw[9] == 7 and (
                raw[10] == 0x45 and raw[8] & 128 and u16(raw, 6) == 0x8092 or
                raw[10] == 0x46 and not raw[8] & 128)

        await send(frame(0xf0, 0x802b, 0, 0x2b, b"\4\0"))
        await send(pairing_frame(local_identity()))
        reply = await receive(pairing_event, 12)
        if reply[10] == 0x45:
            status = reply[11:-2]
            if status == b"\x00\x02":
                print("Approve the connection on the camera touchscreen now.", flush=True)
                reply = await receive(lambda r: pairing_event(r) and r[10] == 0x46, 90)
            elif status != b"\x00\x01":
                raise RuntimeError(f"Camera declined pairing ({status.hex()}).")
        if reply[10] == 0x46:
            await send(frame(7, u16(reply, 6), 7, 0x46, b"\0", flags=0xc0))
        print("Camera pairing approved.", flush=True)

        async def heartbeat():
            while True:
                await asyncio.sleep(1)
                await send(frame(0xf0, 0x802b, 0, 0x2b, b"\1\1"))

        sequence = 0x8100

        async def exchange(receiver, group, cmd, payload=b"", *, seconds=5):
            nonlocal sequence
            sequence = (sequence + 1) & 0xffff
            seq = sequence
            await send(frame(receiver, seq, group, cmd, payload))
            try:
                raw = await receive(lambda r: r[4:6] == bytes((receiver, 2)) and r[8] & 128
                                    and r[9:11] == bytes((group, cmd)) and u16(r, 6) == seq, seconds)
            except TimeoutError:
                diagnostics.timeout(group, cmd, seq)
                raise
            return raw[11:-2]

        pulse = asyncio.create_task(heartbeat())
        try:
            yield exchange
        finally:
            pulse.cancel()
            await asyncio.gather(pulse, return_exceptions=True)

class CameraBluetooth:
    """Keep the live publisher's paired connection available for the next source."""

    def __init__(self, target):
        self.target = target
        self.address = None
        self.stack = contextlib.AsyncExitStack()
        self.exchange = None

    async def connect(self):
        device = None
        if self.exchange is not None:
            # While leaving RTMP the radio can ignore the first request. Repeat
            # the read-only query on the same connection before rediscovering.
            for timeout in (.8, 1, 1.5):
                try:
                    await self.exchange(7, 7, 7, seconds=timeout)
                    return self.exchange
                except TimeoutError:
                    continue
                except OSError:
                    break
            await self.close()
            device = await BleakScanner.find_device_by_address(self.address, timeout=2.5)
        if device is None:
            device = await find_camera(self.target)
        self.exchange = await self.stack.enter_async_context(paired_link(device))
        self.address = device.address
        return self.exchange

    async def close(self):
        self.exchange = None
        await self.stack.aclose()
