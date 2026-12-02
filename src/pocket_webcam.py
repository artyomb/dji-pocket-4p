import argparse
import asyncio
import contextlib
import errno
import ipaddress
import secrets
import signal
import subprocess
import sys
from pathlib import Path

from bleak.exc import BleakError

from camera_wifi import join_for_preview, wifi_identity, wlan
from diagnostics import diagnostics
from live import NativeFormatMismatch, camera_identity, camera_link, preview_link, stream, webcam_output, wifi_exchange
from pairing import CameraBluetooth
from protocol_log import protocol_log
from publisher import TOGGLE, encoder_config, receiver, rtmp_listener, start_publishing, stop_publishing
from video_modes import DEFAULT, VideoModes


def webcam_device(selected):
    devices = {"/dev/" + p.name: (p / "name").read_text().strip()
               for p in Path("/sys/devices/virtual/video4linux").glob("video*")}
    if selected in devices:
        return selected
    if selected is None:
        for name in ("DJI Pocket Wi-Fi", "OBS Virtual Camera"):
            for path, label in devices.items():
                if label == name:
                    return path
    raise RuntimeError("Select an available v4l2loopback device with --device /dev/videoN.")


async def main():
    parser = argparse.ArgumentParser(description="Use a DJI Pocket 4 Pro as a Linux Wi-Fi webcam.")
    parser.add_argument("--camera", help="camera's Bluetooth address or exact advertised name")
    parser.add_argument("--interface", help="Wi-Fi adapter to use, e.g. wlan0")
    parser.add_argument("--device", help="virtual webcam path, e.g. /dev/videoN")
    parser.add_argument("--network", help="saved NetworkManager profile for shared Wi-Fi (default: current Wi-Fi)")
    parser.add_argument("--camera-ip", type=ipaddress.IPv4Address, help="camera's LAN address for UDP preview (default: discover)")
    args = parser.parse_args()
    device = webcam_device(args.device)
    print(f"Webcam output: {device}", flush=True)
    loop = asyncio.get_running_loop()
    task = asyncio.current_task()
    loop.add_signal_handler(signal.SIGTERM, task.cancel)
    modes = VideoModes()
    bluetooth = CameraBluetooth(args.camera)
    try:
        async with diagnostics.serve():
            await serve(args, device, modes, bluetooth)
    finally:
        await bluetooth.close()


async def serve(args, device, modes, bluetooth):
    reverting = False
    retried = False
    while True:
        modes.ready = False
        session = asyncio.create_task(run_source(args, device, modes, bluetooth))
        changed = asyncio.create_task(modes.change.wait())
        try:
            done, _ = await asyncio.wait((session, changed), return_when=asyncio.FIRST_COMPLETED)
            if session in done:
                try:
                    session.result()
                except Exception as error:
                    if isinstance(error, NativeFormatMismatch) and not retried:
                        # The Pocket can apply the new rate to the next start.
                        print(f"{error} Restarting the publisher once.", flush=True)
                        retried = True
                        continue
                    fallback = modes.previous if not modes.ready and modes.previous != modes.current else DEFAULT
                    if modes.current == fallback or (reverting and not modes.ready):
                        raise
                    reverting = True
                    modes.notice = f"Не удалось использовать {modes.current}: {error}"
                    print(modes.notice, file=sys.stderr, flush=True)
                    modes.requested = fallback
                else:
                    return
            else:
                reverting = False
        finally:
            session.cancel()
            changed.cancel()
            await asyncio.gather(session, changed, return_exceptions=True)
            if not modes.switching_to_preview:
                await bluetooth.close()
        modes.previous, modes.current = modes.current, modes.requested
        retried = False
        modes.change.clear()


