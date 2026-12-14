"""Per-venue testnet verification records. No mainnet endpoint is accepted.

Endpoints come from the documented deployment profiles in :mod:`trader_core.exec_base`
(Arcus testnet, Hyperliquid testnet for the Entropy adapter, Lighter RH testnet).
This module does not open sockets. The caller injects a public probe and, only in
explicit execute mode, a place / query / cancel client. ``MainnetUrlGuard`` is a
testnet ``EnvironmentGuard`` and refuses any other host, scheme, or mainnet setting.
"""
from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path
from typing import Callable, Mapping, Protocol

from trader_core.clock import Clock
from trader_core.dec import ZERO
from trader_core.exec_base import (
    ARCUS_TESTNET, HYPERLIQUID_TESTNET, LIGHTER_CLASSIC_TESTNET, LIGHTER_RH_TESTNET,
    EnvironmentGuard, EnvironmentViolation,
    is_mainnet_host, normalise_host,
)
from trader_core.models import VenueId

READ_ONLY = "READ_ONLY"
EXECUTE_TESTNET = "EXECUTE_TESTNET"
PASSED = "PASSED"
READ_ONLY_OK = "READ_ONLY_OK"
SKIPPED_NO_CREDENTIALS = "SKIPPED_NO_CREDENTIALS"
TESTNET_UNAVAILABLE = "TESTNET_UNAVAILABLE"
FAILED = "FAILED"

VENUES = ("arcus", "entropy", "lighter")
_VENUE_ID = {"arcus": VenueId.ARCUS, "entropy": VenueId.HYPERLIQUID, "lighter": VenueId.LIGHTER}
_PROFILES = {"arcus": ARCUS_TESTNET, "entropy": HYPERLIQUID_TESTNET, "lighter": LIGHTER_RH_TESTNET}
_RESTING = frozenset({"open", "resting", "acked", "live", "submitted"})
_GONE = frozenset({"canceled", "cancelled", "not_found", "expired"})

# Names only. Values are never copied into a report.
_CREDENTIALS = {
    "arcus": ("ARCUS_TESTNET_SK", "ARCUS_TESTNET_API_KEY"),
    "entropy": ("HL_TESTNET_AGENT_SK", "HL_TESTNET_ACCOUNT_ADDRESS"),
    "lighter": ("LIGHTER_TESTNET_API_SK",),
}
_EXECUTE_EXTRA = {"lighter": ("LIGHTER_SIGNER_URL",)}


class MainnetBlocked(RuntimeError):
    """A non-testnet URL, mainnet guard, or mainnet env path was refused."""


class LifecycleClient(Protocol):
    def place(self) -> Mapping[str, object]: ...

    def query(self) -> Mapping[str, object]: ...

    def cancel(self) -> Mapping[str, object]: ...


class MainnetUrlGuard:
    """Testnet-only gate. It cannot be constructed in mainnet mode."""

    def __init__(self) -> None:
        self._guard = EnvironmentGuard("testnet")
        if self._guard.is_mainnet or self._guard.env != "testnet":
            raise MainnetBlocked("refusing a guard that is not testnet")
        for profile in _PROFILES.values():
            try:
                self._guard.check_deployment_profile(profile)
            except EnvironmentViolation as exc:
                raise MainnetBlocked(str(exc)) from exc

    @property
    def env(self) -> str:
        return self._guard.env

    @property
    def environment_guard(self) -> EnvironmentGuard:
        """The underlying testnet guard, for existing public fetchers."""
        return self._guard

    def check_endpoint(self, venue: VenueId, url: str) -> str:
        try:
            return self._guard.check_endpoint(venue, url)
        except EnvironmentViolation as exc:
            raise MainnetBlocked(str(exc)) from exc

    def assert_env_file(self, path: Path) -> None:
        """Refuse a mainnet env path before any caller reads it."""
        raw = str(path)
        lowered = raw.lower()
        if ".env.mainnet" in lowered or "env.mainnet" in lowered:
            raise MainnetBlocked("refusing mainnet env file")
        name = path.name.lower()
        if "mainnet" in name:
            raise MainnetBlocked("refusing mainnet env file")

    def assert_process_env(self, environ: Mapping[str, str]) -> None:
        """Refuse mainnet-named variables and URL values whose host is mainnet."""
        for key, value in environ.items():
            if "MAINNET" in key.upper():
                raise MainnetBlocked(f"refusing mainnet configuration key {key}")
            if "://" not in value:
                continue
            try:
                _scheme, host = normalise_host(value)
            except EnvironmentViolation:
                continue
            if is_mainnet_host(host):
                raise MainnetBlocked(f"refusing mainnet URL in {key}")


