import json
import logging
import os
import platform
import queue
import subprocess
import threading
import time
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from threading import Lock, RLock
from typing import Any, Dict, List, Optional, Tuple

from flask import (
    Flask,
    Response,
    flash,
    jsonify,
    redirect,
    render_template,
    request,
    stream_with_context,
    url_for,
)
from miio import Device, DeviceException

from discovery_tool import handshake_discover, handshake_message


app = Flask(__name__)
app.secret_key = os.getenv("FLASK_SECRET", "miio-web-secret")
app.config["JSONIFY_PRETTYPRINT_REGULAR"] = False
logger = logging.getLogger("miot-web")
logging.basicConfig(
    level=os.getenv("MIOT_LOG_LEVEL", "INFO"),
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    datefmt="%Y-%m-%dT%H:%M:%S%z",
)
_formatter = logging.Formatter(
    "%(asctime)s %(levelname)s %(name)s: %(message)s", "%Y-%m-%dT%H:%M:%S%z"
)
_formatter.converter = time.gmtime
for _handler in logging.getLogger().handlers:
    _handler.setFormatter(_formatter)

DEVICE_IP = os.getenv("MIIO_DEVICE_IP", "192.168.0.18")
DEVICE_TOKEN = os.getenv("MIIO_DEVICE_TOKEN", "fd93098cedc7346a69b0d232024c82bb")
DEVICE_MODEL = os.getenv("MIIO_DEVICE_MODEL", "yeelink.light.color5")
LATEST_DISCOVERY: Dict[str, Any] | None = None
LOG_HISTORY = deque(maxlen=int(os.getenv("MIOT_LOG_LENGTH", "400")))
LOG_LOCK = Lock()
CONNECTION_HISTORY = deque(maxlen=int(os.getenv("MIOT_CONNECTION_HISTORY", "24")))
DEVICE_INSTANCE: Optional[Device] = None
DEVICE_INSTANCE_LOCK = Lock()
STATE_CACHE: Dict[str, Any] = {}
STATE_CACHE_TS: Optional[datetime] = None
STATE_CACHE_LOCK = Lock()
SESSION_FILE = Path(os.getenv("MIOT_SESSION_FILE", "session.json"))
POLL_INTERVAL = int(os.getenv("MIOT_POLL_INTERVAL", "10"))
POLLER_STARTED = False
FORCE_BROADCAST = os.getenv("MIOT_FORCE_BROADCAST", "1") == "1"
DISCOVERY_HISTORY = deque(maxlen=12)
COMMAND_HISTORY = deque(maxlen=25)
MIOT_OP_LOCK = RLock()
HANDSHAKE_STATE_LOCK = Lock()
DISCOVERY_FAIL_STREAK = 0
NEXT_HANDSHAKE_ALLOWED_MONO: Optional[float] = None
HANDSHAKE_COOLDOWN_SECONDS = max(
    1, int(os.getenv("MIOT_HANDSHAKE_COOLDOWN", "20"))
)
HANDSHAKE_COOLDOWN_MAX_SECONDS = max(
    HANDSHAKE_COOLDOWN_SECONDS,
    int(os.getenv("MIOT_HANDSHAKE_COOLDOWN_MAX", "180")),
)
HANDSHAKE_AFTER_FAILURES = max(
    1, int(os.getenv("MIOT_HANDSHAKE_AFTER_FAILURES", "2"))
)
HANDSHAKE_FAIL_STREAK = 0
CT_MIN_K = 1700
CT_MAX_K = 6500
DEFAULT_CT_K = 4000
DEFAULT_LIGHT_MODE = "temperature"
DEFAULT_PRESETS: List[Dict[str, Any]] = [
    {
        "name": "Warm 100%",
        "mode": "temperature",
        "temperature": 2700,
        "brightness": 100,
    },
    {
        "name": "Warm 35%",
        "mode": "temperature",
        "temperature": 2700,
        "brightness": 35,
    },
    {
        "name": "Cold 100%",
        "mode": "temperature",
        "temperature": 6500,
        "brightness": 100,
    },
    {
        "name": "Cold 35%",
        "mode": "temperature",
        "temperature": 6500,
        "brightness": 35,
    },
]


