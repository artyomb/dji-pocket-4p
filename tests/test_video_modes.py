import json
import os
import struct
import tempfile
import unittest
from unittest.mock import patch

from publisher import encoder_config
from video_modes import DEFAULT, VideoModes, output_format


class VideoModeTests(unittest.TestCase):
    def test_publisher_changes_frame_rate_in_the_camera_preset(self):
        url = "rtmp://192.0.2.10:5000/live/test"
        for fps, code in ((25, 2), (30, 3)):
            packet = encoder_config(url, fps)
            self.assertEqual(packet[0], 1)
            self.assertEqual(struct.unpack_from("<H", packet, 1)[0], len(packet) - 3)
            self.assertEqual(packet[3:12], bytes([10, 112, 23, 2, 1, code, 0, 0, 0]))
            self.assertEqual(struct.unpack_from("<H", packet, 12)[0], len(packet) - 14)
            config = json.loads(packet[14:])
            self.assertEqual(config["rtmpAddress"], url)
            self.assertEqual(config["codec"], "HEVC")
            self.assertTrue(config["EnhancedRTMP"])

    def test_only_confirmed_selections_survive_restart(self):
        with tempfile.TemporaryDirectory() as root, patch.dict(os.environ, XDG_CONFIG_HOME=root):
            modes = VideoModes()
            modes.select("source", "1080p30")
            self.assertTrue(modes.change.is_set())
            modes.current = modes.requested
            self.assertEqual(VideoModes().current, DEFAULT)
            modes.confirmed()
            self.assertEqual(VideoModes().current, ("1080p30", "auto"))
            modes.change.clear()
            modes.select("output", "1280x720@15")
            self.assertEqual(modes.requested, ("1080p30", "1280x720@15"))
            self.assertEqual(VideoModes().current, ("1080p30", "auto"))

    def test_output_format(self):
        self.assertIsNone(output_format("auto"))
        self.assertEqual(output_format("1280x720@15"), (1280, 720, 15))
        for invalid in ("1920x1080", "1280x720@-1", "unknown@25", "854x480@"):
            with self.assertRaises(ValueError):
                output_format(invalid)
