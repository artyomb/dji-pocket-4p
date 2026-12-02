#!/usr/bin/env python3
"""Keyboard remote for the local DJI Pocket webcam service."""
import argparse
import curses
import json
from pathlib import Path
import socket
import struct
import subprocess
import sys
import time

from control import CONTROL_SOCKET, DIRECTIONS, TRACKING_LABELS, same_user, tracking_box
from diagnostics import DIAG_SOCKET
from video_modes import RATES, SIZES, SOURCES, output_format


UNIT = "dji-pocket-webcam.service"
SERVICE_KEYS = {curses.KEY_F5: "start", curses.KEY_F6: "stop", curses.KEY_F7: "restart"}
LOG_CHANNELS = {"ble-log": "BLE", "wifi-log": "WIFI"}
EMPTY_LOG = {"BLE": "Команд Bluetooth пока нет.", "WIFI": "Операций Wi-Fi пока нет."}


def systemctl(*args, timeout):
    try:
        result = subprocess.run(["systemctl", "--user", "--no-pager", "--no-ask-password", *args, UNIT],
                                capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError("systemd не ответил вовремя.") from exc
    except OSError as exc:
        raise RuntimeError(str(exc)) from exc
    if result.returncode:
        raise RuntimeError(result.stderr.strip() or f"systemctl завершился с кодом {result.returncode}")
    return result.stdout


def service_status():
    try:
        data = systemctl("show", "-p", "LoadState", "-p", "ActiveState", "-p", "Result", timeout=3)
    except RuntimeError as err:
        return "unknown", f"недоступна ({err})"
    fields = dict(line.split("=", 1) for line in data.splitlines() if "=" in line)
    load = fields.get("LoadState")
    if load == "not-found":
        return load, "не установлена"
    active = fields.get("ActiveState", "unknown")
    label = {"active": "работает", "activating": "запускается", "deactivating": "останавливается",
             "inactive": "остановлена", "failed": "ошибка", "reloading": "перезагружается",
             "unknown": "нет данных"}.get(active, active)
    if active == "failed" and fields.get("Result"):
        label += f" ({fields['Result']})"
    if load and load != "loaded":
        label += f" ({load})"
    return active, label


def video_label(state, service):
    if state:
        return "готово" if state.get("ready") else "ожидание первых кадров"
    if service in ("active", "activating", "reloading"):
        return "ожидание подключения камеры"
    return "нет подключения"


def legacy_camera_ip(conn):
    # A running older service can keep streaming during a remote upgrade.
    # Its control socket exists only after the camera link is established.
    creds = conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
    pid, _, _ = struct.unpack("3i", creds)
    try:
        result = subprocess.run(["ss", "-H4nup", "dport = :9004"], capture_output=True,
                                text=True, timeout=1, check=True)
    except (OSError, subprocess.SubprocessError):
        return None
    for line in result.stdout.splitlines():
        fields = line.split(maxsplit=5)
        if len(fields) == 6 and f",pid={pid}," in fields[5]:
            return fields[4].rsplit(":", 1)[0]
    return None


def request(command, endpoint=CONTROL_SOCKET):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
        conn.settimeout(1.7)
        conn.connect(endpoint)
        if not same_user(conn):
            raise OSError("Служба камеры запущена другим пользователем.")
        conn.sendall(command.encode() + b"\n")
        with conn.makefile("rb") as stream:
            reply = stream.readline(2048)
        if not reply:
            raise ConnectionError("Соединение с камерой закрыто.")
        state = json.loads(reply)
        if endpoint == CONTROL_SOCKET and "camera_ip" not in state:
            state["camera_ip"] = legacy_camera_ip(conn)
        return state


def camera_status():
    try:
        return request("status")
    except (OSError, ValueError):
        return {}


def reconnect_camera():
    settings = request("wifi", DIAG_SOCKET)
    if settings.get("supports_reconnect"):
        return request("reconnect", DIAG_SOCKET)["message"]
    # A running pre-upgrade service still owns the reader's webcam device.
    # Its preview recovery loop can take over once the Pocket rejoins Wi-Fi.
    src = Path(__file__).resolve().parent
    print("Если Pocket запросит сопряжение, подтвердите его на экране камеры.", flush=True)
    result = subprocess.run([src.parent / ".venv/bin/python", src / "rejoin_preview.py"],
                            capture_output=True, text=True)
    if result.returncode:
        raise RuntimeError(result.stderr.strip() or "Не удалось подключить камеру.")
    return result.stdout.strip().splitlines()[-1]


def wifi_settings(reveal=False):
    try:
        return request("wifi-password" if reveal else "wifi", DIAG_SOCKET)
    except (OSError, ValueError):
        return {}


def wifi_label(wifi):
    name = wifi.get("ssid") or wifi.get("profile")
    stage = wifi.get("stage", "нет текущего сеанса")
    return f"{name} · {stage}" if name else stage


def wifi_rows(wifi, state):
    return [("Wi-Fi", wifi_label(wifi)), ("Пароль", wifi.get("password", "—")),
            camera_ip_row(state),
            ("Интерфейс ПК", wifi.get("iface", "—")), ("Адрес ПК", wifi.get("local", "—"))]


def camera_ip_row(state):
    return "IP камеры", state.get("camera_ip") or "—"


def journal_args(channel, follow=False):
    return ["journalctl", "--user", "-u", UNIT, "-u", "dji-pocket-bluetooth-watch.service",
            "--no-pager", "-o", "cat", "-n", "80",
            f"--grep=^{channel} ", "--follow" if follow else "--reverse"]


def journal_history(channel):
    result = subprocess.run(journal_args(channel), capture_output=True, text=True, timeout=4)
    if result.returncode and (result.returncode != 1 or result.stderr.strip()):
        raise OSError(result.stderr.strip() or f"journalctl завершился с кодом {result.returncode}")
    return [line for line in reversed(result.stdout.splitlines()) if line.startswith(channel + " ")]


def diagnostics_panel(screen, page):
    reveal = False
    offset = 0
    refresh_at = 0
    lines = []
    while True:
        now = time.monotonic()
        if now >= refresh_at:
            if page == "w":
                settings = wifi_rows(wifi_settings(reveal), camera_status())
                lines = [f"{name:<15}{value}" for name, value in settings]
            else:
                channel = "WIFI" if page == "o" else "BLE"
                try:
                    lines = [line.split("T", 1)[-1] for line in journal_history(channel)] or [EMPTY_LOG[channel]]
                except (OSError, subprocess.TimeoutExpired) as err:
                    lines = [str(err)]
            refresh_at = now + 1
        screen.erase()
        height, width = screen.getmaxyx()
        count = max(0, height - 2)
        offset = min(offset, max(0, len(lines) - count))
        end = len(lines) - offset
        if page == "w":
            title = "Настройки Wi-Fi камеры"
            help_text = ("P скрыть пароль" if reveal else "P показать пароль") + "   Esc назад"
            visible = lines[:count]
        else:
            title = "Журнал операций Wi-Fi" if page == "o" else "Журнал команд Bluetooth"
            help_text = "↑ ↓ прокрутка   End последние события   Esc назад"
            visible = lines[max(0, end-count):end]
        for y, line in enumerate([title, help_text, *visible][:height]):
            if width > 1:
                screen.addnstr(y, 0, line, width - 1)
        screen.refresh()
        try:
            key = screen.get_wch()
        except curses.error:
            continue
        if key in ("q", "Q", "\x1b", page, page.upper()):
            return
        if page == "w" and key in ("p", "P"):
            reveal = not reveal
            refresh_at = 0
        if page in ("l", "o"):
            if key == curses.KEY_UP:
                offset += 1
            elif key == curses.KEY_DOWN:
                offset = max(0, offset - 1)
            elif key == curses.KEY_END:
                offset = 0


def rows(state):
    zoom = state.get("zoom")
    battery = state.get("battery")
    pan, tilt = state.get("pan"), state.get("tilt")
    return [
        ("Батарея", f"{battery} %" if battery is not None else "—"),
        ("Формат записи", state.get("recording_format") or "—"),
        ("Поток камеры", state.get("incoming") or "—"),
        ("Веб-камера", (state.get("preview") or "—") + ("  [авто]" if state.get("output") == "auto" else "")),
        ("Зум", f"{zoom:.2f}×" if zoom is not None else "—"),
        ("Подвес", f"поворот {pan:+.1f}°   наклон {tilt:+.1f}°" if pan is not None else "—"),
        ("Трекинг", tracking_label(state)),
    ]


def tracking_label(state):
    return TRACKING_LABELS.get(state.get("tracking"), "нет данных")


KEYS = {curses.KEY_UP: "up", curses.KEY_DOWN: "down", curses.KEY_LEFT: "left",
        curses.KEY_RIGHT: "right", "+": "zoom-in", "=": "zoom-in", "-": "zoom-out",
        "c": "center", "с": "center", " ": "stop", "1": "zoom 1", "3": "zoom 3",
        "t": "track center", "x": "track off"}


def choose(screen, title, choices, current):
    index = choices.index(current) if current in choices else 0
    while True:
        screen.erase()
        height, width = screen.getmaxyx()
        lines = [title, "↑ ↓ выбор   Enter применить   Esc назад", ""] + list(choices)
        for y, line in enumerate(lines[:height]):
            if width > 1:
                screen.addnstr(y, 0, line, width - 1, curses.A_REVERSE if y == index + 3 else 0)
        screen.refresh()
        try:
            key = screen.get_wch()
        except curses.error:
            continue
        if key in ("q", "\x1b"):
            return None
        if key in ("\n", "\r", curses.KEY_ENTER):
            return choices[index]
        if key in (curses.KEY_UP, curses.KEY_DOWN):
            index = (index + (1 if key == curses.KEY_DOWN else -1)) % len(choices)


def select_format(screen, state, key):
    if key == "s":
        value = choose(screen, "Источник Wi-Fi", SOURCES, state.get("source"))
        return f"source {value}" if value else None
    size, _, fps = (state.get("output") or "auto").partition("@")
    size = choose(screen, "Выход веб-камеры · auto повторяет вход", ("auto", *SIZES), size)
    if size == "auto":
        return "output auto"
    if size:
        fps = choose(screen, "Частота на выходе, кадр/с", tuple(map(str, RATES)), fps or "25")
        if fps:
            return f"output {size}@{fps}"
    return None


def panel(screen):
    try:
        curses.curs_set(0)
    except curses.error:
        pass
    screen.keypad(True)
    screen.timeout(150)
    state = {}
    connected = False
    note = ""
    note_until = next_poll = 0
    next_service_poll = 0
    reconnect_job = None
    command = None
    while True:
        now = time.monotonic()
        if reconnect_job is not None and reconnect_job.poll() is not None:
            output, _ = reconnect_job.communicate()
            messages = output.splitlines()
            note = messages[-1] if messages else "Попытка переподключения завершена."
            reconnect_job = None
            note_until = now + 5
            next_poll = next_service_poll = 0
        if now >= next_service_poll:
            service, service_label = service_status()
            wifi = wifi_settings()
            next_service_poll = now + 1
        if command or now >= next_poll:
            try:
                state = request(command or "status")
                connected = True
                if state["error"]:
                    note, note_until = state["error"], now + 3
            except (OSError, ValueError):
                state, connected = {}, False
            next_poll = now + (.35 if connected else 1)
        screen.erase()
        height, width = screen.getmaxyx()

        def line(y, text, attr=0):
            if y < height and width > 1:
                screen.addnstr(y, 0, text, width - 1, attr)

        line(0, "DJI Pocket 4 Pro", curses.A_BOLD)
        line(1, f"{'Служба':<15}{service_label}")
        line(2, f"{'Видео':<15}{video_label(state, service)}")
        line(3, "F5 старт службы   F6 стоп   F7 перезапуск   F8 переподключить камеру")
        line(4, f"{'Wi-Fi':<15}{wifi_label(wifi)}")
        for y, (label, value) in enumerate([camera_ip_row(state), *rows(state)], 5):
            line(y, f"{label:<15}{value}")
        line(13, "← → поворот    ↑ ↓ наклон    C центр    Пробел стоп")
        line(14, "− / + зум      1 / 3 пресет   S источник   F выход   Q выход из пульта")
        line(15, "T захватить объект в центре    X остановить трекинг")
        line(16, "W настройки Wi-Fi   O журнал операций Wi-Fi   L журнал Bluetooth")
        if now < note_until or state.get("notice"):
            line(17, note if now < note_until else state["notice"], curses.A_BOLD)
        screen.refresh()
        try:
            key = screen.get_wch()
        except curses.error:
            key = None
        if key in ("q", "Q", "й", "Й", "\x1b"):
            break
        key = key.lower() if isinstance(key, str) else key
        if key == curses.KEY_F8:
            command = None
            if reconnect_job is None:
                reconnect_job = subprocess.Popen([sys.executable, __file__, "reconnect"], text=True,
                                                 stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
            note, note_until = "Переподключение… Подтвердите запрос на Pocket, если он появится.", now + 5
        elif key in SERVICE_KEYS:
            command = None
            try:
                # The panel keeps refreshing while systemd runs the job.
                systemctl("--no-block", SERVICE_KEYS[key], timeout=3)
                note = "Команда передана в systemd."
            except RuntimeError as err:
                note = str(err)
            note_until = time.monotonic() + 3
            next_poll = next_service_poll = 0
        elif key in ("w", "l", "o"):
            command = None
            diagnostics_panel(screen, key)
            next_poll = next_service_poll = 0
        elif connected and key in ("s", "f"):
            command = select_format(screen, state, key)
        else:
            command = KEYS.get(key) if connected else None


def main():
    parser = argparse.ArgumentParser(description="Пульт DJI Pocket. Без аргументов открывает панель.")
    parser.add_argument("command", nargs="?", choices=("status", *DIRECTIONS, "center", "stop",
                                                       "zoom", "zoom-in", "zoom-out", "source", "output", "track", "service",
                                                       "wifi", "reconnect", *LOG_CHANNELS))
    parser.add_argument("values", nargs="*", help="service [status | start | stop | restart], track [center | off | X Y W H], zoom 1.5, source 1080p30, output auto")
    parser.add_argument("--show-password", action="store_true", help="показать пароль в pocket-ctl wifi")
    parser.add_argument("--follow", "-f", action="store_true", help="следить за журналом ble-log или wifi-log")
    args = parser.parse_args()
    if (args.show_password and args.command != "wifi") or (args.follow and args.command not in LOG_CHANNELS):
        parser.error("--show-password применим к wifi, --follow — к ble-log и wifi-log.")
    if args.command == "reconnect":
        if args.values:
            parser.error("reconnect не принимает аргументов.")
        try:
            print(reconnect_camera())
        except (OSError, RuntimeError, ValueError) as err:
            print(f"Переподключение недоступно ({err}).", file=sys.stderr)
            return 1
        return 0
    if args.command == "wifi" or args.command in LOG_CHANNELS:
        if args.values:
            parser.error(f"{args.command} не принимает позиционных аргументов.")
        if args.command == "wifi":
            wifi = wifi_settings(args.show_password)
            for name, value in wifi_rows(wifi, camera_status()):
                print(f"{name:<15}{value}")
            return 0 if wifi else 1
        channel = LOG_CHANNELS[args.command]
        try:
            if args.follow:
                return subprocess.call(journal_args(channel, follow=True))
            print("\n".join(journal_history(channel)) or EMPTY_LOG[channel])
        except KeyboardInterrupt:
            return 0
        except (OSError, subprocess.TimeoutExpired) as err:
            print(err, file=sys.stderr)
            return 1
        return 0
    value = args.values[0] if args.values else None
    if args.command == "service":
        if len(args.values) > 1 or (value and value not in ("status", "start", "stop", "restart")):
            parser.error("Используйте service status, start, stop или restart.")
        if value in ("start", "stop", "restart"):
            try:
                systemctl(value, timeout=35)
            except RuntimeError as err:
                print(f"Не удалось выполнить {value}: {err}", file=sys.stderr)
                return 1
        service, label = service_status()
        print(f"{'Служба':<15}{label}")
        if value in ("start", "restart") and service == "failed":
            return 1
        return int(service in ("unknown", "not-found"))
    if args.command == "track":
        if args.values and args.values not in (["status"], ["off"]):
            try:
                tracking_box(args.values)
            except ValueError as exc:
                parser.error(str(exc))
    elif len(args.values) != int(args.command in ("zoom", "source", "output")):
        parser.error("zoom, source и output принимают по одному аргументу.")
    if args.command == "source" and value not in SOURCES:
        parser.error("Источник: preview, 1080p25 или 1080p30.")
    if args.command == "output":
        try:
            output_format(value)
        except ValueError as exc:
            parser.error(str(exc))
    if not args.command:
        if not sys.stdin.isatty() or not sys.stdout.isatty():
            parser.error("Для панели нужен терминал. Используйте pocket-ctl status.")
        try:
            curses.wrapper(panel)
        except KeyboardInterrupt:
            pass
        return 0
    tracking_query = args.command == "track" and args.values in ([], ["status"])
    if args.command == "status":
        service, label = service_status()
        state = camera_status()
        print(f"{'Служба':<15}{label}")
        print(f"{'Видео':<15}{video_label(state, service)}")
        print(f"{'Wi-Fi':<15}{wifi_label(wifi_settings())}")
        details = [camera_ip_row(state)]
        if state:
            details.extend(rows(state))
        for name, value in details:
            print(f"{name:<15}{value}")
        return int(not state and service in ("unknown", "not-found"))
    command = "status" if tracking_query else " ".join([args.command, *args.values])
    try:
        state = request(command)
    except (OSError, ValueError) as err:
        print(f"Служба веб-камеры недоступна ({err}).", file=sys.stderr)
        return 1
    if state["error"]:
        print(state["error"], file=sys.stderr)
        return 1
    if args.command == "track":
        if tracking_query:
            print(tracking_label(state))
            return 0
        desired = "idle" if value == "off" else "locked"
        deadline = time.monotonic() + 3
        while state.get("tracking") != desired and time.monotonic() < deadline:
            time.sleep(.2)
            try:
                state = request("status")
            except (OSError, ValueError):
                state = {}
        print(tracking_label(state))
        return 0 if state.get("tracking") == desired else 1
    if args.command in ("source", "output"):
        print("Ожидание подтверждения формата…", flush=True)
        deadline = time.monotonic() + 150
        while time.monotonic() < deadline:
            if state.get("ready") and state.get(args.command) == value:
                print(f"{state['incoming']} → {state['preview']}")
                return 0
            if state.get("notice"):
                print(state["notice"], file=sys.stderr)
                return 1
            time.sleep(.5)
            try:
                state = request("status")
            except (OSError, ValueError):
                state = {}
        print("Истекло время ожидания. Проверьте журнал dji-pocket-webcam.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
