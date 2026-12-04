"""Chainlink BTC/USD reference prices from PolyBolt.

Message shapes, the socket URL, and the auth frame follow the PolyBolt Live
Data Channel (docs.polymarket.com/api-reference/live-data/overview and the
AsyncAPI document at wss://ws-live-v2.polymarket.com/asyncapi.json).

This module does not log, print, or return credential values from status
helpers. `credentials()` is the only function that returns secret material,
and only so the socket can send the auth frame.
"""
from __future__ import annotations

import json
import random
import re
from decimal import Decimal, InvalidOperation

import gates

POLYBOLT_WS = "wss://ws-live-v2.polymarket.com/ws"
SYMBOL = "btcusd"
PROVIDER = "chainlink"
WINDOW_SECONDS = 60
CHANNEL_SPOT = "price.crypto"
CHANNEL_TWAP = "price.crypto.twap"
PRICE_CHANNELS = (CHANNEL_SPOT, CHANNEL_TWAP)

CLOB_API_KEY = "POLYMARKET_CLOB_API_KEY"
CLOB_SECRET = "POLYMARKET_CLOB_SECRET"
CLOB_PASSPHRASE = "POLYMARKET_CLOB_PASSPHRASE"
CHAINLINK_API_KEY = "POLYMARKET_CHAINLINK_API_KEY"
CREDENTIAL_NAMES = (CLOB_API_KEY, CLOB_SECRET, CLOB_PASSPHRASE, CHAINLINK_API_KEY)

# AsyncAPI AuthRequest.chainlink_api_key: printable ASCII, no spaces, 1-512.
_CHAINLINK_KEY_RE = re.compile(r"^[!-~]{1,512}$")

AUTH_HOLD_S = 60.0
DRAIN_MAX_S = 10.0
BACKOFF_CAP_S = 30.0
BACKOFF_FLOOR_S = 0.25

# Error acks that will not succeed by sending another frame on this socket.
TERMINAL_ERROR_CODES = {
    "auth_invalid",
    "auth_unavailable",
    "auth_required",
    "auth_attempts",
    "chainlink_key_required",
    "provider_required",
    "bad_filter",
    "bad_op",
    "bad_channel",
    "sub_limit",
    "rate_limited",
}


class FeedIOError(Exception):
    """A socket send failed. The message is an exception type name, never a frame."""


def feed_source(cfg: dict | None) -> str:
    """Return polybolt, rtds, or invalid. A missing [feed] section is polybolt."""
    raw = str(((cfg or {}).get("feed") or {}).get("source") or "polybolt").strip().lower()
    if raw in {"polybolt", "rtds"}:
        return raw
    return "invalid"


def _inspect(environ: dict) -> dict:
    missing = []
    bad_shape = []
    values = {}
    for name in (CLOB_API_KEY, CLOB_SECRET, CLOB_PASSPHRASE):
        value = str(environ.get(name) or "").strip()
        if not value:
            missing.append(name)
        else:
            values[name] = value
    chainlink = str(environ.get(CHAINLINK_API_KEY) or "").strip()
    if not chainlink:
        missing.append(CHAINLINK_API_KEY)
    elif _CHAINLINK_KEY_RE.fullmatch(chainlink) is None:
        bad_shape.append(CHAINLINK_API_KEY)
    else:
        values[CHAINLINK_API_KEY] = chainlink
    present = "yes" if not missing and not bad_shape else "no"
    return {"present": present, "missing": missing, "bad_shape": bad_shape, "values": values}


def credential_report(environ: dict) -> dict:
    """Presence only. Never includes credential values."""
    found = _inspect(environ or {})
    return {"present": found["present"], "missing": list(found["missing"]), "bad_shape": list(found["bad_shape"])}


def credential_status(report: dict) -> str:
    """Short feed status. Names variables that are missing. Never a secret value."""
    parts = []
    missing = list(report.get("missing") or [])
    bad_shape = list(report.get("bad_shape") or [])
    if missing:
        parts.append("missing " + ",".join(missing))
    if bad_shape:
        parts.append("invalid " + ",".join(bad_shape))
    if not parts:
        return "credentials present"
    return "; ".join(parts)


def credentials(environ: dict) -> dict | None:
    """The auth-frame values, or None when the set is incomplete or the Chainlink key is unusable."""
    found = _inspect(environ or {})
    if found["present"] != "yes":
        return None
    return dict(found["values"])


