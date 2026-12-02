"""Local terminal control of the existing Pocket Wi-Fi session."""
import asyncio
import contextlib
import json
import math
import os
import socket
import struct
import time

from protocol_log import protocol_log
from wire import frames, u16


# Linux abstract sockets disappear when the owning service exits.
CONTROL_SOCKET = f"\0dji-pocket-webcam-{os.getuid()}"
DIRECTIONS = {"up": (1, 0), "down": (-1, 0), "left": (0, -1), "right": (0, 1)}
DIRECTION_LABELS = {"up": "вверх", "down": "вниз", "left": "влево", "right": "вправо"}
TRACKING_LABELS = {"locked": "цель захвачена", "idle": "нет захваченной цели", None: "нет данных"}
RESOLUTIONS = {
    0x0a: (1920, 1080), 0x0c: (1920, 1440), 0x10: (3840, 2160),
    0x2d: (2688, 1512), 0x42: (1080, 1920), 0x43: (1512, 2688),
    0x5f: (2688, 2016), 0x67: (3840, 2880), 0x69: (1080, 1080),
    0x6a: (2160, 2160), 0x6b: (3072, 3072), 0x6c: (1728, 3072),
}
FPS = {1: 24, 2: 25, 3: 30, 4: 48, 5: 50, 6: 60, 7: 120, 8: 240,
       10: 100, 11: 96, 19: 200, 29: 15}


def same_user(sock):
    creds = sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
    return struct.unpack("3i", creds)[1] == os.getuid()


def format_name(size, fps):
    return f"{size} · {fps} кадр/с" if fps else size


def tracking_box(values):
    if values == ["center"]:
        return .5, .5, .30, .30
    try:
        x, y, w, h = map(float, values)
    except ValueError:
        raise ValueError("Укажите track center, track off или track X Y W H.") from None
    if not (.05 <= w <= 1 and .05 <= h <= 1 and w/2 <= x <= 1-w/2 and h/2 <= y <= 1-h/2):
        raise ValueError("Рамка должна помещаться в кадре: координаты 0–1, ширина и высота от 0.05.")
    return x, y, w, h


