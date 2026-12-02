import asyncio
import contextlib
import io
import struct
import unittest
from unittest.mock import AsyncMock, Mock, patch

from control import CameraControl, tracking_box
from wire import crc, frame


class ControlTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.link = Mock()
        self.link.command.return_value = 40
        self.controls = CameraControl(self.link, lambda: None)
        self.log = self.enterContext(contextlib.redirect_stdout(io.StringIO()))

    def reply(self, sender, seq, group, cmd, payload):
        raw = bytearray(frame(2, seq, group, cmd, payload, flags=0x80))
        raw[4] = sender
        struct.pack_into("<H", raw, len(raw)-2, crc(raw[:-2], 0x3692, 0x8408))
        self.controls.observe(bytes(20) + raw)

    async def test_stick_stops_once_after_last_repeat(self):
        with patch("control.time.monotonic", side_effect=[10, 10.1]):
            await self.controls.execute("left")
            await self.controls.execute("left")
        self.controls.tick(10.27)
        self.controls.tick(10.29)
        self.controls.tick(11)
        calls = self.link.command.call_args_list
        axes = [struct.unpack_from("<H2xH", call.args[3]) for call in calls]
        self.assertEqual(axes, [(1024, 739)] * 3 + [(1024, 1024)])
        self.assertTrue(all(call.kwargs == {"flags": 0} for call in calls))
        events = self.log.getvalue().splitlines()
        self.assertEqual(len(events), 2)
        self.assertIn("TX 04/01 #0028 подвес влево", events[0])
        self.assertIn("TX 04/01 #0028 подвес стоп", events[1])

    async def test_relative_zoom_requires_lens_readback(self):
        with self.assertRaises(ValueError):
            await self.controls.execute("zoom-in")
        self.link.command.assert_not_called()

    async def test_tracking_commands_wait_for_camera_readback(self):
        self.controls.acknowledged = AsyncMock()
        await self.controls.execute("track 0.6 0.4 0.2 0.3")
        self.controls.acknowledged.assert_awaited_once_with(
            1, 2, 0xa6, struct.pack("<3sH4f", b"\1\0\0", 1, .6, .4, .2, .3),
            "трекинг выбрать цель 1 · рамка 0.6 0.4 0.2 0.3")
        self.assertIsNone(self.controls.state["tracking"])
        self.link.command.assert_called_with(1, 2, 0xa5, b"\0")
        await self.controls.execute("track off")
        self.controls.acknowledged.assert_awaited_with(1, 2, 0xa6, bytes(21), "трекинг выключить")

    async def test_accepted_selection_and_later_lock_are_separate_events(self):
        task = asyncio.create_task(self.controls.execute("track center"))
        await asyncio.sleep(0)
        self.reply(1, 39, 2, 0xa6, bytes(1))
        self.reply(4, 40, 2, 0xa6, b"\x05")
        self.reply(1, 40, 2, 0xa6, bytes(1))
        await task
        self.assertIsNone(self.controls.state["tracking"])
        self.reply(1, 40, 2, 0xa5, b"\0\1\0\0")
        events = self.log.getvalue().splitlines()
        self.assertEqual(len(events), 3)
        self.assertIn("TX 02/A6 #0028", events[0])
        self.assertIn("RX 02/A6 #0028", events[1])
        self.assertIn("принято", events[1])
        self.assertIn("RX 02/A5 #0028 трекинг · цель захвачена", events[2])

    async def test_recenter_rejection_and_timeout_are_logged(self):
        task = asyncio.create_task(self.controls.execute("center"))
        await asyncio.sleep(0)
        self.reply(4, 40, 4, 0x4c, b"\x05")
        with self.assertRaisesRegex(ValueError, "код 05"):
            await task
        with self.assertRaisesRegex(ValueError, "не подтвердила"):
            await self.controls.execute("center")
        log = self.log.getvalue()
        self.assertIn("RX 04/4C #0028 центрировать подвес · отклонено (код 05)", log)
        self.assertIn("TIMEOUT 04/4C #0028 центрировать подвес", log)
        self.assertFalse(self.controls.pending)

    def test_tracking_replies_must_be_current_and_from_the_camera(self):
        def report(seq, payload):
            self.reply(1, seq, 2, 0xa5, payload)

        self.controls.poll_tracking(10)
        report(39, b"\0\1\0\0")
        self.assertIsNone(self.controls.state["tracking"])
        self.controls.observe(bytes(20) + frame(2, 40, 2, 0xa5, bytes(4), flags=0x80))
        self.assertIsNone(self.controls.state["tracking"])
        with patch("control.time.monotonic", return_value=10):
            report(40, b"\0\1\0\0")
            self.assertEqual(self.controls.state["tracking"], "locked")
            report(40, b"\0\1\0\0")
            report(40, bytes(4))
            self.assertEqual(self.controls.state["tracking"], "idle")
        self.controls.poll_tracking(14)
        self.controls.poll_tracking(15)
        self.assertIsNone(self.controls.state["tracking"])
        events = self.log.getvalue().splitlines()
        self.assertEqual(len(events), 3)
        self.assertIn("цель захвачена", events[0])
        self.assertIn("нет захваченной цели", events[1])
        self.assertIn("нет свежих данных", events[2])

    def test_target_box_stays_inside_the_frame(self):
        self.assertEqual(tracking_box(["center"]), (.5, .5, .3, .3))
        for values in ("0.1 0.5 0.4 0.3", "nan 0.5 0.3 0.3", "0.5 0.5 0 0", "0.5 0.5"):
            with self.assertRaises(ValueError):
                tracking_box(values.split())

    def test_receives_wrapped_status_and_ignores_truncated_value(self):
        def push(name, value, size):
            return (struct.pack("<4sI3xHH", b"\x02\x06\0\0", 1, len(name)+len(value)+10, len(name))
                    + name + bytes(6) + struct.pack("<H", size) + value)
        payload = push(b"cam_video_param_v2", b"\x10\x02", 2)
        telemetry = frame(2, 8, 0, 0x99, payload)
        battery = frame(2, 16, 0x0d, 2, bytes(20) + b"\x00")
        self.controls.observe(bytes(20) + telemetry + battery)
        self.assertEqual(self.controls.state["recording_format"], "3840×2160 · 25 кадр/с")
        self.assertEqual(self.controls.state["battery"], 0)
        self.controls.subscription(push(b"cam_video_param_v2", b"\x0a", 2))
        self.assertEqual(self.controls.state["recording_format"], "3840×2160 · 25 кадр/с")