def secret_values(environ: dict) -> list[str]:
    """Values to redact from logs. Does not log them."""
    found = []
    for name in CREDENTIAL_NAMES:
        value = environ.get(name)
        if value:
            found.append(str(value))
    return found


def auth_message(creds: dict) -> dict:
    """First PolyBolt frame. Chainlink prices require chainlink_api_key on this frame."""
    return {
        "op": "auth",
        "rid": "a1",
        "auth": {
            "apiKey": creds[CLOB_API_KEY],
            "secret": creds[CLOB_SECRET],
            "passphrase": creds[CLOB_PASSPHRASE],
        },
        "chainlink_api_key": creds[CHAINLINK_API_KEY],
    }


def subscribe_message() -> dict:
    """One batch: Chainlink BTC/USD spot and the 60-second TWAP."""
    return {
        "op": "subscribe",
        "rid": "s1",
        "subscriptions": [
            {
                "channel": CHANNEL_SPOT,
                "filter": {"symbol": SYMBOL, "provider": PROVIDER},
            },
            {
                "channel": CHANNEL_TWAP,
                "filter": {"symbol": SYMBOL, "window_seconds": WINDOW_SECONDS, "provider": PROVIDER},
            },
        ],
    }


def _price(point: dict) -> float | None:
    """Prefer the exact decimal string. Do not scale an E18 integer."""
    raw = point.get("full_accuracy_value")
    if isinstance(raw, str) and raw.strip():
        try:
            return float(Decimal(raw.strip()))
        except (InvalidOperation, ValueError):
            return None
    if "value" not in point or point.get("value") is None:
        return None
    try:
        return float(point["value"])
    except (TypeError, ValueError):
        return None


def _second(timestamp) -> int | None:
    """Source timestamps are Unix milliseconds."""
    try:
        millis = int(timestamp)
    except (TypeError, ValueError):
        return None
    if millis <= 0:
        return None
    return millis // 1000


def _is_btc(symbol) -> bool:
    return str(symbol or "").strip().lower() == SYMBOL


def _is_chainlink(source) -> bool:
    return str(source or "").strip().lower() == PROVIDER


def _points_from_payload(series: str, payload: dict) -> list[dict] | None:
    """Return points, or None when this payload is not our Chainlink BTC series."""
    if not isinstance(payload, dict) or not _is_btc(payload.get("symbol")):
        return None
    if not _is_chainlink(payload.get("source")):
        return None
    if series == "twap" and payload.get("window_seconds") != WINDOW_SECONDS:
        return None
    if "data" in payload:
        data = payload.get("data")
        if not isinstance(data, list):
            return None
        points = []
        for point in data:
            if not isinstance(point, dict):
                continue
            second = _second(point.get("timestamp"))
            price = _price(point)
            if second is None or price is None:
                continue
            points.append({"second": second, "price": price})
        return points
    second = _second(payload.get("timestamp"))
    price = _price(payload)
    if second is None or price is None:
        return []
    return [{"second": second, "price": price}]


def decode(raw) -> dict:
    """Classify one server frame. The result never contains credentials."""
    if isinstance(raw, (bytes, bytearray)):
        try:
            raw = raw.decode("utf-8")
        except UnicodeDecodeError:
            return {"kind": "ignore"}
    if not isinstance(raw, str):
        return {"kind": "ignore"}
    text = raw.strip()
    if not text or text[0] != "{":
        return {"kind": "ignore"}
    try:
        message = json.loads(text)
    except json.JSONDecodeError:
        return {"kind": "ignore"}
    if not isinstance(message, dict):
        return {"kind": "ignore"}
    op = message.get("op")
    if op == "authed":
        return {"kind": "authed", "rid": message.get("rid")}
    if op == "pong":
        return {"kind": "pong", "rid": message.get("rid")}
    if op in {"subscribed", "unsubscribed"}:
        return {
            "kind": op,
            "channel": message.get("channel"),
            "provider": message.get("provider"),
            "rid": message.get("rid"),
        }
    if op == "error":
        return {
            "kind": "error",
            "code": message.get("code"),
            "channel": message.get("channel"),
            "status_code": message.get("status"),
            "rid": message.get("rid"),
        }
    if message.get("v") != 1:
        return {"kind": "ignore"}
    channel = message.get("channel")
    if channel == CHANNEL_SPOT:
        series = "spot"
    elif channel == CHANNEL_TWAP:
        series = "twap"
    else:
        return {"kind": "ignore"}
    payload = message.get("payload")
    points = _points_from_payload(series, payload if isinstance(payload, dict) else {})
    if points is None:
        return {"kind": "ignore"}
    seq = message.get("seq")
    dropped = message.get("dropped")
    return {
        "kind": "prices",
        "series": series,
        "channel": channel,
        "snapshot": message.get("snapshot") is True,
        "seq": seq if isinstance(seq, int) else None,
        "dropped": dropped if isinstance(dropped, int) else None,
        "points": points,
    }


