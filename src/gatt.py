"""Standard GATT discovery and writes on Linux's LE fixed ATT channel (Python 3.14)."""
import asyncio
import contextlib
import socket
import struct
from collections import defaultdict

from diagnostics import diagnostics
from wire import frames, u16


@contextlib.asynccontextmanager
async def att_connection(device):
    loop = asyncio.get_running_loop()
    props = device.details.get("props", {})
    kind = socket.BDADDR_LE_RANDOM if props.get("AddressType") == "random" else socket.BDADDR_LE_PUBLIC
    for attempt in range(3):
        with socket.socket(socket.AF_BLUETOOTH, socket.SOCK_SEQPACKET, socket.BTPROTO_L2CAP) as sock:
            sock.setblocking(False)
            sock.bind(("00:00:00:00:00:00", 0, 4, socket.BDADDR_LE_PUBLIC))
            try:
                await asyncio.wait_for(loop.sock_connect(sock, (device.address, 0, 4, kind)), 10)
            except OSError:
                if attempt == 2:
                    raise
            else:
                yield sock
                return
        await asyncio.sleep(2)


@contextlib.asynccontextmanager
async def camera_gatt(device):
    loop = asyncio.get_running_loop()
    async with att_connection(device) as sock:
        replies, inbox = asyncio.Queue(), asyncio.Queue()
        buffers = defaultdict(bytearray)
        handles = {}

        async def read():
            try:
                while True:
                    data = await loop.sock_recv(sock, 517)
                    if not data:
                        raise ConnectionError("Camera closed its Bluetooth connection.")
                    if data[0] in (0x1b, 0x1d) and len(data) >= 3:
                        if data[0] == 0x1d:
                            await loop.sock_sendall(sock, b"\x1e")
                        handle = u16(data, 1)
                        if handle in handles.values():
                            buf = buffers[handle]
                            buf.extend(data[3:])
                            for raw in frames(buf):
                                diagnostics.frame("RX", raw)
                                if raw[9] == 7 or (raw[9] in (2, 8) and raw[8] & 0x80):
                                    inbox.put_nowait(raw)
                    else:
                        replies.put_nowait(data)
            except OSError as err:
                replies.put_nowait(err)
                inbox.put_nowait(err)

        async def request(data, end_ok=False):
            await loop.sock_sendall(sock, data)
            result = await asyncio.wait_for(replies.get(), 5)
            if isinstance(result, OSError):
                raise result
            if result[0] == 1:
                if end_ok and len(result) == 5 and result[4] == 0x0a:
                    return None
                raise RuntimeError(f"Camera GATT request {data[0]:02x} failed ({result[-1]:02x}).")
            if result[0] != data[0] + 1:
                raise RuntimeError("Unexpected camera GATT reply.")
            return result

        reader = asyncio.create_task(read())
        try:
            mtu = u16(await request(bytes.fromhex("02 05 02")), 1)
            if mtu < 54:
                raise RuntimeError("Camera GATT MTU is too small for pairing.")
            chars = []
            start = 1
            while start <= 65535:
                reply = await request(struct.pack("<BHHH", 8, start, 65535, 0x2803), end_ok=True)
                if reply is None:
                    break
                size = reply[1]
                if size not in (7, 21) or (len(reply)-2) % size or len(reply) <= 2:
                    raise RuntimeError("Malformed GATT characteristic list.")
                for off in range(2, len(reply), size):
                    chars.append((u16(reply, off), u16(reply, off+3), reply[off+5:off+size]))
                start = chars[-1][0] + 1
            for i, (_, value, uuid) in enumerate(chars):
                if uuid not in (b"\xf4\xff", b"\xf5\xff"):
                    continue
                end = chars[i+1][0]-1 if i+1 < len(chars) else 65535
                info = await request(struct.pack("<BHH", 4, value+1, end))
                if info[1] != 1:
                    raise RuntimeError("Missing GATT notification descriptor.")
                cccd = next((u16(info, off) for off in range(2, len(info)-3, 4)
                             if u16(info, off+2) == 0x2902), None)
                if cccd is None:
                    raise RuntimeError("Missing GATT notification descriptor.")
                handles[uuid[0]] = value
                await request(struct.pack("<BHH", 0x12, cccd, 1))
            if handles.keys() != {0xf4, 0xf5}:
                raise RuntimeError("Camera pairing characteristics are missing.")
            await request(struct.pack("<BHH", 0x12, handles[0xf4], 1))

            async def write(data):
                await loop.sock_sendall(sock, struct.pack("<BH", 0x52, handles[0xf5]) + data)
                diagnostics.frame("TX", data)
            yield write, inbox
        finally:
            reader.cancel()
            await asyncio.gather(reader, return_exceptions=True)
