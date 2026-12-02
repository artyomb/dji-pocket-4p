import contextlib
import io
import struct
import subprocess
import unittest
from unittest.mock import Mock, patch

import pocket_ctl


class ServiceControlTests(unittest.TestCase):
    def cli(self, *args):
        output = io.StringIO()
        with patch("sys.argv", ["pocket-ctl", *args]), contextlib.redirect_stdout(output):
            code = pocket_ctl.main()
        return code, output.getvalue()

    def test_inactive_service_status_without_camera(self):
        with (patch("pocket_ctl.systemctl", return_value="LoadState=loaded\nActiveState=inactive\n"),
              patch("pocket_ctl.request", side_effect=ConnectionRefusedError)):
            code, output = self.cli("status")
        self.assertEqual(code, 0)
        self.assertIn("остановлена", output)
        self.assertIn("нет подключения", output)
        self.assertRegex(output, r"IP камеры\s+—")

    def test_status_and_wifi_distinguish_camera_from_laptop(self):
        state = {"camera_ip": "192.0.2.20"}
        wifi = {"local": "192.0.2.1/24"}
        with (patch("pocket_ctl.service_status", return_value=("active", "работает")),
              patch("pocket_ctl.request", return_value=state),
              patch("pocket_ctl.wifi_settings", return_value=wifi)):
            for command in ("wifi", "status"):
                code, output = self.cli(command)
                self.assertEqual(code, 0)
                self.assertRegex(output, r"IP камеры\s+192\.0\.2\.20\b")
                if command == "wifi":
                    self.assertRegex(output, r"Адрес ПК\s+192\.0\.2\.1/24")

    def test_older_service_uses_only_its_own_udp_peer(self):
        conn = Mock()
        conn.getsockopt.return_value = struct.pack("3i", 12, 1000, 1000)
        rows = ['ESTAB 0 0 192.0.2.1:2000 192.0.2.30:9004 users:(("python",pid=123,fd=5))',
                'ESTAB 0 0 192.0.2.1:3000 192.0.2.20:9004 users:(("python",pid=12,fd=8))']
        with patch("pocket_ctl.subprocess.run") as run:
            run.return_value.stdout = "\n".join(rows)
            self.assertEqual(pocket_ctl.legacy_camera_ip(conn), "192.0.2.20")
            run.return_value.stdout = rows[0]
            self.assertIsNone(pocket_ctl.legacy_camera_ip(conn))

    def test_service_stop_does_not_open_camera_socket(self):
        with (patch("pocket_ctl.systemctl") as systemctl, patch("pocket_ctl.request") as request):
            systemctl.side_effect = ["", "LoadState=loaded\nActiveState=inactive\n"]
            code, _ = self.cli("service", "stop")
        self.assertEqual(code, 0)
        self.assertEqual(systemctl.call_args_list[0].args, ("stop",))
        request.assert_not_called()

    def test_plain_stop_still_targets_the_gimbal(self):
        with (patch("pocket_ctl.systemctl") as systemctl,
              patch("pocket_ctl.request", return_value={"error": None}) as request):
            code, _ = self.cli("stop")
        self.assertEqual(code, 0)
        request.assert_called_once_with("stop")
        systemctl.assert_not_called()

    def test_reconnect_uses_service_socket_even_without_camera(self):
        with (patch("pocket_ctl.request", side_effect=[{"supports_reconnect": True},
                                                      {"message": "Запрошено переподключение камеры."}]) as req,
              patch("pocket_ctl.systemctl") as systemctl):
            code, output = self.cli("reconnect")
        self.assertEqual(code, 0)
        self.assertIn("Запрошено", output)
        self.assertEqual([x.args for x in req.call_args_list],
                         [("wifi", pocket_ctl.DIAG_SOCKET), ("reconnect", pocket_ctl.DIAG_SOCKET)])
        systemctl.assert_not_called()

    def test_reconnect_can_assist_an_already_running_older_service(self):
        helper = subprocess.CompletedProcess([], 0, "промежуточный статус\nКамера подключена.\n", "")
        with (patch("pocket_ctl.request", return_value={"stage": "восстановление Wi-Fi"}),
              patch("pocket_ctl.subprocess.run", return_value=helper) as run,
              patch("pocket_ctl.systemctl") as systemctl):
            code, output = self.cli("reconnect")
        self.assertEqual(code, 0)
        self.assertIn("Камера подключена.", output)
        self.assertEqual(run.call_args.args[0][-1].name, "rejoin_preview.py")
        systemctl.assert_not_called()

    def test_wifi_log_lists_only_wifi_events_in_journal_order(self):
        result = subprocess.CompletedProcess([], 0, "WIFI t RX\nBLE t TX\nWIFI t TX\n", "")
        with patch("pocket_ctl.subprocess.run", return_value=result) as run:
            code, output = self.cli("wifi-log")
        self.assertEqual((code, output), (0, "WIFI t TX\nWIFI t RX\n"))
        self.assertIn("--grep=^WIFI ", run.call_args.args[0])
        self.assertIn("--reverse", run.call_args.args[0])

    def test_follow_filters_each_channel(self):
        with patch("pocket_ctl.subprocess.call", return_value=0) as call:
            for command, channel in [("wifi-log", "WIFI"), ("ble-log", "BLE")]:
                self.assertEqual(self.cli(command, "--follow")[0], 0)
                self.assertIn(f"--grep=^{channel} ", call.call_args.args[0])
                self.assertIn("--follow", call.call_args.args[0])
                self.assertNotIn("--reverse", call.call_args.args[0])
