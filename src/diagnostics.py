"""Bluetooth DUML trace and the Wi-Fi settings for the current camera session."""
import asyncio
import contextlib
import json

from control import CONTROL_SOCKET, same_user
from protocol_log import protocol_log
from wire import u16


DIAG_SOCKET = CONTROL_SOCKET + "-wifi"
COMMANDS = {
    (0, 0x2b): "сеанс", (7, 0x45): "сопряжение", (7, 0x46): "подтверждение сопряжения",
    (7, 7): "имя камеры", (7, 0x39): "роль Wi-Fi", (7, 0x48): "смена роли Wi-Fi",
    (7, 0x47): "подключение Wi-Fi", (2, 0xe1): "режим съёмки",
    (8, 0x78): "настройки RTMP", (2, 0x8e): "управление трансляцией",
}


def display_text(data):
    value = data.decode("utf-8", errors="backslashreplace")
    return "".join(c if c.isprintable() else ascii(c)[1:-1] for c in value)


def ble_log(message):
    protocol_log("BLE", message)


class Diagnostics:
    def __init__(self):
        self.on_reconnect = None
        self.prepare(None)

    def prepare(self, profile):
        self.fields = {"profile": profile, "stage": "ожидание настроек"}
        self.password = None
        self.join_seq = None

    def network(self, ssid, password, local, iface):
        self.fields.update(ssid=display_text(ssid), iface=iface, local=str(local), stage="подготовлены")
        self.password = password

    def snapshot(self, reveal=False):
        data = dict(self.fields, supports_reconnect=True)
        if self.password is not None:
            data["password"] = display_text(self.password) if reveal else "••••••••"
        return data

    def frame(self, direction, raw):
        group, cmd = key = tuple(raw[9:11])
        if direction == "RX" and not raw[8] & 0x80 and key not in COMMANDS:
            return  # Unsolicited telemetry is independent of the command exchange.
        seq = u16(raw, 6)
        payload = raw[11:-2]
        tx = direction == "TX"
        # Only known, fixed-format fields may be printed. Unknown payloads,
        # pairing tokens, the PSK and the RTMP publisher key stay out of logs.
        details = f"{len(payload)} B"
        if key == (7, 0x47) and tx:
            if payload and len(payload) > 1 + payload[0]:
                end = 1 + payload[0]
                if end + 1 + payload[end] == len(payload):
                    name = display_text(payload[1:end])
                    self.fields.update(ssid=name, stage="отправлены")
                    self.password = payload[end+1:]
                    self.join_seq = seq
                    details = f"SSID={json.dumps(name, ensure_ascii=False)} пароль=••••••••"
        elif not tx and raw[8] & 0x80 and key in COMMANDS and 0 < len(payload) <= 4:
            details = payload.hex(" ")
            if key == (7, 0x47) and seq == self.join_seq and raw[4:6] == b"\x07\x02":
                ok = payload in (bytes(2), bytes(3))
                self.fields["stage"] = "камера подтвердила" if ok else f"ответ камеры {details}"
                self.join_seq = None
        elif tx and key in ((0, 0x2b), (7, 0x39), (7, 0x48), (2, 0xe1), (2, 0x8e)):
            if 0 < len(payload) <= 6:
                details = payload.hex(" ")
        ble_log(f"{direction} {group:02X}/{cmd:02X} #{seq:04X} {raw[4]:02X}→{raw[5]:02X} "
                f"{COMMANDS.get(key, 'DUML')}  {details}")

    def timeout(self, group, cmd, seq):
        if (group, cmd) == (7, 0x47) and seq == self.join_seq:
            self.fields["stage"] = "камера не ответила"
        ble_log(f"TIMEOUT {group:02X}/{cmd:02X} #{seq:04X}")

    async def client(self, reader, writer):
        try:
            if not same_user(writer.get_extra_info("socket")):
                return
            cmd = await asyncio.wait_for(reader.readline(), 2)
            if cmd == b"reconnect\n":
                message = self.on_reconnect() if self.on_reconnect else "Служба уже устанавливает соединение."
                reply = {"message": message}
            elif cmd in (b"wifi\n", b"wifi-password\n"):
                reply = self.snapshot(reveal=cmd == b"wifi-password\n")
            else:
                return
            writer.write(json.dumps(reply).encode() + b"\n")
            await writer.drain()
        except (OSError, ValueError, TimeoutError):
            pass
        finally:
            writer.close()

    @contextlib.asynccontextmanager
    async def serve(self):
        server = await asyncio.start_unix_server(self.client, DIAG_SOCKET, limit=64)
        async with server:
            yield


diagnostics = Diagnostics()
