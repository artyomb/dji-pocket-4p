# DJI Pocket 4 Pro Wi-Fi webcam for Linux

This project pairs a Pocket 4 Pro over Bluetooth LE and delivers its video to a Linux V4L2 webcam. The camera joins a shared Wi-Fi network for both the 720p UDP preview and the native 1080p RTMP livestream. The default webcam output follows the source resolution and frame rate. Select a separate microphone in your calling app.

## Start the webcam

Follow the [Linux setup](#linux-setup), then run `./run.sh` from the project directory. Select **DJI Pocket Wi-Fi** in your video app, or the name of the loopback device you configured. If you installed the optional user service, use these commands to start it, view its log and stop it.

```sh
systemctl --user start dji-pocket-webcam
journalctl --user -u dji-pocket-webcam -f
systemctl --user stop dji-pocket-webcam
```

Power on the Pocket in normal Video mode. Close DJI Mimo on nearby phones and turn off a connected FrameTap. On first use, accept the prompt on the camera. When the journal says **Live webcam ready**, the device is receiving decoded frames.

Both video sources use a shared Wi-Fi network. After pairing, the service reads the saved profile from NetworkManager and passes its credentials to the camera over Bluetooth.

In preview mode the Pocket joins the network in normal Video mode. The service discovers its LAN address, matches its Wi-Fi identity to the paired camera and requests the UDP preview. In 1080p mode the service starts a local RTMP receiver on the laptop and sends its URL and the encoder settings to the camera. The camera initiates the RTMP connection. Stopping the livestream sends the camera a stop command.

The journal reports rendered frames every 30 seconds. In preview mode it also counts HEVC reference losses. After a missing preview fragment the receiver holds the last good picture, requests a fresh keyframe and resumes decoding from that keyframe.

If a working stream loses its network connection or delivers no frames for 15 seconds, the service reconnects using the same source and webcam format. During recovery the V4L2 writer stays open and repeats the last camera frame. In preview the service looks for the previously paired Pocket on the original Wi-Fi network and checks its identity again, including after a DHCP address change. In live mode the RTMP port and stream key remain available while the laptop keeps its address. The service waits for the Pocket to publish again, then tries to resume publishing over the paired Wi-Fi control link. Bluetooth setup is the fallback if the camera does not resume over Wi-Fi. The remote shows recovery progress on the Wi-Fi line, and `pocket-ctl wifi-log --follow` records each attempt.

## Terminal remote

Run `./pocket-ctl` to see the user service status and control it, including while it is stopped. The video status shows when the camera connects and starts delivering frames. Once connected, the panel also shows the battery percentage, recording format, webcam format, zoom and gimbal angles.

| Key | Action |
| --- | --- |
| F5 / F6 / F7 | Start / stop / restart the webcam service |
| F8 | Reconnect the Pocket while keeping the virtual webcam open |
| W | View the camera SSID, join status, camera IP and laptop Wi-Fi address. Press P to show or hide the password. |
| L | View the Bluetooth command log. Use the arrow keys to scroll and End to return to the newest entry. |
| O | View Wi-Fi operations and camera replies. Use the arrow keys to scroll and End to return to the newest entry. |
| Arrow keys | Pan or tilt. Hold to repeat. Motion stops after the last keypress. |
| Space / C | Stop movement / recenter the gimbal |
| + / − | Adjust zoom by 0.25× |
| T / X | Track the subject in the central 30% of the frame / stop tracking |
| 1 / 3 | Set zoom to 1× / 3× |
| S | Select the camera source and native livestream frame rate |
| F | Match the webcam output to the source or set its dimensions and frame rate |
| Q | Close the remote and keep streaming |

Use the same commands from a shell or over SSH. The examples below use `pocket-ctl` on PATH. From a checkout, use `./pocket-ctl`.

The main panel, `pocket-ctl status` and `pocket-ctl wifi` show the camera's current LAN address under **IP камеры** once the preview or live session connects.

```sh
pocket-ctl status
pocket-ctl reconnect
pocket-ctl wifi
pocket-ctl wifi --show-password
pocket-ctl ble-log
pocket-ctl ble-log --follow
pocket-ctl wifi-log
pocket-ctl wifi-log --follow
pocket-ctl service status
pocket-ctl service start
pocket-ctl service restart
pocket-ctl service stop
pocket-ctl left
pocket-ctl center
pocket-ctl track status
pocket-ctl track center
pocket-ctl track 0.65 0.45 0.25 0.30
pocket-ctl track off
pocket-ctl zoom 1.5
pocket-ctl source 1080p25
pocket-ctl source 1080p30
pocket-ctl output 1280x720@15
pocket-ctl output auto
pocket-ctl source preview
```

The four tracking values are the box center (x, y), width and height in fractions of the frame. The origin is at the top left. The remote polls the camera for subject lock once a second. A shell start or stop command waits up to three seconds for confirmation of the requested state.

After turning the Pocket back on, leave the webcam service running. In preview it first looks for the paired Pocket on the original Wi-Fi network. If that search fails, it scans for a fresh Bluetooth advertisement from the same camera. When the Pocket appears, the service pairs with it and sends the saved Wi-Fi settings again. Automatic Bluetooth attempts are spaced at least 30 seconds apart. The V4L2 output holds the last frame until fresh video arrives. If the camera asks for approval, confirm on its screen.

Use `pocket-ctl wifi-log --follow` to watch recovery or `pocket-ctl status` to check for video. **F8** or `pocket-ctl reconnect` requests an immediate retry. If you start the service while the Pocket is off, it waits for the camera to appear over Bluetooth.

Wi-Fi settings are available during Bluetooth setup. The status shows when the service has prepared the credentials, written the join command and received the camera's reply. The laptop interface and address identify the local side of the connection. Password display is available on request from the running service to the same Linux user.

The Bluetooth view reads the latest 80 protocol entries from the user service journal, including after the service stops. Each DUML entry shows its time, TX or RX direction, command group/ID and sequence number. Matching sequence numbers connect a request to its response. The log masks Wi-Fi passwords and records only the size of pairing and RTMP configuration payloads. When running `./run.sh` directly, the same protocol entries appear on standard output.

The Wi-Fi log shows the latest 80 operation events. A held arrow produces one entry for each change of direction and one for the final stop. Recenter, zoom and tracking commands show the camera's acknowledgment, rejection or timeout. Tracking selections include the target box. A separate status entry reports when the camera acquires a target, reports no target, or stops providing fresh tracking data.

When switching from 1080p to preview, the service stops RTMP and reuses the paired Bluetooth connection to select Video mode. As soon as the Pocket reports its Wi-Fi station role, the service requests the network join. The journal reports the time from the switch request to the first matching frame at the virtual webcam.

Changing modes interrupts the webcam while the session restarts. When switching between 25 and 30 fps the Pocket can continue sending the previous rate on the first start. The service checks the decoded format and restarts the publisher once if necessary. The status shows the incoming picture and webcam output separately. A fixed output uses local scaling and frame dropping or duplication. The service saves the most recent working selection under `~/.config/dji-pocket-webcam/video.json`.

## Linux setup

Use Linux with Python 3.14 or newer for LE fixed-channel socket addressing, BlueZ, NetworkManager, GStreamer and a writable v4l2loopback device. On Ubuntu 26.04, install the packages and prepare the local environment with these commands.

```sh
sudo apt install bluez network-manager ffmpeg iproute2 python3-venv python3-gi gir1.2-gstreamer-1.0 \
    gstreamer1.0-tools gstreamer1.0-plugins-base gstreamer1.0-plugins-good \
    gstreamer1.0-plugins-bad gstreamer1.0-libav v4l2loopback-dkms v4l2loopback-utils
/usr/bin/python3 -m venv --system-site-packages .venv
.venv/bin/python -m pip install 'bleak==3.1.0'
```

If you need to create a webcam device, load the module and add a named output.

```sh
sudo modprobe v4l2loopback
sudo v4l2loopback-ctl add -n 'DJI Pocket Wi-Fi' -x 1
```

Run `./run.sh` in the foreground. With multiple cameras or Wi-Fi adapters, select the camera by its exact Bluetooth name or address and the adapter by its Linux name. Use Ctrl+C to stop.

```sh
./run.sh --camera '<advertised camera name>' --interface wlan0 --device /dev/videoN --network '<saved Wi-Fi profile>'
```

By default the service uses the current Wi-Fi profile. Use `--network` to select a saved WPA profile. The network must allow the camera and laptop to communicate. UDP preview can discover the camera on local IPv4 subnets of up to 1022 hosts. For a larger subnet or a reserved DHCP address, pass the camera's LAN address with `--camera-ip`. Camera sockets use the chosen Wi-Fi adapter even when VPN routes overlap.

For 1080p, install an FFmpeg build with Enhanced RTMP/HEVC support (tested with FFmpeg 8).

### Optional systemd user service

Create `~/.config/systemd/user/dji-pocket-webcam.service` with the following content, replacing `/absolute/path/to/dji-pocket-4p` with the checkout directory. The default configuration discovers the Pocket and uses the active Wi-Fi profile.

```ini
[Unit]
Description=DJI Pocket Wi-Fi webcam

[Service]
ExecStart="/absolute/path/to/dji-pocket-4p/run.sh"
TimeoutStopSec=15
```

Run `systemctl --user daemon-reload` after saving the unit.

## Protocol and upstream sources

The first Bluetooth exchange obtains camera approval over FFF4/FFF5. For preview the Linux client selects Video mode, sets the camera's Wi-Fi role to station and joins the shared WLAN. It opens TCP 7001 and negotiates UDP 9004 at the camera's LAN address, maintains the acknowledgement windows and reassembles complete HEVC pictures. GStreamer decodes the pictures and writes YUYV frames to the selected virtual webcam. Camera recording settings are independent of the preview.

The implementation follows [OpenPocketCine at 0b352e9](https://github.com/erik-sutton95/OpenPocketCine/tree/0b352e99d9bb318f2389aaaeff095b684c9b71ea/handbook/src/content/docs/protocol) and its pinned [OpenCineDJI at cb2c865](https://github.com/erik-sutton95/OpenCine/tree/cb2c8653cdbe084fab6d3dd41fa4c36b7a3715d2/Sources/OpenCineDJI).
