import asyncio
import contextlib
import errno
import ipaddress
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from pocket_webcam import LivePublisher, run_source


class ReconnectTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.args = SimpleNamespace(network="test-network", interface="wlan0", camera_ip=None)
        self.modes = SimpleNamespace(current=("preview", "auto"), ready=False)
        self.bluetooth = AsyncMock()
        self.network = (b"test-network", b"test", ipaddress.IPv4Interface("192.0.2.10/24"), "wlan0")
        self.wlan = self.enterContext(patch("pocket_webcam.wlan", return_value=self.network))
        self.join = self.enterContext(patch("pocket_webcam.join_for_preview", new=AsyncMock(return_value=b"Pocket")))
        self.sleep = self.enterContext(patch("pocket_webcam.asyncio.sleep", new=AsyncMock()))
        self.enterContext(patch("pocket_webcam.protocol_log"))
        self.output = self.enterContext(patch("pocket_webcam.webcam_output",
                                              side_effect=lambda device: contextlib.nullcontext(device)))

    async def test_preview_roam_rebinds_and_rediscovers_without_bluetooth(self):
        new_local = ipaddress.IPv4Interface("192.0.2.11/24")
        self.wlan.side_effect = [self.network, ConnectionError("roaming"),
                                 (b"other", b"test", new_local, "wlan0"),
                                 (b"test-network", b"test", new_local, "wlan0")]
        link = Mock()
        closed = []

        @contextlib.asynccontextmanager
        async def preview(local, iface, identity, hint):
            self.assertEqual((iface, identity, hint), ("wlan0", b"Pocket", None))
            link.sock.getpeername.return_value = ("192.0.2.20" if not closed else "192.0.2.21", 9004)
            try:
                yield link
            finally:
                closed.append(local)

        async def stream(device, modes, link, native_fd):
            self.assertFalse(modes.ready)
            self.assertIsNone(native_fd)
            modes.ready = True
            if not closed:
                raise ConnectionError("no frames")
            self.assertEqual(link.sock.getpeername()[0], "192.0.2.21")

        with patch("pocket_webcam.preview_link", preview), patch("pocket_webcam.stream", stream):
            await run_source(self.args, "webcam", self.modes, self.bluetooth)
        self.assertEqual(closed, [self.network[2], new_local])
        self.bluetooth.connect.assert_awaited_once()
        self.join.assert_awaited_once()
        self.output.assert_called_once_with("webcam")
        self.assertEqual([x.args[0] for x in self.sleep.await_args_list], [1, 2, 4])
        self.wlan.assert_called_with("test-network", "wlan0", activate=False)

    async def test_live_reopens_publisher_in_selected_mode(self):
        self.modes.current = ("1080p30", "1280x720@25")
        attempts = []

        @contextlib.asynccontextmanager
        async def live(*args):
            attempts.append(self.modes.current)
            link = Mock()
            link.sock.getpeername.return_value = ("192.0.2.20", 9004)
            yield link, 42

        async def stream(device, modes, link, native_fd):
            self.assertEqual(native_fd, 42)
            modes.ready = True
            if len(attempts) == 1:
                raise OSError(errno.ENETUNREACH, "Wi-Fi disconnected")

        with patch.object(LivePublisher, "connect", live), patch("pocket_webcam.stream", stream):
            await run_source(self.args, "webcam", self.modes, self.bluetooth)
        self.assertEqual(attempts, [self.modes.current] * 2)

    async def test_local_output_error_is_reported(self):
        @contextlib.asynccontextmanager
        async def preview(*args):
            yield Mock()

        self.modes.ready = True
        with (patch("pocket_webcam.preview_link", preview),
              patch("pocket_webcam.stream", new=AsyncMock(side_effect=PermissionError("webcam")))):
            with self.assertRaises(PermissionError):
                await run_source(self.args, "webcam", self.modes, self.bluetooth)
        self.sleep.assert_not_awaited()

    async def test_rtmp_peer_on_new_ip_reuses_listener_without_bluetooth(self):
        publisher = LivePublisher(self.bluetooth, SimpleNamespace(current=("1080p25", "auto")))
        publisher.identity = b"paired-pocket"
        listener = Mock()
        listener.getsockname.return_value = ("192.0.2.10", 51000)
        publisher.published_url = f"rtmp://192.0.2.10:51000/live/{publisher.key}"
        hosts = iter(("192.0.2.20", "192.0.2.21"))
        @contextlib.asynccontextmanager
        async def receive(actual_listener, key):
            self.assertIs(actual_listener, listener)
            self.assertEqual(key, publisher.key)
            peer = asyncio.get_running_loop().create_future()
            peer.set_result(next(hosts))
            yield 42, peer
        @contextlib.asynccontextmanager
        async def connect(local, iface, host):
            yield host
        with (patch("pocket_webcam.rtmp_listener", return_value=contextlib.nullcontext(listener)) as listen,
              patch("pocket_webcam.receiver", receive), patch("pocket_webcam.camera_link", connect),
              patch("pocket_webcam.camera_identity", new=AsyncMock(return_value=publisher.identity))):
            for expected in ("192.0.2.20", "192.0.2.21"):
                async with publisher.connect(*self.network, None) as selected:
                    self.assertEqual(selected, (expected, 42))
            await publisher.close()
        listen.assert_called_once()
        self.bluetooth.connect.assert_not_awaited()

    async def test_wifi_return_during_bluetooth_scan_wins(self):
        publisher = LivePublisher(self.bluetooth, SimpleNamespace(current=("1080p25", "auto")))
        publisher.identity = b"paired-pocket"
        peer = asyncio.get_running_loop().create_future()
        cancelled = asyncio.Event()
        async def offline():
            peer.set_result("192.0.2.21")
            try:
                await asyncio.Future()
            finally:
                cancelled.set()
        self.bluetooth.connect.side_effect = offline
        await asyncio.wait_for(publisher.start_ble(b"test-network", b"test", "unused", peer), 1)
        self.assertTrue(cancelled.is_set())