def _eth_address(value: object) -> str:
    text = str(value or "").strip().lower()
    if len(text) != 42 or not text.startswith("0x"):
        return ""
    if any(ch not in "0123456789abcdef" for ch in text[2:]):
        return ""
    return text


def hyperliquid_info_user(signer: str, configured: str, role_body: Mapping[str, object] | None) -> str:
    """Address to pass as ``user`` on orderStatus and openOrders.

    An API agent signs the order. The resting order belongs to the master account
    that approved the agent, and that is the address info queries must use.
    """
    signer_n = _eth_address(signer)
    configured_n = _eth_address(configured)
    master = ""
    if isinstance(role_body, Mapping) and str(role_body.get("role") or "").lower() == "agent":
        data = role_body.get("data")
        if isinstance(data, Mapping):
            master = _eth_address(data.get("user") or data.get("master"))
    if master and master != signer_n:
        return master
    if configured_n and configured_n != signer_n:
        return configured_n
    return configured_n or signer_n


def documented_rest_url(venue: str) -> str:
    return _PROFILES[_known_venue(venue)].rest_url


def missing_credentials(venue: str, environ: Mapping[str, str], *, execute: bool) -> tuple[str, ...]:
    names = list(_CREDENTIALS[_known_venue(venue)])
    if execute:
        names.extend(_EXECUTE_EXTRA.get(venue, ()))
    return tuple(name for name in names if not str(environ.get(name) or "").strip())


def _known_venue(venue: str) -> str:
    if venue not in _VENUE_ID:
        raise KeyError(venue)
    return venue


def _blank_lifecycle() -> dict[str, object]:
    return {"attempted": False, "place": None, "query": None, "cancel": None}


def _elapsed(clock: Clock) -> tuple[int, Callable[[], int]]:
    start = clock.now_ms()

    def finish() -> int:
        span = clock.now_ms() - start
        return span if span >= 0 else 0

    return start, finish


def _step(call: Callable[[], Mapping[str, object]], clock: Clock) -> dict[str, object]:
    _start, finish = _elapsed(clock)
    try:
        body = call()
    except Exception as exc:  # noqa: BLE001 — recorded as a failed step, never re-raised with secrets
        return {"ok": False, "elapsed_ms": finish(), "error": type(exc).__name__}
    elapsed = finish()
    if not isinstance(body, Mapping):
        return {"ok": False, "elapsed_ms": elapsed, "error": "bad result"}
    row: dict[str, object] = {
        "ok": bool(body.get("ok", True)),
        "elapsed_ms": elapsed,
        "status": body.get("status"),
        "filled_qty": str(body.get("filled_qty", "0")),
    }
    for key in ("price", "qty", "tx_hash", "message", "client_order_index"):
        if key in body and body[key] is not None:
            row[key] = str(body[key])
    if "code" in body and body["code"] is not None:
        row["code"] = body["code"]
    if row["ok"] is False:
        row["error"] = str(body.get("error") or "rejected")
    return row


def _qty(row: Mapping[str, object] | None) -> Decimal:
    if not row:
        return ZERO
    return Decimal(str(row.get("filled_qty") or "0"))


def _status(row: Mapping[str, object] | None) -> str:
    if not row or row.get("status") is None:
        return ""
    return str(row["status"]).lower()


_TX_STATUS_NAME = {0: "failed", 1: "pending", 2: "executed", 3: "pending_final"}
_TX_REASON_KEYS = ("error", "message", "reason", "ae", "app_error")


def _short_text(value: object, limit: int = 300) -> str:
    text = str(value or "").strip()
    return text[:limit]


def _event_reason(event_info: object) -> str:
    if not isinstance(event_info, str) or not event_info.strip():
        return ""
    try:
        parsed = json.loads(event_info)
    except json.JSONDecodeError:
        parsed = None
    if isinstance(parsed, dict):
        for key in _TX_REASON_KEYS:
            val = parsed.get(key)
            if val not in (None, "", 0, "0"):
                return _short_text(val)
        return ""
    if event_info.strip() not in ("{}", "null"):
        return _short_text(event_info)
    return ""


def summarize_lighter_tx(body: Mapping[str, object] | None) -> dict[str, object]:
    """Public tx lookup fields: status and failure text. Signed payloads are omitted."""
    if not isinstance(body, Mapping):
        return {"ok": False, "error": "bad result"}
    status = body.get("status")
    name = ""
    if isinstance(status, int) and not isinstance(status, bool):
        name = _TX_STATUS_NAME.get(status, "")
    reason = _event_reason(body.get("event_info")) or _short_text(body.get("message"))
    return {
        "ok": True,
        "code": body.get("code"),
        "status": status,
        "status_name": name,
        "message": _short_text(body.get("message")),
        "reason": reason,
    }