class CameraControl:
    def __init__(self, link, preview, *, modes=None, incoming=None):
        self.link = link
        self.preview = preview
        self.modes = modes
        self.incoming = incoming
        self.state = dict(battery=None, recording_format=None, zoom=None, pan=None, tilt=None, tracking=None)
        self.tracking_seq = None
        self.tracking_seen = None
        self.tracking_id = 1
        self.tracking_lock = asyncio.Lock()
        self.pending = {}
        self.direction = None
        self.until = self.next_stick = 0

    def observe(self, data):
        if len(data) == 34 and data[6] == 1:
            return  # Transport window without a DUML payload.
        for raw in frames(bytearray(data[8:]), datagram=True):
            group, cmd = raw[9:11]
            p = raw[11:-2]
            seq = u16(raw, 6)
            pending = self.pending.get((seq, raw[4], group, cmd))
            if pending and raw[5] == 2 and raw[8] & 0x80 and not pending.done():
                pending.set_result(p)
            if ((group, cmd) == (2, 0xa5) and raw[4:6] == b"\x01\x02" and raw[8] & 0x80
                    and seq == self.tracking_seq):
                if p[:4] in (bytes(4), b"\0\1\0\0"):
                    tracking = "locked" if p[1] else "idle"
                    self.tracking_seen = time.monotonic()
                else:
                    tracking = None
                if self.state["tracking"] != tracking:
                    protocol_log("WIFI", f"RX 02/A5 #{seq:04X} трекинг · {TRACKING_LABELS[tracking]}")
                self.state["tracking"] = tracking
            elif (group, cmd) == (0x0d, 2) and len(p) >= 21 and p[20] <= 100:
                self.state["battery"] = p[20]
            elif (group, cmd) == (4, 5) and len(p) in (49, 50):
                self.state["pan"] = struct.unpack_from("<h", p, 4)[0] / 10
                self.state["tilt"] = -struct.unpack_from("<h", p, 20)[0] / 10
            elif (group, cmd) == (0, 0x99):
                self.subscription(p)

    def subscription(self, p):
        if len(p) < 24 or p[:2] != b"\x02\x06":
            return
        end = 15 + u16(p, 13)
        if end + 8 > len(p):
            return
        size = u16(p, end + 6)
        value = p[end + 8:end + 8 + size]
        if len(value) != size:
            return
        name = p[15:end]
        if name == b"cam_lens_state" and size >= 16:
            lens = u16(value, 14)
            if 100 <= lens <= 4200:
                self.state["zoom"] = round(max(1, lens / 217), 3)
        elif name == b"cam_video_param_v2" and size >= 2:
            dims = RESOLUTIONS.get(value[0])
            label = f"{dims[0]}×{dims[1]}" if dims else f"Формат 0x{value[0]:02X}"
            self.state["recording_format"] = format_name(label, FPS.get(value[1]))

    def send_operation(self, receiver, group, cmd, payload, action, *, flags=0x40):
        try:
            seq = self.link.command(receiver, group, cmd, payload, flags=flags)
        except OSError as exc:
            protocol_log("WIFI", f"ERROR {group:02X}/{cmd:02X} {action or 'подвес'} · {exc}")
            raise
        if action:
            protocol_log("WIFI", f"TX {group:02X}/{cmd:02X} #{seq:04X} {action}")
        return seq

    def stick(self, axes, action=None):
        tilt, pan = axes
        payload = struct.pack("<H2xH4s", 1024 + tilt * 285, 1024 + pan * 285, b"\0\x80\x22\0")
        self.send_operation(4, 4, 1, payload, action, flags=0)

    def stop(self, reason="команда"):
        if self.direction:
            self.direction = None
            self.stick((0, 0), f"подвес стоп · {reason}")

    def tick(self, now, action=None):
        if self.direction and now >= self.until:
            self.stop("конец нажатия")
        elif self.direction and now >= self.next_stick:
            self.stick(DIRECTIONS[self.direction], action)
            self.next_stick = now + .04

    def poll_tracking(self, now):
        if self.tracking_seen is not None and now - self.tracking_seen > 3 and self.state["tracking"] is not None:
            protocol_log("WIFI", "STATE трекинг · нет свежих данных")
            self.state["tracking"] = None
        self.tracking_seq = self.link.command(1, 2, 0xa5, b"\0")

    async def set_tracking(self, values):
        async with self.tracking_lock:
            if values == ["off"]:
                payload = bytes(21)
                action = "трекинг выключить"
            else:
                box = tracking_box(values)
                payload = struct.pack("<3sH4f", b"\1\0\0", self.tracking_id, *box)
                coords = " ".join(f"{n:g}" for n in box)
                action = f"трекинг выбрать цель {self.tracking_id} · рамка {coords}"
                self.tracking_id = self.tracking_id % 65535 + 1
            await self.acknowledged(1, 2, 0xa6, payload, action)
            # A successful SET accepts the selection. Only a fresh camera
            # report can establish whether it actually locked onto the subject.
            self.tracking_seen = None
            self.state["tracking"] = None
            self.poll_tracking(time.monotonic())

    async def acknowledged(self, receiver, group, cmd, payload, action):
        seq = self.send_operation(receiver, group, cmd, payload, action)
        operation = f"{group:02X}/{cmd:02X} #{seq:04X} {action}"
        key = (seq, receiver, group, cmd)
        future = asyncio.get_running_loop().create_future()
        self.pending[key] = future
        try:
            answer = await asyncio.wait_for(future, 1)
        except TimeoutError:
            protocol_log("WIFI", f"TIMEOUT {operation} · нет ответа")
            raise ValueError("Камера пока не подтвердила команду.") from None
        finally:
            self.pending.pop(key, None)
        if not answer or answer[0] != 0:
            code = answer[:1].hex() or "—"
            protocol_log("WIFI", f"RX {operation} · отклонено (код {code})")
            raise ValueError(f"Камера отклонила команду (код {code}).")
        protocol_log("WIFI", f"RX {operation} · принято")

    async def execute(self, cmd):
        if cmd == "status":
            return
        if cmd.startswith(("source ", "output ")):
            self.modes.select(*cmd.split(maxsplit=1))
            return
        if cmd in DIRECTIONS:
            now = time.monotonic()
            action = None
            if self.direction != cmd:
                self.next_stick = 0
                action = f"подвес {DIRECTION_LABELS[cmd]}"
            self.direction, self.until = cmd, now + .18
            self.tick(now, action)
        elif cmd == "stop":
            self.stop()
        elif cmd == "center":
            self.stop()
            await self.acknowledged(4, 4, 0x4c, b"\xfe\x08", "центрировать подвес")
        elif cmd.startswith("track "):
            await self.set_tracking(cmd.split()[1:])
        elif cmd in ("zoom-in", "zoom-out") or cmd.startswith("zoom "):
            if cmd.startswith("zoom "):
                try:
                    zoom = float(cmd.split(maxsplit=1)[1])
                except ValueError:
                    raise ValueError("Укажите зум от 1 до 18.") from None
            else:
                current = self.state["zoom"]
                if current is None:
                    raise ValueError("Ожидание данных объектива.")
                step = .25 if cmd == "zoom-in" else -.25
                zoom = min(18, max(1, current + step))
            if not math.isfinite(zoom) or not 1 <= zoom <= 18:
                raise ValueError("Диапазон зума 1–18×.")
            await self.acknowledged(1, 2, 0xb8, b"\x0a\x4e" + struct.pack("<H", round(zoom * 217)),
                                    f"зум {zoom:g}×")
        else:
            raise ValueError("Неизвестная команда.")

    async def client(self, reader, writer):
        try:
            if not same_user(writer.get_extra_info("socket")):
                return
            cmd = (await asyncio.wait_for(reader.readline(), 2)).decode().strip()
            error = None
            try:
                await self.execute(cmd)
            except ValueError as exc:
                error = str(exc)
            reply = dict(self.state, preview=self.preview(), incoming=self.incoming(), error=error,
                         source=self.modes.current[0], output=self.modes.current[1],
                         ready=self.modes.ready, notice=self.modes.notice)
            writer.write(json.dumps(reply).encode() + b"\n")
            await writer.drain()
        except (OSError, ValueError, TimeoutError):
            pass
        finally:
            writer.close()


@contextlib.asynccontextmanager
async def control_server(control):
    server = await asyncio.start_unix_server(control.client, CONTROL_SOCKET, limit=128)
    try:
        async with server:
            yield
    finally:
        control.stop("завершение сеанса")