def apply_prices(spot: dict, twap: dict, spot_recv: dict, twap_recv: dict, event: dict, wall: float) -> None:
    """Store points. The first time a second is seen, record the receive time."""
    if event.get("series") == "spot":
        series, received = spot, spot_recv
    else:
        series, received = twap, twap_recv
    for point in event.get("points") or []:
        second = int(point["second"])
        if second not in series:
            received[second] = wall
        series[second] = float(point["price"])


def note_seq(seqs: dict, channel, seq) -> bool:
    """True when this frame skipped a sequence number on this connection and channel."""
    if not isinstance(seq, int) or not channel:
        return False
    previous = seqs.get(channel)
    seqs[channel] = seq
    if previous is None:
        return False
    return seq != previous + 1


def lock_price_to_beat(twap: dict, twap_recv: dict, start: int, max_lag_s: float, source_name: str = "polybolt") -> dict | None:
    """Price-to-beat is the TWAP at the window start second.

    Fresh only when that second was received live. A later snapshot of the same
    second stays late, matching gates.ptb_is_fresh.
    """
    if start not in twap:
        return None
    fresh = gates.ptb_is_fresh(start, twap_recv.get(start), max_lag_s)
    label = "rtds_twap60" if source_name == "rtds" else "polybolt_twap60"
    return {
        "ptb": twap[start],
        "fresh": fresh,
        "src": f"{label}@start" if fresh else f"{label}_late",
    }


def twap_at(twap: dict, second: int):
    """TWAP60 published for an exact second, such as a window end. None when absent."""
    if second not in twap:
        return None
    return twap[second]


def failure_kind(close_code, http_status, error_code) -> str:
    if http_status in {429, 503} or error_code == "rate_limited":
        return "rate_limit"
    if close_code == 4003:
        return "draining"
    if close_code == 4001 or http_status == 401 or error_code in {
        "auth_invalid", "auth_required", "auth_unavailable", "chainlink_key_required",
    }:
        return "auth"
    if close_code == 4008 or error_code in {
        "auth_attempts", "sub_limit", "bad_op", "bad_filter", "bad_channel", "provider_required",
    }:
        return "policy"
    return "transient"


def status_for(kind: str, close_code, http_status, error_code) -> str:
    if error_code:
        return str(error_code)
    if http_status:
        return f"http_{int(http_status)}"
    if close_code:
        return f"closed_{int(close_code)}"
    if kind == "draining":
        return "closed_4003"
    return "disconnected"


def reconnect_delay(kind: str, attempt: int, rng: random.Random, retry_after: float | None = None) -> float:
    """Backoff from the PolyBolt close-code table.

    4003 is one uniform 0-10s delay. 429/503 wait at least Retry-After, plus jitter.
    4001 and 4008 wait a fixed hold so a bad credential does not spin.
    Other drops use full jitter from 1s, capped at 30s, with a short floor.
    """
    if kind == "draining":
        return max(BACKOFF_FLOOR_S, rng.uniform(0.0, DRAIN_MAX_S))
    if kind == "rate_limit":
        base = float(retry_after) if retry_after and float(retry_after) > 0 else 1.0
        return base + rng.uniform(0.0, min(5.0, base))
    if kind in {"auth", "policy"}:
        return AUTH_HOLD_S
    upper = min(BACKOFF_CAP_S, float(2 ** max(0, int(attempt))))
    return max(BACKOFF_FLOOR_S, rng.uniform(0.0, upper))