async def run_source(args, device, modes, bluetooth):
    diagnostics.prepare(args.network)
    ssid, password, local, iface = await asyncio.to_thread(wlan, args.network, args.interface)
    diagnostics.network(ssid, password, local, iface)
    identity = None
    if modes.current[0] == "preview":
        try:
            exchange = await bluetooth.connect(wait_for_device=True)
            identity = await join_for_preview(exchange, ssid, password)
        finally:
            await bluetooth.close()
    async with contextlib.AsyncExitStack() as lifetime:
        webcam = lifetime.enter_context(webcam_output(device))
        publisher = None
        if identity is None:
            publisher = LivePublisher(bluetooth, modes)
            lifetime.push_async_callback(publisher.close)
        manual = asyncio.Event()
        requested = False

        def reconnect():
            nonlocal requested
            if requested or (manual.is_set() and not modes.ready):
                return "Переподключение камеры уже выполняется."
            requested = True
            session.cancel()
            return "Запрошено переподключение камеры."

        diagnostics.on_reconnect = reconnect
        try:
            while True:
                session = asyncio.create_task(reconnect_stream(
                    args, webcam, modes, (ssid, password, local, iface), identity, publisher, bluetooth, manual))
                try:
                    await session
                    return
                except asyncio.CancelledError:
                    if asyncio.current_task().cancelling() or not requested:
                        raise
                    requested = False
                    manual.set()
                    modes.ready = False
                    diagnostics.fields["stage"] = "переподключение камеры"
                    protocol_log("WIFI", "RECONNECT по команде пульта")
        finally:
            diagnostics.on_reconnect = None


async def reconnect_stream(args, webcam, modes, network_settings, identity, publisher, bluetooth, manual):
    ssid, password, local, iface = network_settings
    retry_delay = 1 if manual.is_set() else 0
    while True:
        async with contextlib.AsyncExitStack() as session:
            try:
                if retry_delay:
                    network, password, local, iface = await asyncio.to_thread(wlan, args.network, iface,
                                                                              activate=False)
                    if network != ssid:
                        raise ConnectionError("Ожидание исходной сети Wi-Fi.")
                    diagnostics.network(ssid, password, local, iface)
                    diagnostics.fields["stage"] = "поиск камеры после обрыва"
                if identity is not None:
                    try:
                        link = await session.enter_async_context(preview_link(local, iface, identity, args.camera_ip))
                    except (OSError, RuntimeError):
                        if not retry_delay:
                            raise
                        device = None
                        if not manual.is_set():
                            device = await bluetooth.advertised_device()
                            if device is None:
                                raise
                            protocol_log("WIFI", "RECONNECT знакомая Pocket появилась по Bluetooth")
                        diagnostics.fields["stage"] = "подключение камеры к Wi-Fi через Bluetooth"
                        try:
                            exchange = await bluetooth.connect(device)
                            await join_for_preview(exchange, ssid, password, expected_identity=identity)
                        except (OSError, RuntimeError, BleakError):
                            # The next attempt starts with Wi-Fi discovery again.
                            manual.clear()
                            raise
                        finally:
                            await bluetooth.close()
                        link = await session.enter_async_context(preview_link(local, iface, identity, args.camera_ip))
                    fd = None
                else:
                    link, fd = await session.enter_async_context(
                        publisher.connect(ssid, password, local, iface, args.camera_ip))
            except (OSError, RuntimeError, BleakError, subprocess.TimeoutExpired) as error:
                if not retry_delay:
                    raise
                reason = error
            else:
                if retry_delay:
                    diagnostics.fields["stage"] = "камера подключена"
                    protocol_log("WIFI", f"RECONNECT канал управления открыт · {link.sock.getpeername()[0]}")
                try:
                    await stream(webcam, modes, link, native_fd=fd)
                    return
                except NativeFormatMismatch as error:
                    if not retry_delay or publisher is None:
                        raise
                    publisher.reconfigure = True
                    reason = error
                except OSError as error:
                    network_error = isinstance(error, (ConnectionError, TimeoutError)) or error.errno in (
                        errno.ENETDOWN, errno.ENETUNREACH, errno.EHOSTDOWN, errno.EHOSTUNREACH,
                        errno.EADDRNOTAVAIL, errno.ENODEV)
                    if not network_error or not (modes.ready or retry_delay):
                        raise
                    if modes.ready:
                        retry_delay = 0
                        manual.clear()
                    reason = error
        modes.ready = False
        retry_delay = min(10, max(1, retry_delay * 2))
        diagnostics.fields["stage"] = f"восстановление Wi-Fi · повтор через {retry_delay} с"
        protocol_log("WIFI", f"RECONNECT {str(reason) or type(reason).__name__} · повтор через {retry_delay} с")
        await asyncio.sleep(retry_delay)


