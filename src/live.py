"""Receive the Pocket 4 Pro HEVC preview on its negotiated UDP endpoint."""
import asyncio
import contextlib
import random
import socket
import struct
import time

import gi
gi.require_version("Gst", "1.0")
from gi.repository import Gst

from camera_wifi import bind_wifi, preview_hosts
from control import CameraControl, control_server, format_name
from pairing import local_identity
from video_modes import output_format
from wire import Pictures, frame, frames, packet, pairing_frame, u16


class NativeFormatMismatch(RuntimeError):
    """The camera kept its previous encoder preset after the start command."""


@contextlib.contextmanager
def webcam_output(device):
    Gst.init(None)
    pipeline = Gst.parse_launch(
        'appsrc name=frames is-live=true format=time block=false max-buffers=2 leaky-type=downstream '
        '! imagefreeze is-live=true allow-replace=true ! capsfilter name=outputformat '
        '! v4l2sink name=webcam sync=false')
    sink = pipeline.get_by_name("webcam")
    sink.set_property("device", device)
    source = pipeline.get_by_name("frames")
    output_format_filter = pipeline.get_by_name("outputformat")
    previous_caps = None

    def submit(decoded):
        nonlocal previous_caps
        sample = decoded.emit("pull-sample")
        if sample is None:
            return Gst.FlowReturn.EOS
        caps = sample.get_caps()
        if previous_caps is None or not previous_caps.is_equal(caps):
            output_format_filter.set_property("caps", caps)
            previous_caps = caps
        return source.emit("push-sample", sample)

    try:
        pipeline.set_state(Gst.State.PLAYING)
        yield sink, pipeline.get_bus(), submit
    finally:
        pipeline.set_state(Gst.State.NULL)


@contextlib.contextmanager
def decoder(webcam, output="auto", fd=None):
    sink, output_bus, submit = webcam
    if fd is None:
        source_spec = ('appsrc name=stream is-live=true do-timestamp=true format=time '
                       'block=false max-buffers=30 max-bytes=0 '
                       'caps="video/x-h265,stream-format=byte-stream,alignment=au"')
    else:
        source_spec = 'fdsrc is-live=true name=stream ! matroskademux'
    convert = 'videoconvert ! video/x-raw,format=YUY2'
    fixed = output_format(output)
    held_caps = sink.get_static_pad("sink").get_current_caps()
    if fixed:
        w, h, fps = fixed
        convert = (f'videoconvert ! videoscale ! videorate skip-to-first=true '
                   f'! video/x-raw,format=YUY2,width={w},height={h},framerate={fps}/1,pixel-aspect-ratio=1/1')
    elif held_caps is not None:
        # A reader may still be capturing the held frame during a Wi-Fi handover.
        convert = 'videoconvert ! videoscale ! videorate skip-to-first=true ! capsfilter name=heldformat'
    pipeline = Gst.parse_launch(source_spec + ' ! h265parse ! avdec_h265 name=decoder '
        'output-corrupt=false discard-corrupted-frames=true '
        '! queue max-size-buffers=2 max-size-bytes=0 max-size-time=0 leaky=downstream ! '
        + convert + ' ! appsink name=decodedframes sync=false emit-signals=true max-buffers=2 drop=true')
    decoded_frames = pipeline.get_by_name("decodedframes")
    if not fixed and held_caps is not None:
        pipeline.get_by_name("heldformat").set_property("caps", held_caps)
    decoded_frames.connect("new-sample", submit)
    source = pipeline.get_by_name("stream")
    if fd is not None:
        source.set_property("fd", fd)
    decoded = pipeline.get_by_name("decoder").get_static_pad("src")
    bus = pipeline.get_bus()
    initial_output = int(sink.get_property("stats").get_value("rendered"))

    def check():
        error = output_bus.pop_filtered(Gst.MessageType.ERROR) or bus.pop_filtered(Gst.MessageType.ERROR)
        if error:
            raise RuntimeError(f"GStreamer: {error.parse_error()[0].message}")
        frames = int(decoded_frames.get_property("stats").get_value("rendered"))
        return min(frames, int(sink.get_property("stats").get_value("rendered")) - initial_output)

    def caps_format(pad):
        caps = pad.get_current_caps()
        if not caps:
            return None
        fmt = caps.get_structure(0)
        ok, num, den = fmt.get_fraction("framerate")
        return format_name(f"{fmt.get_value('width')}×{fmt.get_value('height')}",
                           f"{num / den:g}" if ok and den else None)

    def push(data):
        if source.get_property("current-level-buffers") >= 30:
            return False
        buf = Gst.Buffer.new_allocate(None, len(data), None)
        buf.fill(0, data)
        if source.emit("push-buffer", buf) != Gst.FlowReturn.OK:
            raise RuntimeError("The webcam stopped accepting video.")
        return True

    try:
        pipeline.set_state(Gst.State.PLAYING)
        check()
        yield push, check, lambda: caps_format(sink.get_static_pad("sink")), lambda: caps_format(decoded)
    finally:
        pipeline.set_state(Gst.State.NULL)