def log_event(message: str, level: str = "info") -> None:
    entry = {
        "ts": datetime.now(timezone.utc).isoformat(),
        "level": level,
        "message": message,
    }
    with LOG_LOCK:
        LOG_HISTORY.append(entry)

    if level == "error":
        logger.error(message)
    elif level == "warning":
        logger.warning(message)
    else:
        logger.info(message)


def record_connection(success: bool) -> None:
    CONNECTION_HISTORY.append(
        {"ts": datetime.now(timezone.utc).isoformat(), "ok": bool(success)}
    )


def _record_discovery_failure() -> int:
    global DISCOVERY_FAIL_STREAK
    with HANDSHAKE_STATE_LOCK:
        DISCOVERY_FAIL_STREAK += 1
        return DISCOVERY_FAIL_STREAK


def _reset_discovery_failures() -> None:
    global DISCOVERY_FAIL_STREAK
    with HANDSHAKE_STATE_LOCK:
        DISCOVERY_FAIL_STREAK = 0


def _register_handshake_success() -> None:
    global HANDSHAKE_FAIL_STREAK, NEXT_HANDSHAKE_ALLOWED_MONO
    with HANDSHAKE_STATE_LOCK:
        HANDSHAKE_FAIL_STREAK = 0
        NEXT_HANDSHAKE_ALLOWED_MONO = None


def _register_handshake_failure() -> float:
    global HANDSHAKE_FAIL_STREAK, NEXT_HANDSHAKE_ALLOWED_MONO
    now = time.monotonic()
    with HANDSHAKE_STATE_LOCK:
        HANDSHAKE_FAIL_STREAK += 1
        cooldown = min(
            HANDSHAKE_COOLDOWN_SECONDS * (2 ** max(HANDSHAKE_FAIL_STREAK - 1, 0)),
            HANDSHAKE_COOLDOWN_MAX_SECONDS,
        )
        NEXT_HANDSHAKE_ALLOWED_MONO = now + cooldown
    return float(cooldown)


def _should_attempt_handshake(force: bool = False) -> Tuple[bool, str]:
    with HANDSHAKE_STATE_LOCK:
        streak = DISCOVERY_FAIL_STREAK
        next_allowed = NEXT_HANDSHAKE_ALLOWED_MONO

    if not force and streak < HANDSHAKE_AFTER_FAILURES:
        return (
            False,
            f"waiting for failure streak {HANDSHAKE_AFTER_FAILURES} (current={streak})",
        )

    if not force and next_allowed is not None:
        remaining = next_allowed - time.monotonic()
        if remaining > 0:
            return (
                False,
                f"cooldown active ({remaining:.1f}s remaining)",
            )

    return True, ""


def rgb_int_to_hex(value: Any) -> str:
    try:
        if isinstance(value, str):
            value = int(value)
        if isinstance(value, int):
            return f"#{value:06x}"
    except (TypeError, ValueError):
        pass
    return "#ffffff"


def rgb_components_text(value: Any) -> str:
    try:
        if isinstance(value, str):
            value = int(value)
        if isinstance(value, int):
            r = (value >> 16) & 0xFF
            g = (value >> 8) & 0xFF
            b = value & 0xFF
            return f"R {r} · G {g} · B {b}"
    except (TypeError, ValueError):
        pass
    return "R 0 · G 0 · B 0"


def parse_bounded_int(
    value: Any, minimum: int, maximum: int, field_name: str
) -> Tuple[Optional[int], Optional[str]]:
    if value in (None, ""):
        return None, None
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return None, f"Invalid {field_name} value: {value}"
    if parsed < minimum or parsed > maximum:
        return None, f"{field_name.capitalize()} must be between {minimum} and {maximum}"
    return parsed, None


