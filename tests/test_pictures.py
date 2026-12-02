"""Regression cases for losing HEVC references on the Pocket's UDP stream."""
import struct
import unittest

from wire import Pictures


def nal(kind):
    return b"\0\0\1" + bytes((kind << 1, 1, 0x80))


def picture(*types):
    unit = b"".join(nal(kind) for kind in types)
    return b"\0\0\1\xff" + struct.pack("<I8x", len(unit)) + unit


class PictureRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.p = Pictures()
        self.assertIsNone(self.p.push(65504, picture(1)))
        self.assertIsNotNone(self.p.push(65512, picture(32, 33, 34)))
        self.assertIsNotNone(self.p.push(65520, picture(20)))
        self.assertIsNotNone(self.p.push(65528, picture(1)))

    def test_loss_of_entire_picture_holds_dependents(self):
        self.assertIsNone(self.p.push(8, picture(1)))  # Sequence 0 was lost at wrap.
        self.assertIsNone(self.p.push(16, picture(1)))
        self.assertEqual(self.p.losses, 1)
        self.assertEqual(self.p.push(24, picture(16)), nal(16))
        self.assertEqual(self.p.push(32, picture(1)), nal(1))

    def test_lost_fragment_and_late_duplicate(self):
        encoded = picture(1)
        self.assertIsNone(self.p.push(0, encoded[:18]))
        self.assertIsNone(self.p.push(16, encoded[20:]))  # Middle fragment missing.
        self.assertIsNone(self.p.push(8, encoded[18:20]))
        self.assertIsNone(self.p.push(24, picture(1)))
        self.assertIsNotNone(self.p.push(32, picture(20)))
        self.assertIsNone(self.p.push(32, picture(20)))
        self.assertEqual(self.p.losses, 1)
        self.assertIsNotNone(self.p.push(40, picture(1)))

    def test_new_picture_replaces_incomplete_unit(self):
        self.assertIsNone(self.p.push(0, picture(1)[:-1]))
        self.assertIsNone(self.p.push(8, picture(1)))
        self.assertTrue(self.p.waiting_for_keyframe)
        self.assertIsNotNone(self.p.push(16, picture(32, 33, 34)))
        self.assertTrue(self.p.waiting_for_keyframe)
        self.assertIsNotNone(self.p.push(24, picture(21)))
        self.assertFalse(self.p.waiting_for_keyframe)
