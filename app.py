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
    render_template_string,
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
    return render_template_string(
        TEMPLATE,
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


TEMPLATE = """
<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="utf-8" />
    <meta name="viewport" content="width=device-width, initial-scale=1" />
    <title>Bulb Controller</title>
    <style>
        :root {
            --bg-1: #f3ecdd;
            --bg-2: #e6dcc7;
            --shell: #f8f2e6;
            --shell-edge: #d4c8ae;
            --panel: #fffaf1;
            --ink: #20303c;
            --muted: #5f6f7a;
            --accent: #ff8d2e;
            --accent-deep: #dd6900;
            --good: #2ca16e;
            --bad: #d24f43;
            --warn: #c9892e;
            --shadow: 0 24px 50px rgba(62, 47, 20, 0.22);
        }
        * {
            box-sizing: border-box;
        }
        body {
            margin: 0;
            min-height: 100vh;
            background:
                radial-gradient(circle at 12% 14%, rgba(255, 173, 92, 0.28), transparent 34%),
                radial-gradient(circle at 88% 90%, rgba(245, 215, 120, 0.24), transparent 35%),
                linear-gradient(160deg, var(--bg-1), var(--bg-2));
            color: var(--ink);
            font-family: "Avenir Next", "Nunito Sans", "Trebuchet MS", sans-serif;
            line-height: 1.5;
            display: flex;
            flex-direction: column;
            overflow-x: hidden;
        }
        .app-header {
            text-align: left;
            padding: 0.35rem 0.2rem 0.15rem;
        }
        .eyebrow {
            margin: 0;
            font-size: 0.69rem;
            font-weight: 760;
            letter-spacing: 0.13em;
            color: var(--muted);
            text-transform: uppercase;
        }
        .app-header h1 {
            margin: 0.1rem 0 0.08rem;
            font-size: clamp(1.22rem, 5vw, 1.6rem);
            font-weight: 760;
            letter-spacing: -0.02em;
        }
        .subhead {
            margin: 0.06rem 0 0;
            color: var(--muted);
            font-size: 0.78rem;
        }
        .layout {
            width: min(440px, 100% - 1.2rem);
            margin: 0 auto;
            padding: 0.2rem 0 1.35rem;
        }
        .flashes {
            display: grid;
            gap: 0.45rem;
            margin-bottom: 0.7rem;
        }
        .flash {
            border-radius: 12px;
            padding: 0.62rem 0.8rem;
            font-size: 0.88rem;
            border: 1px solid #d7c59f;
            background: #fff2d8;
            color: #5a421f;
        }
        .flash.success {
            border-color: #86cda7;
            background: #e7fff0;
            color: #165838;
        }
        .flash.danger {
            border-color: #e4a6a0;
            background: #fff0ef;
            color: #7f2c26;
        }
        .remote-shell {
            position: relative;
            background: linear-gradient(180deg, var(--shell), #efe5d2);
            border: 1px solid var(--shell-edge);
            border-radius: 34px;
            box-shadow: var(--shadow);
            padding: 1rem 0.95rem 1.05rem;
            overflow: hidden;
        }
        .remote-shell::before {
            content: "";
            position: absolute;
            inset: 0;
            pointer-events: none;
            background:
                radial-gradient(circle at 50% 6%, rgba(255, 255, 255, 0.9), transparent 32%),
                linear-gradient(120deg, rgba(255, 255, 255, 0.2), transparent 35%);
        }
        .remote-inner {
            position: relative;
            z-index: 1;
            display: grid;
            gap: 0.85rem;
        }
        .status-row {
            display: flex;
            align-items: center;
            justify-content: space-between;
            gap: 0.8rem;
            background: rgba(255, 255, 255, 0.7);
            border: 1px solid rgba(151, 132, 102, 0.25);
            border-radius: 16px;
            padding: 0.6rem 0.72rem;
        }
        .status-main {
            display: flex;
            align-items: center;
            gap: 0.55rem;
            min-width: 0;
        }
        .status-dot {
            width: 0.8rem;
            height: 0.8rem;
            border-radius: 50%;
            background: var(--bad);
            box-shadow: 0 0 0 4px rgba(210, 79, 67, 0.15);
            transition: all 0.2s ease;
            flex-shrink: 0;
        }
        .status-dot.online {
            background: var(--good);
            box-shadow: 0 0 0 4px rgba(44, 161, 110, 0.15);
        }
        .status-text {
            display: grid;
            line-height: 1.15;
        }
        .status-text span {
            font-size: 0.68rem;
            letter-spacing: 0.14em;
            text-transform: uppercase;
            color: var(--muted);
            font-weight: 700;
        }
        .status-text strong {
            font-size: 0.95rem;
            font-weight: 760;
            white-space: nowrap;
            overflow: hidden;
            text-overflow: ellipsis;
        }
        .ip-pill {
            font-size: 0.73rem;
            font-weight: 700;
            letter-spacing: 0.05em;
            color: #4d5b64;
            background: rgba(230, 222, 205, 0.84);
            border: 1px solid rgba(146, 123, 92, 0.28);
            border-radius: 999px;
            padding: 0.24rem 0.55rem;
            white-space: nowrap;
        }
        .power-wrap {
            display: flex;
            justify-content: center;
            padding: 0.32rem 0 0.18rem;
        }
        .power-button {
            width: 148px;
            height: 148px;
            border-radius: 50%;
            border: 0;
            cursor: pointer;
            background: linear-gradient(155deg, #fffdf9, #eadcc0);
            color: var(--ink);
            box-shadow:
                inset 0 7px 14px rgba(255, 255, 255, 0.88),
                inset 0 -8px 14px rgba(149, 126, 90, 0.22),
                0 12px 24px rgba(106, 85, 53, 0.25);
            display: grid;
            place-content: center;
            gap: 0.2rem;
            transition: transform 0.12s ease, filter 0.2s ease;
        }
        .power-button:hover {
            filter: brightness(1.02);
        }
        .power-button:active {
            transform: scale(0.97);
        }
        .power-button .glyph {
            font-size: 2.1rem;
            line-height: 1;
            color: #6b7380;
            transition: color 0.2s ease;
        }
        .power-button .label {
            font-size: 0.73rem;
            letter-spacing: 0.12em;
            text-transform: uppercase;
            font-weight: 760;
            color: #64727c;
        }
        .power-button.is-on {
            background: linear-gradient(155deg, #fff4e8, #f2cf9e);
        }
        .power-button.is-on .glyph,
        .power-button.is-on .label {
            color: var(--accent-deep);
        }
        .control-panel,
        .stats-grid {
            background: rgba(255, 255, 255, 0.78);
            border: 1px solid rgba(151, 132, 102, 0.25);
            border-radius: 18px;
            padding: 0.74rem 0.8rem;
        }
        .panel-title {
            margin: 0;
            font-size: 0.73rem;
            letter-spacing: 0.16em;
            text-transform: uppercase;
            color: var(--muted);
            font-weight: 780;
        }
        .brightness-row {
            display: flex;
            justify-content: space-between;
            align-items: baseline;
            margin-top: 0.38rem;
        }
        .brightness-row strong {
            font-size: 1.5rem;
            line-height: 1;
            letter-spacing: -0.03em;
        }
        .brightness-row span {
            font-size: 0.86rem;
            color: var(--muted);
            font-weight: 650;
        }
        .slider-wrap {
            margin-top: 0.35rem;
        }
        input[type="range"] {
            width: 100%;
            appearance: none;
            height: 8px;
            border-radius: 999px;
            background: linear-gradient(90deg, #f4c784, #f49d41);
            outline: none;
        }
        input[type="range"]::-webkit-slider-thumb {
            appearance: none;
            width: 24px;
            height: 24px;
            border-radius: 50%;
            background: #fffefb;
            border: 2px solid #d87b1d;
            box-shadow: 0 3px 8px rgba(100, 66, 24, 0.28);
            cursor: pointer;
        }
        input[type="range"]::-moz-range-thumb {
            width: 24px;
            height: 24px;
            border-radius: 50%;
            background: #fffefb;
            border: 2px solid #d87b1d;
            box-shadow: 0 3px 8px rgba(100, 66, 24, 0.28);
            cursor: pointer;
        }
        .mode-switch {
            margin-top: 0.68rem;
            display: grid;
            grid-template-columns: repeat(2, minmax(0, 1fr));
            gap: 0.35rem;
        }
        .mode-btn {
            border: 1px solid rgba(127, 107, 78, 0.45);
            background: rgba(245, 237, 223, 0.88);
            color: #40505c;
            border-radius: 11px;
            padding: 0.46rem 0.55rem;
            font-size: 0.8rem;
            font-weight: 760;
            letter-spacing: 0.02em;
            cursor: pointer;
            transition: background 0.15s ease, color 0.15s ease;
        }
        .mode-btn.active {
            background: linear-gradient(135deg, #f7c26b, #ef8f27);
            color: #2d1d04;
            border-color: rgba(187, 118, 36, 0.6);
        }
        .tune-block {
            margin-top: 0.66rem;
            display: grid;
            gap: 0.45rem;
        }
        .tune-head {
            display: flex;
            align-items: center;
            justify-content: space-between;
            gap: 0.7rem;
        }
        .tune-head label {
            font-size: 0.73rem;
            text-transform: uppercase;
            letter-spacing: 0.12em;
            color: var(--muted);
            font-weight: 760;
        }
        .tune-head span {
            font-size: 0.8rem;
            color: #445660;
            font-weight: 700;
        }
        #temperature-slider {
            background: linear-gradient(90deg, #e67c1d, #e7bc3f 47%, #dde8ff);
        }
        .color-chip {
            width: 32px;
            height: 32px;
            border-radius: 50%;
            border: 2px solid rgba(255, 255, 255, 0.92);
            box-shadow: 0 3px 8px rgba(95, 75, 44, 0.34);
            background: {{ color_hex }};
        }
        input[type="color"] {
            width: 100%;
            height: 2.6rem;
            border-radius: 11px;
            border: 1px solid rgba(132, 109, 76, 0.45);
            background: #fff;
            padding: 0.22rem;
            cursor: pointer;
        }
        .preset-head {
            margin-top: 0.6rem;
            display: flex;
            align-items: center;
            justify-content: space-between;
            gap: 0.6rem;
        }
        .preset-head span {
            font-size: 0.73rem;
            text-transform: uppercase;
            letter-spacing: 0.12em;
            color: var(--muted);
            font-weight: 760;
        }
        .preset-edit-btn {
            padding: 0.28rem 0.62rem;
            font-size: 0.72rem;
        }
        .preset-edit-btn.is-editing {
            border-color: rgba(187, 118, 36, 0.7);
            color: #7d4200;
            background: rgba(255, 229, 193, 0.96);
        }
        .preset-grid {
            margin-top: 0.45rem;
            display: grid;
            grid-template-columns: repeat(2, minmax(0, 1fr));
            gap: 0.44rem;
        }
        .preset-btn {
            min-height: 58px;
            border-radius: 12px;
            border: 2px solid rgba(255, 255, 255, 0.92);
            background: linear-gradient(135deg, var(--swatch), #fffdf8);
            cursor: pointer;
            box-shadow: 0 2px 5px rgba(89, 68, 40, 0.25);
            transition: transform 0.12s ease;
            padding: 0.42rem 0.5rem;
            display: grid;
            align-content: center;
            justify-items: start;
            text-align: left;
            color: #24343f;
        }
        .preset-btn:active {
            transform: scale(0.92);
        }
        .preset-btn.editing {
            border-color: rgba(196, 123, 38, 0.78);
            box-shadow: 0 0 0 2px rgba(231, 170, 91, 0.25);
        }
        .preset-name {
            font-size: 0.82rem;
            font-weight: 760;
            line-height: 1.2;
        }
        .preset-meta {
            font-size: 0.67rem;
            font-weight: 650;
            color: #4f5e67;
            line-height: 1.2;
        }
        .preset-hint {
            margin: 0.42rem 0 0;
            font-size: 0.76rem;
            color: #5a6972;
            min-height: 1.1rem;
        }
        .apply-btn {
            margin-top: 0.72rem;
            width: 100%;
            border: 0;
            border-radius: 13px;
            padding: 0.74rem 0.8rem;
            font-size: 0.95rem;
            font-weight: 760;
            letter-spacing: 0.02em;
            background: linear-gradient(135deg, var(--accent), var(--accent-deep));
            color: #fffaf2;
            cursor: pointer;
            box-shadow: 0 6px 14px rgba(146, 76, 13, 0.34);
        }
        .stats-grid {
            display: grid;
            grid-template-columns: repeat(3, minmax(0, 1fr));
            gap: 0.55rem;
        }
        .stat {
            background: rgba(239, 228, 206, 0.65);
            border: 1px solid rgba(145, 122, 87, 0.3);
            border-radius: 12px;
            padding: 0.42rem 0.5rem;
            min-height: 64px;
            display: grid;
            align-content: center;
        }
        .stat span {
            font-size: 0.66rem;
            font-weight: 760;
            letter-spacing: 0.12em;
            color: var(--muted);
            text-transform: uppercase;
        }
        .stat strong {
            font-size: 0.95rem;
            margin-top: 0.18rem;
            line-height: 1.2;
            word-break: break-word;
        }
        .inline-note {
            margin: 0.08rem 0 0;
            min-height: 0;
            color: var(--muted);
            font-size: 0.74rem;
            font-weight: 680;
        }
        .inline-note.error {
            color: #8b2f28;
        }
        .utility-row {
            display: flex;
            justify-content: space-between;
            align-items: center;
            margin-top: 0.55rem;
        }
        .utility-row span {
            font-size: 0.68rem;
            text-transform: uppercase;
            letter-spacing: 0.11em;
            color: var(--muted);
            font-weight: 760;
        }
        .utility-btn {
            border: 1px solid rgba(127, 107, 78, 0.52);
            background: rgba(245, 238, 225, 0.95);
            color: #34424b;
            border-radius: 999px;
            padding: 0.4rem 0.74rem;
            font-size: 0.78rem;
            font-weight: 760;
            cursor: pointer;
        }
        .toast {
            position: fixed;
            left: 50%;
            bottom: 1rem;
            transform: translateX(-50%);
            width: min(420px, calc(100% - 1.2rem));
            border-radius: 12px;
            padding: 0.7rem 0.85rem;
            font-size: 0.88rem;
            font-weight: 700;
            color: #fdfcf8;
            background: rgba(47, 61, 70, 0.95);
            box-shadow: 0 10px 24px rgba(33, 45, 52, 0.34);
            transition: opacity 0.2s ease, transform 0.2s ease;
            opacity: 1;
            z-index: 30;
        }
        .toast.ok {
            background: rgba(31, 129, 87, 0.94);
        }
        .toast.warn {
            background: rgba(173, 121, 29, 0.95);
        }
        .toast.error {
            background: rgba(174, 63, 55, 0.95);
        }
        .toast.hidden {
            opacity: 0;
            transform: translate(-50%, 10px);
            pointer-events: none;
        }
        footer {
            text-align: center;
            padding: 0.15rem 0 0.8rem;
            font-size: 0.68rem;
            color: #7a8790;
            letter-spacing: 0.04em;
            text-transform: uppercase;
            font-weight: 700;
        }
        @media (min-width: 720px) {
            .layout {
                width: min(520px, calc(100% - 2rem));
            }
            .remote-shell {
                border-radius: 32px;
                padding: 1rem;
            }
            .power-button {
                width: 154px;
                height: 154px;
            }
        }
        @media (max-width: 420px) {
            .remote-shell {
                border-radius: 26px;
                padding: 0.8rem 0.74rem 0.9rem;
            }
            .power-button {
                width: 132px;
                height: 132px;
            }
            .preset-grid {
                gap: 0.35rem;
            }
            .stats-grid {
                grid-template-columns: repeat(2, minmax(0, 1fr));
            }
            .stat strong {
                font-size: 0.84rem;
            }
        }
        .hidden {
            display: none;
        }
    </style>
</head>
<body>
    <header class="app-header">
        <p class="eyebrow">Smart Home</p>
        <h1>Bulb Controller</h1>
        <p class="subhead">{{ device_ip }}</p>
    </header>

    <main class="layout">
        {% with flash_messages = get_flashed_messages(with_categories=true) %}
            {% if flash_messages %}
                <div class="flashes">
                    {% for category, message in flash_messages %}
                        {% if message is sequence and message is not string %}
                            <div class="flash {{ message[0] }}">{{ message[1] }}</div>
                        {% else %}
                            <div class="flash {{ category }}">{{ message }}</div>
                        {% endif %}
                    {% endfor %}
                </div>
            {% endif %}
        {% endwith %}

        <section class="remote-shell">
            <div class="remote-inner">
                <div class="status-row">
                    <div class="status-main">
                        <span id="status-dot" class="status-dot {{ 'online' if connected else '' }}"></span>
                        <div class="status-text">
                            <span>Status</span>
                            <strong id="connection-state">{{ 'Online' if connected else 'Offline' }}</strong>
                        </div>
                    </div>
                    <span class="ip-pill">{{ 'LAN' if connected else 'Retrying' }}</span>
                </div>

                <div class="power-wrap">
                    <form id="power-form" method="post" action="{{ url_for('handle_command') }}" data-async="true" data-action-label="Power">
                        <input type="hidden" name="action" value="power_toggle" />
                        <input type="hidden" id="power-target" name="target" value="{{ 'off' if current_power == 'on' else 'on' }}" />
                        <button id="power-button" class="power-button {{ 'is-on' if current_power == 'on' else '' }}" type="submit">
                            <span class="glyph">&#x23FB;</span>
                            <span id="power-button-label" class="label">{{ 'On' if current_power == 'on' else 'Off' }}</span>
                        </button>
                    </form>
                </div>

                <div class="control-column">
                    <form id="tune-form" class="control-panel" method="post" action="{{ url_for('handle_command') }}" data-async="true" data-action-label="Apply">
                        <input type="hidden" name="action" value="light_tune" />
                        <p class="panel-title">Brightness</p>
                        <div class="brightness-row">
                            <strong id="brightness-value">{{ brightness_value }}</strong>
                            <span>%</span>
                        </div>
                        <div class="slider-wrap">
                            <input
                                type="range"
                                id="brightness-slider"
                                min="1"
                                max="100"
                                name="brightness"
                                value="{{ brightness_value }}"
                            />
                        </div>

                        <input type="hidden" id="light-mode" name="light_mode" value="{{ light_mode }}" />
                        <div class="mode-switch">
                            <button type="button" class="mode-btn {{ 'active' if light_mode == 'temperature' else '' }}" data-mode="temperature">Temp</button>
                            <button type="button" class="mode-btn {{ 'active' if light_mode == 'color' else '' }}" data-mode="color">Color</button>
                        </div>

                        <div id="temperature-block" class="tune-block {{ '' if light_mode == 'temperature' else 'hidden' }}">
                            <div class="tune-head">
                                <label for="temperature-slider">Temperature</label>
                                <span id="temperature-value">{{ temperature_value }} K</span>
                            </div>
                            <div class="slider-wrap">
                                <input
                                    type="range"
                                    id="temperature-slider"
                                    min="{{ ct_min }}"
                                    max="{{ ct_max }}"
                                    step="50"
                                    name="temperature"
                                    value="{{ temperature_value }}"
                                />
                            </div>
                        </div>

                        <div id="color-block" class="tune-block {{ '' if light_mode == 'color' else 'hidden' }}">
                            <div class="tune-head">
                                <label for="color-picker">Color</label>
                                <span id="color-chip" class="color-chip"></span>
                            </div>
                            <input type="color" id="color-picker" name="color" value="{{ color_hex }}" />
                            <input type="hidden" id="color-value" name="color_value" value="{{ color_hex }}" />
                        </div>

                        <div class="preset-head">
                            <span>Presets</span>
                            <button type="button" id="preset-edit-toggle" class="utility-btn preset-edit-btn">Edit</button>
                        </div>
                        <div id="preset-grid" class="preset-grid"></div>
                        <p id="preset-hint" class="preset-hint">Tap preset, then apply.</p>
                        <button class="apply-btn" type="submit">Apply</button>
                    </form>

                    <div class="stats-grid">
                        <div class="stat">
                            <span>Mode</span>
                            <strong id="mode-value">{{ mode_label if not state.error else '--' }}</strong>
                        </div>
                        <div class="stat">
                            <span>Temp</span>
                            <strong id="ct-value">{{ (state.ct ~ ' K') if (not state.error and state.ct is not none) else '--' }}</strong>
                        </div>
                        <div class="stat">
                            <span>Updated</span>
                            <strong id="last-updated">{{ state_updated or 'Waiting' }}</strong>
                        </div>
                    </div>

                    <p id="inline-note" class="inline-note {{ 'error' if state.error else '' }}">
                        {{ state.error if state.error else '' }}
                    </p>

                    <div class="utility-row">
                        <span>Tools</span>
                        <form id="reconnect-form" method="post" action="{{ url_for('reconnect') }}" data-async="true" data-action-label="Reconnect">
                            <button type="submit" class="utility-btn">Reconnect</button>
                        </form>
                    </div>
                </div>
            </div>
        </section>
    </main>

    <div id="toast" class="toast hidden">
        <span id="toast-text">Ready</span>
    </div>

    <footer>Local Control</footer>

    <script>
        const initialStateData = {{ {"state": state, "connected": connected, "updated": state_updated}|tojson }};
        const defaultPresets = {{ default_presets|tojson }};
        const ctMin = Number({{ ct_min|tojson }});
        const ctMax = Number({{ ct_max|tojson }});
        const statusDot = document.getElementById("status-dot");
        const connectionState = document.getElementById("connection-state");
        const ipPill = document.querySelector(".ip-pill");
        const powerButton = document.getElementById("power-button");
        const powerTarget = document.getElementById("power-target");
        const powerButtonLabel = document.getElementById("power-button-label");
        const brightnessSlider = document.getElementById("brightness-slider");
        const brightnessValue = document.getElementById("brightness-value");
        const lightModeField = document.getElementById("light-mode");
        const modeButtons = document.querySelectorAll(".mode-btn");
        const temperatureBlock = document.getElementById("temperature-block");
        const colorBlock = document.getElementById("color-block");
        const temperatureSlider = document.getElementById("temperature-slider");
        const temperatureValue = document.getElementById("temperature-value");
        const colorPicker = document.getElementById("color-picker");
        const colorValueField = document.getElementById("color-value");
        const colorChip = document.getElementById("color-chip");
        const presetGrid = document.getElementById("preset-grid");
        const presetHint = document.getElementById("preset-hint");
        const presetEditToggle = document.getElementById("preset-edit-toggle");
        const modeValue = document.getElementById("mode-value");
        const ctValue = document.getElementById("ct-value");
        const lastUpdated = document.getElementById("last-updated");
        const inlineNote = document.getElementById("inline-note");
        const tuneForm = document.getElementById("tune-form");
        const toast = document.getElementById("toast");
        const toastText = document.getElementById("toast-text");
        const presetStorageKey = "miot-presets-v2:" + {{ device_model|tojson }};
        const FAST_POLL_MS = 2200;
        const NORMAL_POLL_MS = 6500;
        let pollTimer = null;
        let toastTimer = null;
        let lastConnected = Boolean(initialStateData.connected);
        let isSubmitting = false;
        let presetEditMode = false;
        let presets = [];

        function showToast(text, tone = "info", duration = 1500) {
            if (!toast || !toastText) return;
            toastText.textContent = text;
            toast.classList.remove("hidden", "ok", "warn", "error");
            if (tone === "ok") toast.classList.add("ok");
            if (tone === "warn") toast.classList.add("warn");
            if (tone === "error") toast.classList.add("error");
            if (toastTimer) clearTimeout(toastTimer);
            toastTimer = setTimeout(() => {
                toast.classList.add("hidden");
            }, Math.max(duration, 800));
        }

        function clampNumber(value, min, max, fallback) {
            const parsed = Number(value);
            if (!Number.isFinite(parsed)) return fallback;
            if (parsed < min) return min;
            if (parsed > max) return max;
            return Math.round(parsed);
        }

        function toHex(value) {
            if (typeof value === "number") {
                return `#${value.toString(16).padStart(6, "0")}`;
            }
            if (typeof value === "string") {
                if (value.startsWith("#") && value.length >= 7) return value.slice(0, 7);
                const parsed = Number(value);
                if (!Number.isNaN(parsed)) {
                    return `#${parsed.toString(16).padStart(6, "0")}`;
                }
            }
            return "#ffffff";
        }

        function modeLabel(rawValue) {
            const parsed = Number(rawValue);
            if (!Number.isFinite(parsed)) return "--";
            if (parsed === 2) return "Color Temp";
            if (parsed === 1) return "Color";
            return String(parsed);
        }

        function formatUpdated(value) {
            if (!value) return "Waiting";
            const date = new Date(value);
            if (!date.getTime()) return String(value);
            return date.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" });
        }

        function kelvinToPreviewHex(value) {
            const k = clampNumber(value, ctMin, ctMax, Math.round((ctMin + ctMax) / 2));
            const ratio = (k - ctMin) / Math.max(ctMax - ctMin, 1);
            const warm = [230, 124, 29];
            const cool = [221, 232, 255];
            const r = Math.round(warm[0] + (cool[0] - warm[0]) * ratio);
            const g = Math.round(warm[1] + (cool[1] - warm[1]) * ratio);
            const b = Math.round(warm[2] + (cool[2] - warm[2]) * ratio);
            return `#${r.toString(16).padStart(2, "0")}${g.toString(16).padStart(2, "0")}${b.toString(16).padStart(2, "0")}`;
        }

        function setConnectionState(connected) {
            if (!statusDot || !connectionState) return;
            statusDot.classList.toggle("online", connected);
            connectionState.textContent = connected ? "Online" : "Offline";
            if (ipPill) ipPill.textContent = connected ? "LAN" : "Retry";
        }

        function applyPowerState(power) {
            const isOn = String(power || "").toLowerCase() === "on";
            if (powerButton) powerButton.classList.toggle("is-on", isOn);
            if (powerButtonLabel) powerButtonLabel.textContent = isOn ? "On" : "Off";
            if (powerTarget) powerTarget.value = isOn ? "off" : "on";
        }

        function applyBrightness(value, overwrite = false) {
            if (value === undefined || value === null) return;
            if (brightnessValue) brightnessValue.textContent = String(value);
            if (brightnessSlider && (overwrite || document.activeElement !== brightnessSlider)) {
                brightnessSlider.value = String(value);
            }
        }

        function applyTemperature(value, overwrite = false) {
            if (value === undefined || value === null) return;
            const temperature = clampNumber(value, ctMin, ctMax, Math.round((ctMin + ctMax) / 2));
            if (temperatureValue) temperatureValue.textContent = `${temperature} K`;
            if (temperatureSlider && (overwrite || document.activeElement !== temperatureSlider)) {
                temperatureSlider.value = String(temperature);
            }
        }

        function applyColor(value, overwrite = false) {
            const hex = toHex(value);
            if (colorChip) colorChip.style.background = hex;
            if (colorPicker && (overwrite || document.activeElement !== colorPicker)) {
                colorPicker.value = hex;
            }
            if (colorValueField) {
                colorValueField.value = hex;
            }
        }

        function setLightMode(mode) {
            const normalized = mode === "color" ? "color" : "temperature";
            if (lightModeField) lightModeField.value = normalized;
            modeButtons.forEach((button) => {
                button.classList.toggle("active", button.dataset.mode === normalized);
            });
            if (temperatureBlock) temperatureBlock.classList.toggle("hidden", normalized !== "temperature");
            if (colorBlock) colorBlock.classList.toggle("hidden", normalized !== "color");
            return normalized;
        }

        function normalizePreset(rawPreset, index) {
            const fallback = defaultPresets[index] || defaultPresets[0] || {};
            const preset = rawPreset && typeof rawPreset === "object" ? rawPreset : {};
            const mode = preset.mode === "color" ? "color" : (fallback.mode === "color" ? "color" : "temperature");
            const temperature = clampNumber(
                preset.temperature !== undefined ? preset.temperature : fallback.temperature,
                ctMin,
                ctMax,
                clampNumber(initialStateData?.state?.ct, ctMin, ctMax, Math.round((ctMin + ctMax) / 2)),
            );
            return {
                name: String(preset.name || fallback.name || `Preset ${index + 1}`).slice(0, 24),
                mode,
                brightness: clampNumber(
                    preset.brightness !== undefined ? preset.brightness : fallback.brightness,
                    1,
                    100,
                    50,
                ),
                temperature,
                color: toHex(preset.color || fallback.color || "#ffd89a"),
            };
        }

        function loadPresets() {
            const defaults = defaultPresets.map((preset, index) => normalizePreset(preset, index));
            try {
                const raw = window.localStorage.getItem(presetStorageKey);
                if (!raw) return defaults;
                const parsed = JSON.parse(raw);
                if (!Array.isArray(parsed)) return defaults;
                return defaults.map((_preset, index) => normalizePreset(parsed[index], index));
            } catch (_error) {
                return defaults;
            }
        }

        function persistPresets() {
            try {
                window.localStorage.setItem(presetStorageKey, JSON.stringify(presets));
            } catch (_error) {
                return;
            }
        }

        function applyPreset(preset) {
            setLightMode(preset.mode);
            applyBrightness(preset.brightness, true);
            if (preset.mode === "temperature") {
                applyTemperature(preset.temperature, true);
            } else {
                applyColor(preset.color, true);
            }
            if (navigator.vibrate) navigator.vibrate(8);
            showToast(`${preset.name} loaded`, "warn", 800);
        }

        function saveCurrentToPreset(index) {
            const current = presets[index];
            if (!current) return;
            const mode = lightModeField && lightModeField.value === "color" ? "color" : "temperature";
            const nextPreset = normalizePreset(
                {
                    ...current,
                    mode,
                    brightness: brightnessSlider ? brightnessSlider.value : current.brightness,
                    temperature: temperatureSlider ? temperatureSlider.value : current.temperature,
                    color: colorValueField ? colorValueField.value : current.color,
                },
                index,
            );
            presets[index] = nextPreset;
            persistPresets();
            renderPresetGrid();
            if (navigator.vibrate) navigator.vibrate(8);
            showToast(`Saved ${nextPreset.name}`, "ok", 900);
        }

        function renderPresetGrid() {
            if (!presetGrid) return;
            presetGrid.innerHTML = "";
            presets.forEach((preset, index) => {
                const button = document.createElement("button");
                button.type = "button";
                button.className = `preset-btn${presetEditMode ? " editing" : ""}`;
                button.style.setProperty(
                    "--swatch",
                    preset.mode === "temperature" ? kelvinToPreviewHex(preset.temperature) : toHex(preset.color),
                );
                button.setAttribute(
                    "aria-label",
                    `${preset.name} ${preset.mode === "temperature" ? `${preset.temperature}K` : "Color"} ${preset.brightness}%`,
                );

                const name = document.createElement("span");
                name.className = "preset-name";
                name.textContent = preset.name;
                const meta = document.createElement("span");
                meta.className = "preset-meta";
                meta.textContent = preset.mode === "temperature"
                    ? `${preset.temperature} K · ${preset.brightness}%`
                    : `Color · ${preset.brightness}%`;
                button.append(name, meta);

                button.addEventListener("click", () => {
                    if (presetEditMode) {
                        saveCurrentToPreset(index);
                    } else {
                        applyPreset(preset);
                    }
                });
                presetGrid.appendChild(button);
            });

            if (presetHint) {
                presetHint.textContent = presetEditMode
                    ? "Editing: tap a slot to save."
                    : "Tap preset, then apply.";
            }
            if (presetEditToggle) {
                presetEditToggle.classList.toggle("is-editing", presetEditMode);
                presetEditToggle.textContent = presetEditMode ? "Done" : "Edit";
            }
        }

        function renderState(payload) {
            const state = payload && payload.state ? payload.state : {};
            const connected = Boolean(payload && payload.connected) && !state.error;
            setConnectionState(connected);
            applyPowerState(state.power);
            if (!isSubmitting) {
                applyBrightness(state.bright);
                applyTemperature(state.ct);
                applyColor(state.rgb);
            }

            if (modeValue) modeValue.textContent = modeLabel(state.color_mode);
            if (ctValue) {
                const rawCt = Number(state.ct);
                ctValue.textContent = Number.isFinite(rawCt) ? `${Math.round(rawCt)} K` : "--";
            }
            if (lastUpdated) lastUpdated.textContent = formatUpdated(payload ? payload.updated : null);

            if (inlineNote) {
                if (state.error) {
                    inlineNote.textContent = state.error;
                    inlineNote.classList.add("error");
                } else {
                    inlineNote.textContent = connected ? "" : "Offline";
                    inlineNote.classList.toggle("error", !connected);
                }
            }

            lastConnected = connected;
        }

        function schedulePoll(delayMs) {
            if (pollTimer) clearTimeout(pollTimer);
            pollTimer = setTimeout(() => fetchState(false), delayMs);
        }

        function currentBaseDir() {
            const path = window.location.pathname || "/";
            if (path.endsWith("/")) return path;
            const idx = path.lastIndexOf("/");
            return idx >= 0 ? path.slice(0, idx + 1) : "/";
        }

        function uniqueCandidates(list) {
            const seen = new Set();
            const out = [];
            list.forEach((item) => {
                if (!item || seen.has(item)) return;
                seen.add(item);
                out.push(item);
            });
            return out;
        }

        async function fetchWith404Fallback(candidates, options) {
            let lastResponse = null;
            let lastUrl = candidates[0] || "";
            for (const candidate of candidates) {
                const response = await fetch(candidate, options);
                lastResponse = response;
                lastUrl = candidate;
                if (response.status !== 404) {
                    return { response, url: candidate };
                }
            }
            return { response: lastResponse, url: lastUrl };
        }

        async function fetchState(loud = false) {
            try {
                const nonce = Date.now();
                const baseDir = currentBaseDir();
                const stateCandidates = uniqueCandidates([
                    `${baseDir}state?_=${nonce}`,
                    `${baseDir}state/?_=${nonce}`,
                    `./state?_=${nonce}`,
                    `./state/?_=${nonce}`,
                    `/state?_=${nonce}`,
                    `/state/?_=${nonce}`,
                    `state?_=${nonce}`,
                    `state/?_=${nonce}`,
                ]);
                const { response } = await fetchWith404Fallback(stateCandidates, {});
                if (!response.ok) throw new Error(`HTTP ${response.status}`);
                const data = await response.json();
                renderState(data);
                if (loud) {
                    if (data.connected && !(data.state && data.state.error)) {
                        showToast("State synced", "ok", 1200);
                    } else {
                        showToast("Reconnecting...", "warn", 1200);
                    }
                }
                schedulePoll(data.connected ? NORMAL_POLL_MS : FAST_POLL_MS);
            } catch (error) {
                setConnectionState(false);
                if (inlineNote) {
                    inlineNote.textContent = "Controller lost connection. Retrying...";
                    inlineNote.classList.add("error");
                }
                showToast(error && error.message ? error.message : "Connection error", "error", 1500);
                schedulePoll(FAST_POLL_MS);
            }
        }

        async function postWithSlashFallback(url, options) {
            const baseDir = currentBaseDir();
            let segment = "";
            try {
                const parsed = new URL(url, window.location.href);
                const parts = parsed.pathname.split("/").filter(Boolean);
                segment = parts[parts.length - 1] || "";
            } catch (_error) {
                segment = "";
            }
            const fallbackSegment = segment || "command";
            const candidates = uniqueCandidates([
                url,
                `${baseDir}${fallbackSegment}/`,
                `${baseDir}${fallbackSegment}`,
                `./${fallbackSegment}/`,
                `./${fallbackSegment}`,
                `/${fallbackSegment}/`,
                `/${fallbackSegment}`,
                `${fallbackSegment}/`,
                `${fallbackSegment}`,
            ]);
            const { response, url: matchedUrl } = await fetchWith404Fallback(candidates, options);
            return { response, matchedUrl };
        }

        function attachAsyncForm(form) {
            if (!form) return;
            form.addEventListener("submit", async (event) => {
                event.preventDefault();
                const label = form.dataset.actionLabel || "Working";
                const actionUrl = form.getAttribute("action") || "";
                if (!actionUrl) {
                    showToast("Form action missing", "error", 2000);
                    return;
                }
                showToast(`${label}...`, "warn", 900);
                const payload = new FormData(form);
                isSubmitting = true;
                try {
                    const { response, matchedUrl } = await postWithSlashFallback(actionUrl, {
                        method: form.method || "POST",
                        body: payload,
                        headers: { "X-Requested-With": "XMLHttpRequest" },
                    });
                    const contentType = response.headers.get("content-type") || "";
                    const data = contentType.includes("application/json")
                        ? await response.json()
                        : null;
                    if (!response.ok || (data && data.success === false)) {
                        const message =
                            (data && (data.message || data.error))
                            || `HTTP ${response.status} (${matchedUrl || actionUrl})`;
                        throw new Error(message);
                    }
                    if (navigator.vibrate) navigator.vibrate(12);
                    await fetchState(true);
                } catch (error) {
                    const message = error && error.message ? error.message : "Command failed";
                    showToast(message, "error", 2000);
                    await fetchState(false);
                } finally {
                    isSubmitting = false;
                }
            });
        }

        if (brightnessSlider) {
            brightnessSlider.addEventListener("input", (event) => {
                applyBrightness(event.target.value, true);
            });
        }

        if (temperatureSlider) {
            temperatureSlider.addEventListener("input", (event) => {
                applyTemperature(event.target.value, true);
            });
        }

        if (colorPicker) {
            colorPicker.addEventListener("input", (event) => {
                applyColor(event.target.value, true);
            });
        }

        modeButtons.forEach((button) => {
            button.addEventListener("click", () => {
                const mode = button.dataset.mode === "color" ? "color" : "temperature";
                setLightMode(mode);
                if (navigator.vibrate) navigator.vibrate(6);
            });
        });

        if (presetEditToggle) {
            presetEditToggle.addEventListener("click", () => {
                presetEditMode = !presetEditMode;
                renderPresetGrid();
                showToast(presetEditMode ? "Preset edit mode enabled" : "Preset edit mode disabled", "warn", 900);
            });
        }

        presets = loadPresets();
        renderPresetGrid();
        setLightMode(lightModeField ? lightModeField.value : "temperature");

        attachAsyncForm(document.getElementById("power-form"));
        attachAsyncForm(tuneForm);
        attachAsyncForm(document.getElementById("reconnect-form"));

        renderState(initialStateData);
        fetchState(!lastConnected);
    </script>
</body>
</html>
"""
if __name__ == "__main__":
    port = int(os.getenv("PORT", "8000"))
    app.run(host="0.0.0.0", port=port, debug=os.getenv("FLASK_DEBUG") == "1")