def resolve_light_mode(value: Any) -> str:
    mode = str(value or "").strip().lower()
    if mode == "color":
        return "color"
    return "temperature"


def infer_light_mode_from_state(state: Dict[str, Any]) -> str:
    mode_value = state.get("color_mode")
    try:
        mode_int = int(mode_value)
    except (TypeError, ValueError):
        return DEFAULT_LIGHT_MODE
    return "temperature" if mode_int == 2 else "color"


def color_mode_label(value: Any) -> str:
    try:
        mode_int = int(value)
    except (TypeError, ValueError):
        return "--" if value in (None, "") else str(value)
    if mode_int == 2:
        return "Color Temp"
    if mode_int == 1:
        return "Color"
    return str(mode_int)


def load_session() -> Optional[Dict[str, Any]]:
    if not SESSION_FILE.exists():
        return None
    try:
        return json.loads(SESSION_FILE.read_text())
    except Exception as exc:
        log_event(f"Failed to load session metadata: {exc}", "warning")
        return None


def save_session(data: Dict[str, Any]) -> None:
    try:
        SESSION_FILE.write_text(json.dumps(data, indent=2))
    except Exception as exc:
        log_event(f"Failed to persist session metadata: {exc}", "error")


def clear_session() -> None:
    try:
        if SESSION_FILE.exists():
            SESSION_FILE.unlink()
            log_event("Cleared stored session metadata", "warning")
    except OSError as exc:
        log_event(f"Unable to clear session metadata: {exc}", "error")


def build_device() -> Device:
    device = Device(DEVICE_IP, DEVICE_TOKEN)
    session = load_session()
    if session and session.get("device_id"):
        try:
            proto = device._protocol
            proto._device_id = bytes.fromhex(session["device_id"])
            proto._device_ts = datetime.now(timezone.utc).replace(tzinfo=None)
            proto._discovered = True
            log_event(
                f"Loaded stored session did={session.get('device_id')} for reuse",
                "info",
            )
        except Exception as exc:  # pragma: no cover
            log_event(f"Unable to reuse stored session: {exc}", "warning")
    if FORCE_BROADCAST and not (session and session.get("device_id")):
        prime_device_handshake(device, force=True, reason="device init")
    return device


def get_device() -> Device:
    global DEVICE_INSTANCE
    with DEVICE_INSTANCE_LOCK:
        if DEVICE_INSTANCE is None:
            DEVICE_INSTANCE = build_device()
        return DEVICE_INSTANCE


def reset_device_instance() -> None:
    global DEVICE_INSTANCE
    with DEVICE_INSTANCE_LOCK:
        DEVICE_INSTANCE = None
    with STATE_CACHE_LOCK:
        STATE_CACHE.clear()
        global STATE_CACHE_TS
        STATE_CACHE_TS = None


