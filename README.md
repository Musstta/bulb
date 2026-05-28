# MIoT Bulb Controller

Simple Flask web interface and JSON API for controlling a Xiaomi/Yeelight bulb using `python-miio`.

## Requirements

- Python 3.10+
- Virtual environment (already provided as `.venv`)
- Dependencies from `requirements.txt`

```bash
source .venv/bin/activate
pip install -r requirements.txt
```

## Configuration

By default the app uses the provided device details:

- IP: `192.168.0.18`
- Token: `fd93098cedc7346a69b0d232024c82bb`
- Model: `yeelink.light.color5`

Override by exporting:

```bash
export MIIO_DEVICE_IP="..."
export MIIO_DEVICE_TOKEN="..."
export MIIO_DEVICE_MODEL="yeelink.light.color5"
export FLASK_SECRET="some-random-string"
export MIOT_HANDSHAKE_COOLDOWN="20"      # min seconds between handshake primes
export MIOT_HANDSHAKE_AFTER_FAILURES="2" # discovery failures before auto-prime
export MIOT_HANDSHAKE_COOLDOWN_MAX="180" # cap for exponential backoff during outages
```

## Running

- One-off (terminal):  
  ```bash
  source .venv/bin/activate
  python app.py
  ```

- Keep it running after closing VS Code/terminal:  
  ```bash
  ./start_server.sh        # starts in the background, logs to server.log
  tail -f server.log       # watch output
  ./stop_server.sh         # stop when done
  ```

The server binds to `0.0.0.0:8000`, so any device on your network can reach it at `http://<computer-ip>:8000`.

## Usage

- Visit `/` for a minimal dashboard with power/brightness/color controls.
- Send raw MIoT commands via:

```bash
curl -X POST http://<computer-ip>:8000/api/send \
  -H "Content-Type: application/json" \
  -d '{"method":"set_power","params":["on"]}'
```

Modify the JSON to send other commands such as `set_rgb`, `set_bright`, etc.

## UDP Discovery & Diagnostics

- If the bulb fails to respond, the status banner and reconnect helper make it obvious when the UI is already retrying. Hit **Reconnect** if you want to force a new session, or download the log JSON for deeper debugging.
- Broadcast handshakes are the default (safest) path. The background poller keeps the MIoT session alive and refreshes the live state every few seconds, so opening the page on multiple devices no longer triggers extra discovery traffic.
- MIoT operations are serialized server-side to prevent overlapping poll/reconnect/discovery calls from racing the same session.

## Troubleshooting

- **"Unable to discover the device"**: ensure the host running this Flask app is on the same network/VLAN as the bulb, the IP/token are correct, and the bulb is powered on. Rebooting the bulb can refresh discovery.
- **Need more diagnostics?** Set `MIOT_LOG_LEVEL=DEBUG` before launching to print all MIoT calls/responses in the terminal. Recent command results also show up as colored alerts at the top of the web UI.
