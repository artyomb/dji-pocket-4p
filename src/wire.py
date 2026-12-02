"""Osmo Pocket 4 Pro wire formats, adapted from OpenCineDJI (Apache-2.0)."""
import functools
import operator
import re
import struct


def crc(data, initial, polynomial):
    value = initial
    for byte in data:
        value ^= byte
        for _ in range(8):
            value = (value >> 1) ^ (polynomial if value & 1 else 0)
    return value


def frame(receiver, seq, group, cmd, payload=b"", flags=0x40):
    head = struct.pack("<BH", 0x55, 0x400 | (13 + len(payload)))
    body = head + struct.pack("<BBBHBBB", crc(head, 0x77, 0x8c), 2, receiver,
                              seq, flags, group, cmd) + payload
    return body + struct.pack("<H", crc(body, 0x3692, 0x8408))


def frames(buf, *, datagram=False):
    """Consume CRC-checked DUML frames, retaining partial frames only for GATT."""
    while len(buf) >= 4:
        start = buf.find(b"\x55")
        if start < 0:
            buf.clear()
            return
        if start:
            del buf[:start]
            continue
        size = int.from_bytes(buf[1:3], "little") & 1023
        if buf[2] >> 2 != 1 or size < 13 or buf[3] != crc(buf[:3], 0x77, 0x8c):
            del buf[0]
            continue
        if len(buf) < size:
            if datagram:
                del buf[0]
                continue
            break
        raw = bytes(buf[:size])
        if int.from_bytes(raw[-2:], "little") != crc(raw[:-2], 0x3692, 0x8408):
            del buf[0]
            continue
        del buf[:size]
        yield raw


def packed(value):
    return bytes([len(value)]) + value


def pairing_frame(identity):
    return frame(7, 0x8092, 7, 0x45, packed(identity) + packed(b"osmo"))


def packet(kind, session, seq, body):
    head = struct.pack("<HHHB", 0x8000 | (len(body) + 8), session, seq, kind)
    return head + bytes([functools.reduce(operator.xor, head)]) + body


def u16(data, offset):
    return struct.unpack_from("<H", data, offset)[0]


class Pictures:
    """Reassemble HEVC and hold dependent pictures until their references are intact."""
    nal_start = re.compile(b"\x00\x00\x01(.)", re.DOTALL)

    def __init__(self):
        self.size = 0
        self.data = bytearray()
        self.previous = None
        self.waiting_for_keyframe = True
        self.parameter_sets = set()
        self.losses = 0

    def lose_sync(self):
        if not self.waiting_for_keyframe:
            self.losses += 1
        self.waiting_for_keyframe = True
        self.size = 0
        self.data.clear()

    def decodable(self, unit):
        if not self.waiting_for_keyframe:
            return True
        types = [(match[1][0] >> 1) & 63 for match in self.nal_start.finditer(unit)]
        config = {kind for kind in types if kind in (32, 33, 34)}
        self.parameter_sets.update(config)
        first_slice = next((kind for kind in types if kind <= 31), None)
        if first_slice is None:
            # The Pocket can send VPS/SPS/PPS as a separate unit before the IDR.
            return bool(config)
        if len(self.parameter_sets) == 3 and 16 <= first_slice <= 21:
            self.waiting_for_keyframe = False
            return True
        return False

    def push(self, seq, body):
        if self.previous is not None:
            delta = (seq - self.previous) & 65535
            if delta == 0 or delta >= 32768:
                return  # Duplicate or late fragment.
            if delta != 8:
                self.lose_sync()
        self.previous = seq
        if body.startswith(b"\0\0\1\xff") and len(body) >= 16:
            if self.size:
                self.lose_sync()
            self.size = struct.unpack_from("<I", body, 4)[0]
            self.data.clear()
            if not 0 < self.size <= 4 * 1024 * 1024:
                self.lose_sync()
                return
            body = body[16:]
        if not self.size:
            return
        self.data.extend(body)
        if len(self.data) > self.size:
            self.lose_sync()
        elif len(self.data) == self.size:
            self.size = 0
            unit = bytes(self.data)
            if self.decodable(unit):
                return unit