def prime_device_handshake(
    device: Device, *, force: bool = False, reason: str = "auto fallback"
) -> bool:
    global FORCE_BROADCAST
    allowed, skip_reason = _should_attempt_handshake(force=force)
    if not allowed:
        log_event(f"Skipping handshake prime ({reason}): {skip_reason}", "warning")
        return False

    log_event(f"Attempting handshake prime via discovery helper ({reason})", "warning")
    message, transport, error, attempts = handshake_message(
        device.ip,
        timeout=int(os.getenv("MIOT_HANDSHAKE_TIMEOUT", "5")),
        prefer_broadcast=False,
    )

    for attempt in attempts:
        status = attempt.get("status", "unknown")
        duration = attempt.get("duration_ms", "?")
        level = (
            "success"
            if status == "ok"
            else "warning"
            if status == "timeout"
            else "error"
        )
        detail = (
            f"[Handshake] {attempt.get('transport')} -> {status} ({duration} ms)"
        )
        if attempt.get("error"):
            detail += f": {attempt['error']}"
        log_event(detail, level)
        DISCOVERY_HISTORY.append(
            {
                "transport": attempt.get("transport"),
                "status": attempt.get("status"),
                "duration_ms": attempt.get("duration_ms"),
                "ts": attempt.get("ts"),
            }
        )

    if not message:
        next_wait = _register_handshake_failure()
        log_event(
            f"Handshake prime failed via {transport}: {error or 'no response'}",
            "error",
        )
        log_event(
            f"Next auto handshake allowed in ~{next_wait:.0f}s",
            "warning",
        )
        return False

    header = message.header.value
    device_id = (
        header.device_id.hex() if getattr(header, "device_id", None) else "<unknown>"
    )
    timestamp = (
        header.ts.isoformat() if hasattr(header, "ts") and header.ts else "<unknown>"
    )
    proto = device._protocol
    proto._device_id = header.device_id
    proto._device_ts = header.ts
    proto._discovered = True
    log_event(
        "Handshake primed via "
        f"{transport}: did={device_id} ts={timestamp}",
        "success",
    )
    FORCE_BROADCAST = True
    save_session(
        {
            "device_id": device_id,
            "device_ts": timestamp,
            "token": DEVICE_TOKEN,
            "ip": DEVICE_IP,
            "model": DEVICE_MODEL,
            "transport": transport,
            "last_handshake": datetime.now(timezone.utc).isoformat(),
        }
    )
    _register_handshake_success()
    _reset_discovery_failures()
    return True


def run_command(cmd: List[str]) -> Dict[str, Any]:
    try:
        completed = subprocess.run(
            cmd, capture_output=True, text=True, check=False, timeout=10
        )
        return {
            "command": " ".join(cmd),
            "returncode": completed.returncode,
            "stdout": completed.stdout.strip(),
            "stderr": completed.stderr.strip(),
        }
    except FileNotFoundError as exc:
        return {
            "command": " ".join(cmd),
            "returncode": -1,
            "error": f"Command not available: {exc}",
        }
    except subprocess.TimeoutExpired:
        return {
            "command": " ".join(cmd),
            "returncode": -1,
            "error": "Command timed out",
        }


def ping_host(ip: str) -> Dict[str, Any]:
    flag = "-n" if platform.system().lower().startswith("win") else "-c"
    return run_command(["ping", flag, "4", ip])


def arp_entry(ip: str) -> Dict[str, Any]:
    if platform.system().lower().startswith("win"):
        return run_command(["arp", "-a", ip])

    result = run_command(["ip", "neigh", "show", ip])
    if result.get("returncode", 1) == 0 and result.get("stdout"):
        return result
    return run_command(["arp", "-n", ip])


def diagnostics_worker(timeout: int, result_queue: "queue.Queue[Dict[str, Any]]") -> None:
    try:
        result_queue.put({"stage": "ping", "result": ping_host(DEVICE_IP)})
        result_queue.put({"stage": "arp", "result": arp_entry(DEVICE_IP)})
        with MIOT_OP_LOCK:
            handshake_result = handshake_discover(
                DEVICE_IP, timeout, prefer_broadcast=True
            )
        result_queue.put({"stage": "handshake", "result": handshake_result})
        result_queue.put({"stage": "session", "result": load_session()})
        result_queue.put({"stage": "done", "status": "ok"})
    except Exception as exc:  # pragma: no cover - best effort
        log_event(f"Diagnostics worker failed: {exc}", "error")
        result_queue.put({"stage": "error", "error": str(exc)})
        result_queue.put({"stage": "done", "status": "error"})


def background_poll_loop() -> None:
    while True:
        try:
            refresh_state()
        except Exception as exc:  # pragma: no cover - best effort
            log_event(f"Background poll failed: {exc}", "error")
        time.sleep(max(5, POLL_INTERVAL))


