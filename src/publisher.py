"""Receive the Pocket 4 Pro's camera-encoded 1080p on a saved local WLAN."""
import asyncio
import contextlib
import json
import os
import shutil
import socket
import struct
import sys
from pathlib import Path

from camera_wifi import join_camera_wifi


def encoder_config(url, fps):
    preset = struct.pack("<BHBBB3x", 0x0a, 6000, 2, 1, {25: 2, 30: 3}[fps])
    settings = dict(rtmpAddress=url, codec="HEVC", EnhancedRTMP=True, supportStopLive=False,
                    watermark=0, orientation="landscape")
    encoded = json.dumps(settings, separators=(",", ":")).replace("/", r"\/").encode()
    body = preset + struct.pack("<H", len(encoded)) + encoded
    return b"\1" + struct.pack("<H", len(body)) + body


TOGGLE = bytes.fromhex("01 01 1a 00 01")


async def start_publishing(exchange, ssid, password, url, fps):
    async def accepted(receiver, group, cmd, payload, seconds=12):
        reply = await exchange(receiver, group, cmd, payload, seconds=seconds)
        if reply[:1] != b"\0":
            raise RuntimeError(f"Livestream command {group:02x}/{cmd:02x} refused ({reply[:2].hex()}).")
    with contextlib.suppress(TimeoutError):
        await exchange(8, 2, 0x8e, TOGGLE + b"\2", seconds=3)
    await accepted(8, 2, 0xe1, b"\x1a")
    await asyncio.sleep(1)
    await join_camera_wifi(exchange, ssid, password)
    await accepted(8, 8, 0x78, encoder_config(url, fps))
    await accepted(8, 2, 0x8e, TOGGLE + b"\1")
    print("Camera RTMP publisher started.", flush=True)


async def stop_publishing(exchange, switching_to_preview):
    with contextlib.suppress(OSError):
        await exchange(8, 2, 0x8e, TOGGLE + b"\2", seconds=.6 if switching_to_preview else 5)


def ffmpeg_binary():
    binary = shutil.which("ffmpeg") or str(Path(sys.executable).with_name("ffmpeg"))
    if not os.access(binary, os.X_OK):
        raise RuntimeError("Native 1080p requires FFmpeg 8 or newer.")
    return binary


async def relay(conn, port):
    # The accepted socket inherits SO_BINDTODEVICE, including its return route.
    loop = asyncio.get_running_loop()
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    async def inbound():
        while data := await loop.sock_recv(conn, 65536):
            writer.write(data)
            await writer.drain()
    async def outbound():
        while data := await reader.read(65536):
            await loop.sock_sendall(conn, data)
    tasks = [asyncio.create_task(f()) for f in (inbound, outbound)]
    try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            task.result()
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        writer.close()
        await writer.wait_closed()


@contextlib.contextmanager
def rtmp_listener(address, interface):
    with socket.socket() as listener:
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_BINDTODEVICE, interface.encode() + b"\0")
        listener.bind((address, 0))
        listener.listen(1)
        listener.setblocking(False)
        yield listener


@contextlib.asynccontextmanager
async def receiver(listener, key):
    loop = asyncio.get_running_loop()
    peer = loop.create_future()
    with socket.socket() as free:
        free.bind(("127.0.0.1", 0))
        port = free.getsockname()[1]
    local = f"rtmp://127.0.0.1:{port}/live/{key}"
    read_fd, write_fd = os.pipe()
    try:
        proc = await asyncio.create_subprocess_exec(ffmpeg_binary(), "-nostdin", "-hide_banner",
            "-loglevel", "error", "-listen", "1", "-i", local, "-map", "0:v:0", "-c:v", "copy",
            "-f", "matroska", "-live", "1", "-cluster_time_limit", "100", "-flush_packets", "1",
            "pipe:1", stdout=write_fd, stderr=asyncio.subprocess.DEVNULL)
    except BaseException:
        os.close(read_fd)
        raise
    finally:
        os.close(write_fd)
    async def accept():
        conn, remote = await loop.sock_accept(listener)
        with conn:
            peer.set_result(remote[0])
            await relay(conn, port)
    task = None
    try:
        for _ in range(30):
            if proc.returncode is not None:
                raise RuntimeError("Cannot start the local FFmpeg RTMP listener.")
            check = await asyncio.create_subprocess_exec("ss", "-Hln4t", f"sport = :{port}",
                                                        stdout=asyncio.subprocess.PIPE)
            out, _ = await check.communicate()
            if f"127.0.0.1:{port}".encode() in out:
                break
            await asyncio.sleep(.1)
        else:
            raise RuntimeError("The local RTMP receiver did not start listening.")
        task = asyncio.create_task(accept())
        yield read_fd, peer
    finally:
        if task:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        if proc.returncode is None:
            proc.kill()
        await proc.wait()
        os.close(read_fd)