def _attach_tx_status(result: dict[str, object], tx_lookup: Callable[[str], Mapping[str, object]] | None) -> None:
    if tx_lookup is None:
        return
    query = result.get("query")
    place = result.get("place")
    if not isinstance(query, dict) or not isinstance(place, dict):
        return
    if str(query.get("status") or "").lower() != "not_found":
        return
    tx_hash = str(place.get("tx_hash") or "").strip()
    if not tx_hash:
        return
    try:
        found = tx_lookup(tx_hash)
    except Exception as exc:  # noqa: BLE001 — type name only, the message can carry response text
        result["tx"] = {"ok": False, "error": type(exc).__name__}
        return
    result["tx"] = dict(found) if isinstance(found, Mapping) else {"ok": False, "error": "bad result"}


def run_lifecycle(client: LifecycleClient, clock: Clock, *,
                  tx_lookup: Callable[[str], Mapping[str, object]] | None = None) -> dict[str, object]:
    """Place, query, cancel, then query again. A successful place always attempts cancel."""
    place = _step(client.place, clock)
    result: dict[str, object] = {"attempted": True, "place": place, "query": None, "cancel": None}
    if not place["ok"]:
        result["cancel"] = _step(client.cancel, clock)
        result["passed"] = False
        _attach_tx_status(result, tx_lookup)
        return result
    query = _step(client.query, clock)
    result["query"] = query
    cancel = _step(client.cancel, clock)
    result["cancel"] = cancel
    confirm = _step(client.query, clock)
    if isinstance(result["cancel"], dict):
        result["cancel"]["confirmed_status"] = confirm.get("status")
        result["cancel"]["confirmed_filled_qty"] = confirm.get("filled_qty")
        result["cancel"]["confirm_ok"] = confirm.get("ok")
    resting = _status(query) in _RESTING and _qty(query) == ZERO and query.get("ok") is True
    gone = _status(confirm) in _GONE and _qty(confirm) == ZERO and confirm.get("ok") is True
    result["passed"] = bool(resting and cancel.get("ok") is True and gone)
    _attach_tx_status(result, tx_lookup)
    return result


def _probe_failure(exc: BaseException) -> str:
    if getattr(exc, "code", None) is not None:
        return FAILED
    if isinstance(exc, OSError):
        return TESTNET_UNAVAILABLE
    return FAILED


def _note_join(parts: list[str]) -> str:
    return "; ".join(part for part in parts if part)


def verify_venues(
        venues: tuple[str, ...] | list[str], *,
        execute: bool,
        environ: Mapping[str, str],
        clock: Clock,
        public_probe: Callable[[str, str, MainnetUrlGuard], str],
        lifecycle_client: Callable[[str], LifecycleClient] | None = None,
        endpoints: Mapping[str, str] | None = None,
        tx_lookup: Callable[[str], Mapping[str, object]] | None = None,
) -> dict[str, object]:
    """Validate every URL first. A mainnet URL aborts before any probe or order."""
    guard = MainnetUrlGuard()
    guard.assert_process_env(environ)
    selected = tuple(_known_venue(venue) for venue in venues)
    resolved: dict[str, str] = {}
    for venue in selected:
        url = (endpoints or {}).get(venue) or documented_rest_url(venue)
        guard.check_endpoint(_VENUE_ID[venue], url)
        resolved[venue] = url
    records = [
        _verify_one(venue, resolved[venue], guard, execute, environ, clock, public_probe, lifecycle_client,
                    tx_lookup)
        for venue in selected
    ]
    return build_report(records, execute=execute)