def start_background_poller() -> None:
    global POLLER_STARTED
    if POLLER_STARTED:
        return
    debug_enabled = os.environ.get("FLASK_DEBUG") in {"1", "true", "True"}
    reload_flag = os.environ.get("WERKZEUG_RUN_MAIN")
    if debug_enabled and reload_flag != "true":
        return
    POLLER_STARTED = True
    thread = threading.Thread(target=background_poll_loop, daemon=True)
    thread.start()
    log_event(
        f"Background state poller running every {max(5, POLL_INTERVAL)}s", "info"
    )


def send_command(method: str, params: List[Any] | None = None) -> Tuple[bool, Any]:
    params = params or []
    with MIOT_OP_LOCK:
        device = get_device()
        return _execute_command(device, method, params)


def _execute_command(
    device: Device,
    method: str,
    params: List[Any],
    allow_fallback: bool = True,
) -> Tuple[bool, Any]:
    log_event(f"[MIoT] -> {method} {params}", "info")
    start_ts = datetime.now(timezone.utc).isoformat()
    try:
        response = device.send(method, params)
        _reset_discovery_failures()
        log_event(f"[MIoT] <- {method}: {response}", "success")
        COMMAND_HISTORY.append(
            {
                "method": method,
                "params": params,
                "status": "success",
                "response": response,
                "ts": start_ts,
            }
        )
        return True, response
    except DeviceException as exc:
        log_event(f"[MIoT] !! {method} failed: {exc}", "error")
        COMMAND_HISTORY.append(
            {
                "method": method,
                "params": params,
                "status": "error",
                "response": str(exc),
                "ts": start_ts,
            }
        )
        if allow_fallback and "Unable to discover" in str(exc):
            failure_streak = _record_discovery_failure()
            log_event(
                "Attempting broadcast handshake fallback before retrying command "
                f"(failure streak={failure_streak})",
                "warning",
            )
            if prime_device_handshake(
                device,
                force=True,
                reason=f"auto fallback streak={failure_streak}",
            ):
                log_event("Retrying MIoT command after handshake prime", "info")
                return _execute_command(device, method, params, allow_fallback=False)
        return False, str(exc)


def query_device_state() -> Dict[str, Any]:
    props = ["power", "bright", "ct", "rgb", "color_mode", "sat"]
    log_event("Fetching live state via get_prop", "info")
    ok, result = send_command("get_prop", props)
    if not ok:
        fallback_props = ["power", "bright", "rgb", "color_mode", "sat"]
        log_event(
            f"State fetch with ct failed, retrying without ct: {result}",
            "warning",
        )
        fallback_ok, fallback_result = send_command("get_prop", fallback_props)
        if not fallback_ok:
            log_event(f"State fetch failed: {fallback_result}", "error")
            record_connection(False)
            return {"error": fallback_result}
        props = fallback_props
        result = fallback_result
    state: Dict[str, Any] = {}
    for prop, value in zip(props, result):
        if prop in {"bright", "ct", "rgb", "color_mode", "sat"}:
            try:
                state[prop] = int(value)
                continue
            except (TypeError, ValueError):
                pass
        state[prop] = value
    state["raw"] = result
    record_connection(True)
    log_event(
        "State snapshot: "
        f"power={state.get('power')}, bright={state.get('bright')}, "
        f"ct={state.get('ct')}, rgb={state.get('rgb')}",
        "state",
    )
    return state


def refresh_state() -> Dict[str, Any]:
    state = query_device_state()
    with STATE_CACHE_LOCK:
        STATE_CACHE.clear()
        STATE_CACHE.update(state)
        global STATE_CACHE_TS
        STATE_CACHE_TS = datetime.now(timezone.utc)
    return state


def fetch_state() -> Dict[str, Any]:
    with STATE_CACHE_LOCK:
        if STATE_CACHE:
            return STATE_CACHE.copy()
    return refresh_state()


