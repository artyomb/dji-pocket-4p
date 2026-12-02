import contextlib
import ipaddress
import unittest
from unittest.mock import AsyncMock, patch
from types import SimpleNamespace

from camera_wifi import join_for_preview, preview_hosts
from live import preview_link
from pairing import CameraBluetooth
from wire import packed


class StationTests(unittest.IsolatedAsyncioTestCase):
    async def test_video_before_station_role_and_join(self):
        identity = b"\0" + packed(b"OsmoPocket4P-1234")
        # A Pocket coming out of livestream mode can return a nonzero Video
        # reply. The service still checks the station role and the LAN body.
        replies = [identity, b"\xda", b"\0\x08", b"\0\0", b"\0\1", b"\1\xff", bytes(3)]
        exchange = AsyncMock(side_effect=replies)

        with patch("camera_wifi.asyncio.sleep", new=AsyncMock()) as sleep:
            actual = await join_for_preview(exchange, b"ssid", b"test")
        self.assertEqual(actual, identity)
        sleep.assert_awaited_once_with(1)
        calls = [call.args for call in exchange.await_args_list]
        self.assertEqual(calls, [
            (7, 7, 7), (8, 2, 0xe1, b"\1"), (7, 7, 0x39, b"\0"),
            (7, 7, 0x48, b"\1"), (7, 7, 0x39, b"\0"),
            (7, 7, 0x47, packed(b"ssid") + packed(b"test")),
            (7, 7, 0x47, packed(b"ssid") + packed(b"test")),
        ])

    async def test_warm_ble_reuse_and_recovery(self):
        first, second = AsyncMock(), AsyncMock()
        available = iter((first, second))
        closed = []

        @contextlib.asynccontextmanager
        async def paired(target):
            connection = next(available)
            try:
                yield connection
            finally:
                closed.append(connection)

        device = SimpleNamespace(address="00:11:22:33:44:55")
        with (patch("pairing.paired_link", paired),
              patch("pairing.find_camera", new=AsyncMock(return_value=device)) as scan,
              patch("pairing.BleakScanner.find_device_by_address", new=AsyncMock(return_value=device)) as lookup):
            bluetooth = CameraBluetooth("Pocket")
            self.assertIs(await bluetooth.connect(), first)
            self.assertIs(await bluetooth.connect(), first)
            self.assertFalse(closed)
            first.side_effect = TimeoutError
            self.assertIs(await bluetooth.connect(), second)
            self.assertEqual(closed, [first])
            await bluetooth.close()
            self.assertEqual(closed, [first, second])
            scan.assert_awaited_once()
            lookup.assert_awaited_once_with(device.address, timeout=2.5)

    async def test_fixed_camera_address_stays_on_selected_network(self):
        local = ipaddress.IPv4Interface("192.0.2.10/24")
        camera = ipaddress.IPv4Address("192.0.2.20")
        self.assertEqual([x async for x in preview_hosts(local, "wlan0", b"", camera)], [str(camera)])
        for invalid in ("192.0.2.10", "192.0.2.255", "198.51.100.20"):
            with self.assertRaises(ValueError):
                await anext(preview_hosts(local, "wlan0", b"", ipaddress.IPv4Address(invalid)))

    async def test_preview_rejoin_checks_identity_before_network_settings(self):
        exchange = AsyncMock(return_value=b"\0" + packed(b"other-pocket"))
        with self.assertRaises(ConnectionError):
            await join_for_preview(exchange, b"test-network", b"test", expected_identity=b"paired-pocket")
        exchange.assert_awaited_once_with(7, 7, 7)

    async def test_preview_uses_only_the_paired_camera_on_a_shared_network(self):
        async def candidates(*args):
            yield "192.0.2.19"
            yield "192.0.2.20"

        closed = []

        @contextlib.asynccontextmanager
        async def connect(local, iface, host):
            try:
                yield host
            finally:
                closed.append(host)

        identity = b"\0" + packed(b"OsmoPocket4P-1234")
        observed = AsyncMock(side_effect=[b"\0" + packed(b"OsmoPocket4P-5678"), identity])
        with (patch("live.preview_hosts", candidates), patch("live.camera_link", connect),
              patch("live.camera_identity", observed)):
            local = ipaddress.IPv4Interface("192.0.2.10/24")
            async with preview_link(local, "wlan0", identity, None) as selected:
                self.assertEqual(selected, "192.0.2.20")
                self.assertEqual(closed, ["192.0.2.19"])
            self.assertEqual(closed, ["192.0.2.19", "192.0.2.20"])