class Datalink:
    def __init__(self, sock):
        self.sock = sock
        self.session = random.randrange(0x1000, 0xffff)
        self.base = random.randrange(0x1000, 0xf000, 8)
        self.seq = 0
        self.inner = 0xa000
        self.counter = 0
        self.window = [0, self.base, self.base]
        self.seen_video = self.seen_reliable = False

    def send(self, kind, seq, body):
        self.sock.send(packet(kind, self.session, seq, body))

    def command(self, receiver, group, cmd, payload, flags=0x40):
        self.counter = (self.counter + 1) & 255
        routing = struct.pack("<HHIBBBB", (self.seq-8) & 65535, self.seq, 0, self.counter, 1, 0, 0)
        sent = self.inner
        self.send(5, self.seq, routing + frame(receiver, sent, group, cmd, payload, flags))
        self.inner = (self.inner + 1) & 65535
        self.seq = (self.seq + 8) & 65535
        return sent

    def ack(self):
        self.send(4, 0, b"".join(struct.pack("<HHI", n, n, 0) for n in self.window) + bytes(2))

    def update_window(self, data):
        kind = data[6]
        if kind == 1 and len(data) == 34:
            if not self.seen_video:
                self.window[0] = u16(data, 10)
            self.window[2] = u16(data, 26)
            reliable = u16(data, 18)
        elif kind == 3:
            reliable = u16(data, 4)
        else:
            if kind == 2:
                seq = u16(data, 4)
                if not self.seen_video or ((seq - self.window[0]) & 65535) < 32768:
                    self.window[0] = seq
                self.seen_video = True
            return
        if not self.seen_reliable or ((reliable - self.window[1]) & 65535) < 32768:
            self.window[1] = reliable
        self.seen_reliable = True

    def presence(self):
        self.command(0x28, 0, 0x88, bytes.fromhex("17 00 46 23 7c 41 50 50 00 00 00 00 00 02"))

    def enable(self):
        self.command(1, 2, 0x68, b"\x08")
        self.request_keyframe()

    def request_keyframe(self):
        self.command(8, 9, 0xa8, bytes.fromhex("00 04 02 00 00 00 00 00 00 00"))

    def register(self, *, video=True):
        info = bytearray(62)
        info[1:4], info[41], info[50:52] = b"APP", 2, b"\x02\x08"
        self.command(0x48, 0, 0x81, info, flags=0x80)
        self.ack()
        self.presence()
        self.ack()
        self.command(3, 3, 0xda, b"\x05\xff\xff\xff\xff")
        for idx, key in enumerate((b"cam_status", b"cam_video_param_v2", b"cam_lens_state"), 0x69df):
            subscription = struct.pack("<4sI3xHH", b"\2\2\0\0", idx, len(key)+6, len(key))
            self.command(0x28, 0, 0x99, subscription + key + bytes(4))
        self.ack()
        if video:
            self.enable()

    async def handshake(self):
        hello = struct.pack("<H", self.base) + bytes.fromhex(
            "64006400c005140000640000019001c005140000640014006400c00514000064000101040102")
        loop = asyncio.get_running_loop()
        accepted = False
        initial = None
        for attempt in range(5):
            self.send(0, attempt*8, hello)
            try:
                async with asyncio.timeout(1):
                    while True:
                        data = await loop.sock_recv(self.sock, 65535)
                        if len(data) < 8:
                            continue
                        self.update_window(data)
                        if data[6] == 0:
                            accepted = True
                        elif data[6] == 1 and len(data) == 34 and initial is None:
                            initial = (u16(data, 8) + 8) & 65535
                        if accepted and initial is not None:
                            self.seq = initial
                            self.ack()
                            return
            except TimeoutError:
                pass
        raise RuntimeError("Camera UDP handshake or initial command window timed out.")


@contextlib.asynccontextmanager
async def camera_link(local, iface, host):
    loop = asyncio.get_running_loop()
    with socket.socket(type=socket.SOCK_DGRAM) as sock, socket.socket() as tcp:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 2**20)
        bind_wifi(sock, local, iface)
        bind_wifi(tcp, local, iface)
        sock.connect((host, 9004))
        await asyncio.wait_for(loop.sock_connect(tcp, (host, 7001)), 4)
        await loop.sock_sendall(tcp, pairing_frame(local_identity()))
        await asyncio.sleep(.4)
        link = Datalink(sock)
        await link.handshake()
        yield link