@app.get("/")
def index():
    state = fetch_state()
    connected = state.get("error") is None
    connection_history = list(CONNECTION_HISTORY)
    current_power = state.get("power") if isinstance(state, dict) else None
    brightness_value = state.get("bright") if isinstance(state, dict) else None
    temperature_value = state.get("ct") if isinstance(state, dict) else None
    color_hex = rgb_int_to_hex(state.get("rgb")) if not state.get("error") else "#ffffff"
    color_components = rgb_components_text(state.get("rgb")) if not state.get("error") else "R 0 · G 0 · B 0"
    mode_label = color_mode_label(state.get("color_mode")) if not state.get("error") else "--"
    light_mode = infer_light_mode_from_state(state) if not state.get("error") else DEFAULT_LIGHT_MODE
    if not isinstance(temperature_value, int) or not (CT_MIN_K <= temperature_value <= CT_MAX_K):
        temperature_value = DEFAULT_CT_K
    with STATE_CACHE_LOCK:
        updated_at = STATE_CACHE_TS.isoformat() if STATE_CACHE_TS else None
    return render_template(
        "index.html",
        state=state,
        device_ip=DEVICE_IP,
        device_model=DEVICE_MODEL,
        discovery=LATEST_DISCOVERY,
        connected=connected,
        connection_history=connection_history,
        discovery_history=list(DISCOVERY_HISTORY),
        command_history=list(COMMAND_HISTORY),
        current_power=current_power or "off",
        brightness_value=brightness_value or 50,
        temperature_value=temperature_value,
        color_hex=color_hex,
        color_components=color_components,
        mode_label=mode_label,
        light_mode=light_mode,
        ct_min=CT_MIN_K,
        ct_max=CT_MAX_K,
        default_presets=DEFAULT_PRESETS,
        state_updated=updated_at,
    )


@app.get("/logs")
def stream_logs():
    with LOG_LOCK:
        entries = list(LOG_HISTORY)
    return jsonify(entries)


@app.get("/logs/export")
def export_logs():
    with LOG_LOCK:
        entries = list(LOG_HISTORY)
    payload = json.dumps(entries, indent=2)
    response = app.response_class(
        payload, mimetype="application/json", headers={"Content-Disposition": "attachment; filename=miot-log.json"}
    )
    return response


@app.get("/state")
@app.get("/state/")
def state_snapshot():
    with STATE_CACHE_LOCK:
        state_copy = dict(STATE_CACHE)
        updated = STATE_CACHE_TS.isoformat() if STATE_CACHE_TS else None
    history = list(CONNECTION_HISTORY)
    connected = bool(state_copy) and not state_copy.get("error")
    discovery = list(DISCOVERY_HISTORY)
    commands = list(COMMAND_HISTORY)
    return jsonify(
        {
            "state": state_copy,
            "connected": connected,
            "history": history,
            "updated": updated,
            "discovery": discovery,
            "commands": commands,
        }
    )


def _is_async_request() -> bool:
    return (
        request.headers.get("X-Requested-With") == "XMLHttpRequest"
        or request.accept_mimetypes.best == "application/json"
    )


@app.errorhandler(404)
def not_found(_error):
    path = request.path
    method = request.method
    log_event(f"[HTTP] 404 {method} {path}", "warning")
    if _is_async_request():
        return jsonify({"success": False, "error": f"HTTP 404 ({method} {path})"}), 404
    return jsonify({"error": "not found", "path": path}), 404