def _verify_one(
        venue: str, url: str, guard: MainnetUrlGuard, execute: bool, environ: Mapping[str, str],
        clock: Clock, public_probe: Callable[[str, str, MainnetUrlGuard], str],
        lifecycle_client: Callable[[str], LifecycleClient] | None,
        tx_lookup: Callable[[str], Mapping[str, object]] | None = None,
) -> dict[str, object]:
    notes: list[str] = []
    if venue == "entropy":
        notes.append("Entropy order transport uses the documented Hyperliquid testnet profile; "
                     "this repo defines no separate Entropy host")
    if venue == "lighter":
        if url.rstrip("/") == LIGHTER_CLASSIC_TESTNET.rest_url.rstrip("/"):
            notes.append(f"profile {LIGHTER_CLASSIC_TESTNET.name}")
        else:
            notes.append(f"default profile {_PROFILES['lighter'].name}")
    missing = missing_credentials(venue, environ, execute=execute)
    creds = not missing
    if missing:
        notes.append("missing " + ", ".join(missing))
    start = clock.now_ms()
    try:
        probe_note = public_probe(venue, url, guard)
    except MainnetBlocked:
        raise
    except Exception as exc:  # noqa: BLE001
        status = _probe_failure(exc)
        notes.append(f"public probe {type(exc).__name__}")
        return _record(venue, url, False, creds, status, None, _blank_lifecycle(), _note_join(notes))
    latency = clock.now_ms() - start
    if latency < 0:
        latency = 0
    if probe_note:
        notes.append(str(probe_note))
    if not execute:
        return _record(venue, url, True, creds, READ_ONLY_OK, latency, _blank_lifecycle(), _note_join(notes))
    if not creds:
        return _record(venue, url, True, False, SKIPPED_NO_CREDENTIALS, latency, _blank_lifecycle(),
                       _note_join(notes))
    if lifecycle_client is None:
        notes.append("execute requested without a lifecycle client")
        return _record(venue, url, True, True, FAILED, latency, _blank_lifecycle(), _note_join(notes))
    try:
        client = lifecycle_client(venue)
    except MainnetBlocked:
        raise
    except Exception as exc:  # noqa: BLE001
        notes.append(f"client {type(exc).__name__}")
        return _record(venue, url, True, True, FAILED, latency, _blank_lifecycle(), _note_join(notes))
    try:
        lifecycle = run_lifecycle(client, clock, tx_lookup=tx_lookup)
    finally:
        closer = getattr(client, "close", None)
        if closer is not None:
            closer()
    status = PASSED if lifecycle.get("passed") is True else FAILED
    if status == FAILED:
        notes.append("order lifecycle did not finish flat")
    return _record(venue, url, True, True, status, latency, lifecycle, _note_join(notes))


def _record(venue: str, url: str, available: bool, creds: bool, status: str, latency: int | None,
            lifecycle: dict[str, object], notes: str) -> dict[str, object]:
    return {
        "venue": venue,
        "testnet_endpoint": url,
        "testnet_available": available,
        "credentials_present": creds,
        "status": status,
        "public_latency_ms": latency,
        "order_lifecycle": lifecycle,
        "notes": notes,
    }


def build_report(records: list[dict[str, object]], *, execute: bool) -> dict[str, object]:
    orders = any(isinstance(row.get("order_lifecycle"), dict) and row["order_lifecycle"].get("attempted") is True
                 for row in records)
    return {
        "schema": 1,
        "phase": 19,
        "mode": EXECUTE_TESTNET if execute else READ_ONLY,
        "orders_sent": orders,
        "mainnet": False,
        "venues": records,
    }


def render_text(report: Mapping[str, object]) -> str:
    lines = [
        f"phase19 testnet verification  mode={report['mode']}  orders_sent={str(report['orders_sent']).lower()}"
        "  mainnet=false",
        "venue      status                    available  credentials  latency_ms  lifecycle",
    ]
    venues = report["venues"]
    if not isinstance(venues, list):
        raise TypeError("venues")
    for row in venues:
        if not isinstance(row, dict):
            raise TypeError("venue row")
        life = row["order_lifecycle"]
        sent = "sent" if isinstance(life, dict) and life.get("attempted") is True else "not sent"
        latency = "-" if row["public_latency_ms"] is None else str(row["public_latency_ms"])
        available = str(row["testnet_available"]).lower()
        creds = str(row["credentials_present"]).lower()
        lines.append(
            f"{str(row['venue']):<10} {str(row['status']):<24} {available:<10} {creds:<12} {latency:<11} {sent}")
        lines.append(f"  endpoint: {row['testnet_endpoint']}")
        if row.get("notes"):
            lines.append(f"  notes: {row['notes']}")
        if isinstance(life, dict):
            place = life.get("place")
            if isinstance(place, dict) and place.get("tx_hash"):
                lines.append(
                    "  place_ack: code={code} tx_hash={tx_hash} client_order_index={coi} message={message}".format(
                        code=place.get("code"), tx_hash=place.get("tx_hash"),
                        coi=place.get("client_order_index"), message=place.get("message") or ""))
            tx = life.get("tx")
            if isinstance(tx, dict):
                lines.append(
                    "  tx: status={status} code={code} reason={reason}".format(
                        status=tx.get("status_name") or tx.get("status") or tx.get("error"),
                        code=tx.get("code"),
                        reason=tx.get("reason") or tx.get("message") or tx.get("error") or ""))
    return "\n".join(lines) + "\n"