async def wifi_exchange(link, receiver, group, cmd, payload=b""):
    """Exchange one request while the streaming receive loop is not running."""
    seq = link.command(receiver, group, cmd, payload)
    loop = asyncio.get_running_loop()
    async with asyncio.timeout(4):
        while True:
            link.ack()
            try:
                async with asyncio.timeout(.025):
                    data = await loop.sock_recv(link.sock, 65535)
            except TimeoutError:
                continue
            if len(data) < 8:
                continue
            link.update_window(data)
            if data[6] != 3:
                continue
            for raw in frames(bytearray(data[8:]), datagram=True):
                if (raw[4:6] == bytes((receiver, 2)) and u16(raw, 6) == seq
                        and raw[8] & 0x80 and raw[9:11] == bytes((group, cmd))):
                    return raw[11:-2]


async def camera_identity(link):
    return await wifi_exchange(link, 7, 7, 7)


@contextlib.asynccontextmanager
async def preview_link(local, iface, identity, hint):
    failure = None
    for attempt in range(2):
        async for host in preview_hosts(local, iface, identity, hint):
            async with contextlib.AsyncExitStack() as stack:
                try:
                    link = await stack.enter_async_context(camera_link(local, iface, host))
                    if await camera_identity(link) != identity:
                        continue
                except (OSError, RuntimeError) as error:
                    failure = error
                    continue
                print(f"Wi-Fi datalink on {iface}, verified camera {host}.", flush=True)
                yield link
                return
        if attempt == 0:
            await asyncio.sleep(2)
    raise RuntimeError(f"Could not identify the paired Pocket on {local.network}.") from failure


async def stream(webcam, modes, link, native_fd=None):
    with decoder(webcam, modes.current[1], native_fd) as video:
        push, check, preview, incoming = video
        control = CameraControl(link, preview, modes=modes, incoming=incoming)
        control.state["camera_ip"] = link.sock.getpeername()[0]
        async with control_server(control):
            link.register(video=native_fd is None)
            await receive_video(link.sock, link, control, webcam[0].get_property("device"), push, check,
                                native_fd is not None)


async def receive_video(sock, link, control, device, push, check, native=False):
    loop = asyncio.get_running_loop()
    pictures = Pictures()
    print("Camera datalink open. Waiting for the first decoded picture…", flush=True)
    started = last_picture = next_ack = next_check = time.monotonic()
    next_presence = started + 1
    readable = asyncio.Event()
    rendered = 0
    first_picture = matching_since = None
    last_request = started
    next_report = started + 30
    held_format = control.preview()
    while True:
        now = time.monotonic()
        if now >= next_ack:
            link.ack()
            control.tick(now)
            next_ack = now + .025
        if now >= next_presence:
            link.presence()
            control.poll_tracking(now)
            next_presence = now + 1
        if now >= next_check:
            count = check()
            if count > rendered:
                if not control.modes.ready:
                    if first_picture is None:
                        first_picture = now
                    src, dst = control.incoming(), control.preview()
                    preset, output = control.modes.current
                    fixed = output_format(output)
                    expected = format_name(f"{fixed[0]}×{fixed[1]}", fixed[2]) if fixed else (held_format or src)
                    if native and src != format_name("1920×1080", int(preset[-2:])):
                        matching_since = None
                        if now - first_picture > 8:
                            raise NativeFormatMismatch(f"Camera reported {src} for {preset}.")
                    elif expected and dst == expected:
                        if matching_since is None:
                            matching_since = now
                            if control.modes.switch_started is not None:
                                elapsed = now - control.modes.switch_started
                                print(f"First matching {preset} frame on {device} after {elapsed:.2f} s.", flush=True)
                        if now - matching_since >= 1:
                            print(f"Live webcam ready on {device}: {src} → {dst}.", flush=True)
                            control.modes.confirmed()
                    else:
                        matching_since = None
                        if now - first_picture > 8:
                            raise RuntimeError(f"Expected webcam format {expected}, received {dst}.")
                rendered = count
                last_picture = now
            if now - last_picture > 15:
                raise ConnectionError("Нет кадров от камеры 15 секунд.")
            lost_reference = pictures.waiting_for_keyframe and pictures.losses > 0
            if not native and (lost_reference or now - last_picture > 6) and now - last_request >= 4:
                link.request_keyframe()
                last_request = now
            if now >= next_report:
                print(f"Webcam: {rendered} frames rendered, {pictures.losses} reference losses.", flush=True)
                next_report = now + 30
            next_check = now + .25
        try:
            data = sock.recv(65535)
        except BlockingIOError:
            # Time out a readiness notification only. Cancelling sock_recv after
            # its callback has dequeued a datagram can silently lose that packet.
            readable.clear()
            loop.add_reader(sock.fileno(), readable.set)
            try:
                async with asyncio.timeout_at(next_ack):
                    await readable.wait()
            except TimeoutError:
                pass
            finally:
                loop.remove_reader(sock.fileno())
            continue
        if len(data) < 8:
            continue
        link.update_window(data)
        if not native and data[6] == 2 and len(data) > 20:
            unit = pictures.push(u16(data, 4), data[20:])
            if unit and not push(unit):
                pictures.lose_sync()
        elif data[6] != 2:
            control.observe(data)