@app.post("/command")
@app.post("/command/")
def handle_command():
    async_request = _is_async_request()
    action = request.form.get("action")
    value = request.form.get("value")
    log_event(f"UI action received: {action} value={value}", "info")

    if action == "power_toggle":
        target = request.form.get("target", "on")
        success, response = send_command("set_power", [target])
        if success:
            state = refresh_state()
        else:
            state = fetch_state()
            flash(("danger", f"set_power failed: {response}"))
        if async_request:
            message = "Power updated" if success else f"set_power failed: {response}"
            return (
                jsonify(
                    {
                        "success": success,
                        "action": action,
                        "message": message,
                        "response": response,
                        "state": state,
                    }
                ),
                200 if success else 500,
            )
        return redirect(url_for("index"))

    if action == "light_tune":
        brightness = request.form.get("brightness")
        temperature = request.form.get("temperature") or request.form.get("ct")
        color_hex = (request.form.get("color") or request.form.get("color_value") or "").strip()
        requested_mode = request.form.get("light_mode")
        if requested_mode:
            light_mode = resolve_light_mode(requested_mode)
        else:
            light_mode = "color" if color_hex else DEFAULT_LIGHT_MODE
        overall_success = True
        last_response: Any = None
        errors: List[str] = []
        command_results: List[Dict[str, Any]] = []
        brightness_value, brightness_error = parse_bounded_int(
            brightness, 1, 100, "brightness"
        )
        if brightness not in (None, ""):
            if brightness_error:
                success, response = False, brightness_error
            else:
                success, response = send_command("set_bright", [brightness_value])
            command_results.append(
                {
                    "method": "set_bright",
                    "success": success,
                    "response": response,
                }
            )
            overall_success = overall_success and success
            last_response = response
            if not success:
                errors.append(f"set_bright failed: {response}")
                flash(("danger", f"set_bright failed: {response}"))

        if light_mode == "temperature":
            temperature_value, temperature_error = parse_bounded_int(
                temperature, CT_MIN_K, CT_MAX_K, "temperature"
            )
            if temperature not in (None, ""):
                if temperature_error:
                    success, response = False, temperature_error
                else:
                    success, response = send_command("set_ct_abx", [temperature_value])
                command_results.append(
                    {
                        "method": "set_ct_abx",
                        "success": success,
                        "response": response,
                    }
                )
                overall_success = overall_success and success
                last_response = response
                if not success:
                    errors.append(f"set_ct_abx failed: {response}")
                    flash(("danger", f"set_ct_abx failed: {response}"))
        else:
            if color_hex:
                rgb = color_hex.lstrip("#")
                if len(rgb) == 6:
                    try:
                        rgb_value = (int(rgb[0:2], 16) << 16) + (
                            int(rgb[2:4], 16) << 8
                        ) + int(rgb[4:6], 16)
                        success, response = send_command("set_rgb", [rgb_value])
                    except ValueError:
                        success, response = False, f"Invalid color value: {color_hex}"
                    command_results.append(
                        {
                            "method": "set_rgb",
                            "success": success,
                            "response": response,
                        }
                    )
                    overall_success = overall_success and success
                    last_response = response
                    if not success:
                        errors.append(f"set_rgb failed: {response}")
                        flash(("danger", f"set_rgb failed: {response}"))
                else:
                    overall_success = False
                    invalid_message = f"Invalid color value: {color_hex}"
                    errors.append(invalid_message)
                    command_results.append(
                        {
                            "method": "set_rgb",
                            "success": False,
                            "response": invalid_message,
                        }
                    )
                    flash(("danger", invalid_message))
        if overall_success and last_response is not None:
            log_event(
                f"[UI] Light tune applied ({light_mode}): {last_response}",
                "success",
            )
            state = refresh_state()
        else:
            state = fetch_state()

        if async_request:
            if not command_results:
                return (
                    jsonify(
                        {
                            "success": False,
                            "action": action,
                            "message": "No tune values were provided",
                            "errors": ["No tune values were provided"],
                            "state": state,
                        }
                    ),
                    400,
                )

            message = "Light tune applied" if overall_success else "; ".join(errors) or "Light tune failed"
            return (
                jsonify(
                    {
                        "success": overall_success,
                        "action": action,
                        "mode": light_mode,
                        "message": message,
                        "errors": errors,
                        "results": command_results,
                        "state": state,
                    }
                ),
                200 if overall_success else 500,
            )
        return redirect(url_for("index"))

    log_event(f"Ignoring unknown action: {action}", "warning")
    if async_request:
        return jsonify({"success": False, "error": "Unknown action"}), 400
    flash(("warning", "Unknown action"))
    return redirect(url_for("index"))