def _retry_after(exc) -> float | None:
    response = getattr(exc, "response", None)
    headers = getattr(response, "headers", None) if response is not None else None
    if headers is None:
        headers = getattr(exc, "headers", None)
    if headers is None:
        return None
    try:
        raw = headers.get("Retry-After")
    except Exception:
        return None
    if raw in (None, ""):
        return None
    try:
        return float(raw)
    except (TypeError, ValueError):
        return None


def disconnect_result(exc: BaseException) -> dict:
    """Describe a socket failure without the exception text, which can quote a frame."""
    code = None
    received = getattr(exc, "rcvd", None)
    if received is not None and getattr(received, "code", None) is not None:
        code = int(received.code)
    elif getattr(exc, "code", None) is not None and not isinstance(exc, FeedIOError):
        try:
            code = int(exc.code)
        except (TypeError, ValueError):
            code = None
    http_status = None
    response = getattr(exc, "response", None)
    if response is not None and getattr(response, "status_code", None) is not None:
        http_status = int(response.status_code)
    elif getattr(exc, "status_code", None) is not None:
        try:
            http_status = int(exc.status_code)
        except (TypeError, ValueError):
            http_status = None
    retry_after = _retry_after(exc)
    kind = failure_kind(code, http_status, None)
    status = status_for(kind, code, http_status, None)
    if isinstance(exc, FeedIOError):
        status = "send_failed"
        kind = "transient"
    elif isinstance(exc, TimeoutError):
        status = "recv_timeout"
        kind = "transient"
    return {
        "result": "closed",
        "kind": kind,
        "status": status,
        "close_code": code,
        "http_status": http_status,
        "retry_after": retry_after,
    }


async def _send(ws, payload: dict) -> None:
    try:
        await ws.send(json.dumps(payload, separators=(",", ":")))
    except Exception as exc:
        raise FeedIOError(type(exc).__name__) from None


def _terminal(error_code: str) -> dict:
    kind = failure_kind(None, None, error_code)
    return {
        "result": "error",
        "kind": kind,
        "status": status_for(kind, None, None, error_code),
        "error_code": error_code,
        "close_code": None,
        "http_status": None,
        "retry_after": None,
    }


async def run_connection(ws, creds: dict, on_event, auth_timeout_s: float = 10.0, recv_timeout_s: float = 60.0) -> dict:
    """Authenticate, subscribe once, then apply frames until the socket ends.

    on_event receives decoded frames only. It is not given the auth payload.
    """
    import asyncio

    try:
        await _send(ws, auth_message(creds))
        loop = asyncio.get_running_loop()
        deadline = loop.time() + float(auth_timeout_s)
        authed = False
        while not authed:
            remaining = deadline - loop.time()
            if remaining <= 0:
                return {"result": "timeout", "kind": "transient", "status": "auth_timeout",
                        "close_code": None, "http_status": None, "retry_after": None}
            raw = await asyncio.wait_for(ws.recv(), remaining)
            event = decode(raw)
            if event["kind"] == "authed":
                authed = True
                on_event(event)
                break
            if event["kind"] == "error":
                on_event(event)
                return _terminal(str(event.get("code") or "error"))
            elif event["kind"] == "prices":
                on_event(event)
        await _send(ws, subscribe_message())
        seqs = {}
        while True:
            raw = await asyncio.wait_for(ws.recv(), float(recv_timeout_s))
            event = decode(raw)
            if event["kind"] == "prices":
                event["seq_gap"] = note_seq(seqs, event.get("channel"), event.get("seq"))
                on_event(event)
                continue
            if event["kind"] == "subscribed":
                on_event(event)
                provider = event.get("provider")
                if provider and provider != PROVIDER and event.get("channel") in PRICE_CHANNELS:
                    return {"result": "error", "kind": "policy", "status": "provider_mismatch",
                            "provider": provider, "close_code": None, "http_status": None,
                            "retry_after": None, "error_code": "provider_mismatch"}
                continue
            if event["kind"] == "error":
                on_event(event)
                code = str(event.get("code") or "error")
                if code in TERMINAL_ERROR_CODES:
                    return _terminal(code)
                continue
            if event["kind"] != "ignore":
                on_event(event)
    except asyncio.TimeoutError:
        return {"result": "timeout", "kind": "transient", "status": "recv_timeout",
                "close_code": None, "http_status": None, "retry_after": None}
    except Exception as exc:
        return disconnect_result(exc)