class LivePublisher:
    def __init__(self, bluetooth, modes):
        self.bluetooth = bluetooth
        self.modes = modes
        self.fps = int(modes.current[0][-2:])
        self.key = secrets.token_hex(12)
        self.listener = None
        self.sockets = contextlib.ExitStack()
        self.exchange = None
        self.identity = None
        self.published_url = None
        self.reconfigure = False

    async def close(self):
        try:
            if self.exchange is not None:
                await stop_publishing(self.exchange, self.modes.switching_to_preview)
        finally:
            self.sockets.close()

    async def resume_wifi(self, local, iface, hint, url):
        async with preview_link(local, iface, self.identity, hint) as link:
            if self.reconfigure or url != self.published_url:
                reply = await wifi_exchange(link, 8, 8, 0x78, encoder_config(url, self.fps))
                if reply[:1] != b"\0":
                    raise ConnectionError("Камера отклонила адрес RTMP по Wi-Fi.")
            reply = await wifi_exchange(link, 8, 2, 0x8e, TOGGLE + b"\1")
            if reply[:1] != b"\0":
                raise ConnectionError("Камера отклонила возобновление RTMP по Wi-Fi.")
            protocol_log("WIFI", "RECONNECT камера приняла команду запуска RTMP по Wi-Fi")

    async def start_ble(self, ssid, password, url, peer):
        probe = asyncio.create_task(self.bluetooth.connect(wait_for_device=self.identity is None))
        try:
            if self.identity is not None:
                await asyncio.wait((probe, peer), return_when=asyncio.FIRST_COMPLETED)
                if peer.done():
                    return
            exchange = await probe
        finally:
            probe.cancel()
            await asyncio.gather(probe, return_exceptions=True)
        identity = await wifi_identity(exchange)
        if self.identity is not None and identity != self.identity:
            raise ConnectionError("Идентификатор Pocket изменился.")
        self.identity = identity
        if peer.done():
            return
        self.exchange = exchange
        await start_publishing(exchange, ssid, password, url, self.fps)
        self.published_url = url

    @contextlib.asynccontextmanager
    async def connect(self, ssid, password, local, iface, hint):
        if self.listener is None or self.listener.getsockname()[0] != str(local.ip):
            self.sockets.close()
            self.listener = None
            self.listener = self.sockets.enter_context(rtmp_listener(str(local.ip), iface))
        port = self.listener.getsockname()[1]
        url = f"rtmp://{local.ip}:{port}/live/{self.key}"
        async with receiver(self.listener, self.key) as (fd, peer):
            if self.published_url is not None:
                protocol_log("WIFI", "RECONNECT ожидание повторного RTMP-подключения камеры")
                if url == self.published_url and not self.reconfigure:
                    await asyncio.wait((peer,), timeout=8)
                if not peer.done():
                    # The camera may reconnect by itself while we look for its new IP.
                    resume = asyncio.create_task(self.resume_wifi(local, iface, hint, url))
                    try:
                        await asyncio.wait((resume, peer), return_when=asyncio.FIRST_COMPLETED)
                        if not peer.done():
                            await resume
                            await asyncio.wait((peer,), timeout=6)
                    except (OSError, RuntimeError) as error:
                        detail = str(error) or type(error).__name__
                        protocol_log("WIFI", f"RECONNECT запуск RTMP по Wi-Fi · {detail}")
                    finally:
                        resume.cancel()
                        await asyncio.gather(resume, return_exceptions=True)
            if not peer.done():
                await self.start_ble(ssid, password, url, peer)
            host = await asyncio.wait_for(peer, 20)
            async with camera_link(local, iface, host) as link:
                if self.identity is None or await camera_identity(link) != self.identity:
                    raise ConnectionError("RTMP-подключение от другой камеры.")
                self.published_url = url
                self.reconfigure = False
                print(f"Native RTMP on {iface}, verified camera {host}.", flush=True)
                yield link, fd


if __name__ == "__main__":
    try:
        with contextlib.suppress(KeyboardInterrupt, asyncio.CancelledError):
            asyncio.run(main())
    except Exception as error:
        print(f"Pocket webcam: {str(error) or type(error).__name__}", file=sys.stderr)
        sys.exit(1)