@app.post("/discover")
def trigger_discovery():
    global LATEST_DISCOVERY
    log_event("Starting UDP discovery request from UI", "info")
    with MIOT_OP_LOCK:
        LATEST_DISCOVERY = handshake_discover(
            DEVICE_IP,
            prefer_broadcast=True,
        )
    for attempt in LATEST_DISCOVERY.get("attempts", []):
        status = attempt.get("status", "unknown")
        duration = attempt.get("duration_ms", "?")
        level = (
            "success"
            if status == "ok"
            else "warning"
            if status == "timeout"
            else "error"
        )
        detail = (
            f"[Discovery] {attempt.get('transport')} -> {status} ({duration} ms)"
        )
        if attempt.get("error"):
            detail += f": {attempt['error']}"
        log_event(detail, level)
        DISCOVERY_HISTORY.append(
            {
                "transport": attempt.get("transport"),
                "status": attempt.get("status"),
                "duration_ms": attempt.get("duration_ms"),
                "ts": attempt.get("ts"),
            }
        )
    category = "success" if LATEST_DISCOVERY.get("status") == "ok" else "danger"
    message = (
        f"Discovery ok: token {LATEST_DISCOVERY.get('token')}"
        if category == "success"
        else f"Discovery failed: {LATEST_DISCOVERY.get('error')}"
    )
    log_event(
        f"Discovery result ({LATEST_DISCOVERY.get('transport')}): {message}",
        "success" if category == "success" else "error",
    )
    flash((category, message))
    return redirect(url_for("index"))


@app.post("/api/send")
@app.post("/api/send/")
def api_send():
    payload = request.get_json(force=True, silent=True) or {}
    method = payload.get("method")
    params = payload.get("params", [])
    if not method:
        return jsonify({"error": "method is required"}), 400
    log_event(f"[API] {method} {params}", "info")
    success, response = send_command(method, params)
    if success:
        log_event(f"[API] success {method}: {response}", "success")
    else:
        log_event(f"[API] failure {method}: {response}", "error")
    status = 200 if success else 500
    return jsonify({"success": success, "response": response}), status


@app.post("/diagnostics/run")
def run_diagnostics():
    payload = request.get_json(silent=True) or {}
    timeout = int(
        payload.get("timeout")
        or request.form.get("timeout", os.getenv("MIOT_HANDSHAKE_TIMEOUT", "5"))
    )
    log_event(f"Running diagnostics (timeout={timeout})", "info")

    result_queue: "queue.Queue[Dict[str, Any]]" = queue.Queue()
    thread = threading.Thread(
        target=diagnostics_worker, args=(timeout, result_queue), daemon=True
    )
    thread.start()

    def stream():
        while True:
            item = result_queue.get()
            yield json.dumps(item) + "\n"
            if item.get("stage") == "done":
                break

    return Response(
        stream_with_context(stream()),
        mimetype="application/x-ndjson",
    )


@app.post("/reconnect")
@app.post("/reconnect/")
def reconnect():
    async_request = _is_async_request()
    log_event("Manual reconnect requested", "warning")
    with MIOT_OP_LOCK:
        clear_session()
        reset_device_instance()
        device = get_device()
        success = prime_device_handshake(
            device, force=True, reason="manual reconnect"
        )
    if success:
        state = refresh_state()
        message = "Device reconnected successfully."
        flash(("success", "Device reconnected successfully."))
    else:
        state = fetch_state()
        message = "Reconnect failed. Check the bulb's power/network."
        flash(("danger", "Reconnect failed. Check the bulb's power/network."))
    if async_request:
        return (
            jsonify(
                {
                    "success": success,
                    "message": message,
                    "state": state,
                }
            ),
            200 if success else 500,
        )
    return redirect(url_for("index"))

start_background_poller()


if __name__ == "__main__":
    port = int(os.getenv("PORT", "8000"))
    app.run(host="0.0.0.0", port=port, debug=os.getenv("FLASK_DEBUG") == "1")
