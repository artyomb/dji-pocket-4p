import threading
import unittest
from unittest.mock import Mock, patch

from live import Gst, webcam_output


class WebcamOutputTests(unittest.TestCase):
    def test_last_frame_repeats_until_new_camera_frame_arrives(self):
        Gst.init(None)
        parse_launch = Gst.parse_launch
        set_property = Gst.Element.set_property

        def fake_device(spec):
            return parse_launch(spec.replace("v4l2sink name=webcam", "fakesink name=webcam"))

        def configure(element, name, value):
            if name != "device":
                set_property(element, name, value)

        received = []
        held, resumed = threading.Event(), threading.Event()
        def observe(pad, info):
            value = info.get_buffer().extract_dup(0, 1)
            received.append(value)
            if received[-3:] == [b"a"] * 3:
                held.set()
            if value == b"b":
                resumed.set()
            return Gst.PadProbeReturn.OK

        caps = Gst.Caps.from_string("video/x-raw,format=YUY2,width=16,height=16,framerate=25/1")
        def frame(value):
            buffer = Gst.Buffer.new_allocate(None, 512, None)
            buffer.fill(0, value * 512)
            decoded = Mock()
            decoded.emit.return_value = Gst.Sample.new(buffer, caps, None, None)
            return decoded

        with (patch.object(Gst, "parse_launch", fake_device), patch.object(Gst.Element, "set_property", configure),
              webcam_output("test") as (sink, _, submit)):
            sink.get_static_pad("sink").add_probe(Gst.PadProbeType.BUFFER, observe)
            self.assertEqual(submit(frame(b"a")), Gst.FlowReturn.OK)
            self.assertTrue(held.wait(3))
            self.assertEqual(submit(frame(b"b")), Gst.FlowReturn.OK)
            self.assertTrue(resumed.wait(3))
