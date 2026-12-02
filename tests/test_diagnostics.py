import contextlib
import io
import json
import unittest

from diagnostics import Diagnostics, display_text
from wire import frame, packed


class DiagnosticsTests(unittest.TestCase):
    def setUp(self):
        self.diag = Diagnostics()
        self.output = io.StringIO()
        self.enterContext(contextlib.redirect_stdout(self.output))

    def reply(self, seq, payload):
        raw = bytearray(frame(2, seq, 7, 0x47, payload, flags=0x80))
        raw[4] = 7  # Wi-Fi module to app; the GATT decoder has already checked CRC.
        self.diag.frame("RX", raw)

    def test_sent_credentials_and_correlated_response(self):
        password = b"private-test-psk"
        self.diag.prepare("saved-profile")
        self.diag.network(b"test-network", password, "192.0.2.1/24", "wlan0")
        self.assertEqual(self.diag.snapshot()["stage"], "подготовлены")
        self.diag.frame("TX", frame(7, 12, 7, 0x47, packed(b"test-network") + packed(password)))
        self.reply(11, bytes(2))
        self.assertEqual(self.diag.snapshot()["stage"], "отправлены")
        self.diag.timeout(7, 0x47, 11)
        self.assertEqual(self.diag.snapshot()["stage"], "отправлены")
        self.reply(12, bytes(3))
        self.assertEqual(self.diag.snapshot()["stage"], "камера подтвердила")
        self.assertEqual(self.diag.snapshot(reveal=True)["password"], password.decode())
        self.assertNotIn(password.decode(), json.dumps(self.diag.snapshot()))
        log = self.output.getvalue()
        self.assertIn('SSID="test-network"', log)
        self.assertIn("RX 07/47 #000C", log)
        self.assertNotIn(password.decode(), log)
        self.assertNotIn(password.hex(" "), log)
        self.diag.prepare(None)
        self.assertNotIn("password", self.diag.snapshot(reveal=True))

    def test_secrets_and_unknown_payloads_do_not_appear_in_trace(self):
        secret = b"test-only-secret"
        for group, cmd in ((7, 0x45), (8, 0x78), (7, 0xe), (7, 0x47)):
            self.diag.frame("TX", frame(7, 1, group, cmd, secret))
        self.assertNotIn(secret.decode(), self.output.getvalue())
        self.assertNotIn(secret.hex(" "), self.output.getvalue())

    def test_ssid_cannot_write_terminal_control_sequences(self):
        self.assertEqual(display_text(b"net\x1b\n"), r"net\x1b\n")
