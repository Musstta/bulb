"""Utility helpers for running MIoT UDP discovery handshakes."""
from __future__ import annotations

import argparse
import binascii
import codecs
import json
import logging
import socket
import time
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

from miio import Discovery
from miio.miioprotocol import Message, MiIOProtocol

logger = logging.getLogger(__name__)


def _bytes_to_hex(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, (bytes, bytearray)):
        return binascii.hexlify(value).decode()
    if isinstance(value, int):
        return f"{value:08x}"
    return str(value)


def handshake_message(
    ip: str, timeout: int = 3, prefer_broadcast: bool = True
) -> Tuple[Optional[Message], str, Optional[str], List[Dict[str, Any]]]:
    """Attempt a raw handshake with configurable ordering."""

    attempts: List[Dict[str, Any]] = []
    error: Optional[str] = None
    order = ["broadcast", "unicast"] if prefer_broadcast else ["unicast", "broadcast"]

    for transport in order:
        start = time.monotonic()
        if transport == "unicast":
            result = _unicast_handshake(ip, timeout)
        else:
            result = _broadcast_handshake(ip, timeout)
        message, info, attempt_error = _summarize_attempt(transport, result, start)
        attempts.append(info)
        if message is not None:
            return message, transport, None, attempts
        if attempt_error:
            error = attempt_error

    return None, order[-1], error, attempts


def handshake_discover(
    ip: str, timeout: int = 3, prefer_broadcast: bool = True
) -> Dict[str, Any]:
    """Send UDP handshake packets to a specific IP and report parsed metadata."""

    logger.info("Running UDP discovery handshake for %s (timeout=%ss)", ip, timeout)
    report: Dict[str, Any] = {"ip": ip, "timeout": timeout}

    message, transport, error, attempts = handshake_message(
        ip, timeout, prefer_broadcast=prefer_broadcast
    )
    report["transport"] = transport
    report["attempts"] = attempts

    if message is None:
        report.update(
            {
                "status": "error" if error else "timeout",
                "error": error or "No response from device. Check network reachability.",
            }
        )
        return report

    report.update(_format_message(message))
    report.update({"status": "ok"})
    return report


def _unicast_handshake(ip: str, timeout: int) -> Optional[Message]:
    # Some devices ignore the 3x hello burst used by MiIOProtocol.discover.
    # Use a single hello + recv to improve compatibility.
    helobytes = bytes.fromhex(
        "21310020ffffffffffffffffffffffffffffffffffffffffffffffffffffffff"
    )
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.settimeout(timeout)
    try:
        sock.sendto(helobytes, (ip, 54321))
        data, _addr = sock.recvfrom(1024)
        return Message.parse(data)
    except socket.timeout:
        return None
    except Exception as exc:  # pragma: no cover
        return exc
    finally:
        sock.close()


def _broadcast_handshake(target_ip: str, timeout: int) -> Optional[Message]:
    helobytes = bytes.fromhex(
        "21310020ffffffffffffffffffffffffffffffffffffffffffffffffffffffff"
    )
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    deadline = time.time() + timeout

    try:
        for _ in range(3):
            sock.sendto(helobytes, ("<broadcast>", 54321))

        while True:
            remaining = deadline - time.time()
            if remaining <= 0:
                return None
            sock.settimeout(max(0.1, remaining))
            data, addr = sock.recvfrom(1024)
            message = Message.parse(data)
            if addr[0] == target_ip:
                return message
    except socket.timeout:
        return None
    except Exception as exc:  # pragma: no cover - network issues
        return exc
    finally:
        sock.close()


def _summarize_attempt(
    transport: str, result: Optional[Message] | Exception, start: float
) -> Tuple[Optional[Message], Dict[str, Any], Optional[str]]:
    duration_ms = int((time.monotonic() - start) * 1000)
    entry: Dict[str, Any] = {
        "transport": transport,
        "duration_ms": duration_ms,
        "ts": datetime.utcnow().isoformat(),
    }

    if isinstance(result, Exception):
        entry["status"] = "error"
        entry["error"] = str(result)
        return None, entry, entry["error"]

    if result is None:
        entry["status"] = "timeout"
        return None, entry, None

    entry["status"] = "ok"
    return result, entry, None


def _format_message(message: Message) -> Dict[str, Any]:
    header = getattr(message, "header", None)
    header_value = getattr(header, "value", None) if header else None
    device_id = _bytes_to_hex(getattr(header_value, "device_id", None))
    ts = getattr(header_value, "ts", None)
    timestamp = ts.isoformat() if isinstance(ts, datetime) else None
    return {
        "device_id": device_id,
        "timestamp": timestamp,
        "token": _bytes_to_hex(getattr(message, "checksum", None)),
    }


def mdns_discover(timeout: int = 5) -> Dict[str, Any]:
    """Discover devices via mDNS (_miio._udp.local)."""
    logger.info("Running mDNS discovery (timeout=%ss)", timeout)
    found = Discovery.discover_mdns(timeout=timeout)
    serialized = {
        name: {"host": dev.ip, "model": getattr(dev, "model", None)}
        for name, dev in found.items()
    }
    return {"timeout": timeout, "devices": serialized}


def _cli():
    parser = argparse.ArgumentParser(description="MIoT UDP discovery helper")
    parser.add_argument("--ip", required=True, help="Device IP to probe")
    parser.add_argument("--timeout", type=int, default=3, help="UDP handshake timeout")
    parser.add_argument(
        "--prefer-broadcast",
        action="store_true",
        help="Attempt broadcast handshake before unicast",
    )
    parser.add_argument(
        "--mdns", action="store_true", help="Run an additional mDNS discovery pass"
    )
    args = parser.parse_args()

    handshake_result = handshake_discover(
        args.ip, args.timeout, prefer_broadcast=args.prefer_broadcast
    )
    output = {"handshake": handshake_result}

    if args.mdns:
        output["mdns"] = mdns_discover(timeout=args.timeout)

    print(json.dumps(output, indent=2))


if __name__ == "__main__":  # pragma: no cover
    _cli()
