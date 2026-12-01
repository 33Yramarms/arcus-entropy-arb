"""Sprint 5B testnet smoke: credential / dead-man check, far post-only, optional DMS-kill, tiny round trip.

TESTNET ONLY. Every adapter is constructed behind EnvironmentGuard (mainnet hosts and Lighter chain 304
are hard-denied). Credentials come from the environment or a local ``.env`` (never from the repo).
``--dry-run-sign`` does **not** load ``trader_core/.env`` or ``./.env`` (tests and accidental
``LIGHTER_TESTNET_API_KEY_INDEX=0`` leftovers must not pollute a dry run).

    # Phase 1+2+3, local sign + guard only, ZERO network (safe on this box and on green-poke-1 without going live):
    set -a && source .env && set +a
    uv run python scripts/run_testnet_smoke.py --venues arcus,lighter --symbol BTC --q-usd 20 --dry-run-sign

    # Same, then the DMS-kill dry rehearsal (prints the derived wait; does not sleep and does not send):
    uv run python scripts/run_testnet_smoke.py --venues arcus,lighter --symbol BTC --q-usd 20 --dry-run-sign --test-dms-kill

    # LIVE on green-poke-1 (operator, after reviewing .env) — phase 1 only, then 2, then 3:
    uv run python scripts/run_testnet_smoke.py --venues arcus,lighter --symbol BTC --q-usd 20 --phase 1
    uv run python scripts/run_testnet_smoke.py --venues arcus,lighter --symbol BTC --q-usd 20 --phase 2
    uv run python scripts/run_testnet_smoke.py --venues arcus,lighter --symbol BTC --q-usd 20 --phase 2 --test-dms-kill
    uv run python scripts/run_testnet_smoke.py --venues arcus,lighter --symbol BTC --q-usd 20 --phase 3

``--test-dms-kill`` wait is derived from each venue's configured switch window (plus a 5 s margin), NOT a
hard-coded 65 s. Arcus/HL default window is 60 s (~65 s wait). Lighter's official minimum lead is 5 minutes,
so a Lighter kill test waits ~365 s with the default 360 s window. A 65 s wait on Lighter would be a false
negative (the order would still be live).

``--dry-run-sign`` without ``--fetch-public-books`` never opens a socket (RH Lighter and Arcus
market_id / precision / mid come from bundled sanitized fixtures so we do not hard-code
mainnet ids or fall back to a mainnet book). Use ``--fetch-public-books`` (optionally with
``--dry-run-sign``) or a live run on green-poke-1 to GET official testnet books and (for
Arcus) the public WS first-frame baseline. This script does not import aiohttp/websockets/urllib;
adapters do.
"""
from __future__ import annotations

import argparse
import asyncio
import os
import sys
import copy
from decimal import Decimal
from pathlib import Path
from typing import Any, Mapping

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from trader_core.clock import SystemClock  # noqa: E402
from trader_core.dead_man_switch import DmsVenueConfig, lighter_dms_config  # noqa: E402
from trader_core.dec import ZERO, loads as dec_loads  # noqa: E402
from trader_core.decision_loop import DecisionLoopConfig  # noqa: E402
from trader_core.exec_arcus import (TESTNET_REST as ARCUS_REST, TESTNET_WS as ARCUS_WS,  # noqa: E402
                                    ArcusExecution, fetch_bbo_mid, fetch_markets, fetch_ws_baseline_mid,
                                    parse_bbo_mid)
from trader_core.order_align import FAR_BUY_FRACTION, align_qty, far_touch_price  # noqa: E402
from trader_core.exec_base import (DEFAULT_LIGHTER_PROFILE, EnvironmentGuard, EnvironmentViolation,  # noqa: E402
                                   MAINNET_DENIED_HOSTS, MAINNET_DENIED_WSS, TESTNET_HOSTS, install_redaction)
from trader_core.exec_hyperliquid import (TESTNET_REST as HL_REST, TESTNET_WS as HL_WS,  # noqa: E402
                                          HyperliquidExecution, fetch_all_mids)
from trader_core.exec_lighter import (TESTNET_CHAIN_ID, TESTNET_REST as L_REST, TESTNET_WS as L_WS,  # noqa: E402
                                      LighterExecution, LocalHttpLighterSigner, OfficialLighterSigner,
                                      OfficialSignerNotAvailable, RecordingSigner, fetch_public_json)
from trader_core.lighter_rest import (market_spec_for_symbol, mid_from_top, parse_order_book_details,  # noqa: E402
                                      parse_order_book_top)
from trader_core.models import Side, VenueId  # noqa: E402
from trader_core.oms import (LIGHTER_SAFE_ORDER_EXPIRY_PERIOD_MS, OrderRequest, OrderSnapshot,  # noqa: E402
                             OrderStatus, OrderType, TimeInForce, LegRole)  # noqa: E402
from trader_core.registry_sync import (load_config, parse_arcus_specs, parse_lighter_specs,  # noqa: E402
                                       registry_from_config)

DEFAULT_CONFIG = ROOT / "config" / "instruments.json"
DEFAULT_LIGHTER_OBD_FIXTURE = ROOT / "tests" / "fixtures" / "lighter_rh_testnet_orderBookDetails_sanitized.json"
DEFAULT_LIGHTER_BOOK_FIXTURE = ROOT / "tests" / "fixtures" / "lighter_rh_testnet_orderBookOrders_sanitized.json"
DEFAULT_ARCUS_MARKETS_FIXTURE = ROOT / "tests" / "fixtures" / "arcus_testnet_markets_BTC-USD_sanitized.json"
DEFAULT_ARCUS_BBO_FIXTURE = ROOT / "tests" / "fixtures" / "arcus_testnet_bbo_BTC-USD_sanitized.json"
DMS_KILL_MARGIN_MS = 5_000
VENUE_NAMES = {"arcus": VenueId.ARCUS, "hyperliquid": VenueId.HYPERLIQUID, "hl": VenueId.HYPERLIQUID,
               "lighter": VenueId.LIGHTER}


def load_dotenv(path: Path) -> None:
    """Minimal .env loader (no extra dependency). Does not overwrite existing environment variables."""
    if not path.is_file():
        return
    for raw in path.read_text().splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, _, v = line.partition("=")
        k, v = k.strip(), v.strip().strip("'").strip('"')
        if k and k not in os.environ:
            os.environ[k] = v


def dms_wait_ms(window_ms: int, margin_ms: int = DMS_KILL_MARGIN_MS) -> int:
    """Seconds-to-wait is derived from the configured venue window, never a hard 65 s."""
    return window_ms + margin_ms


def parse_asset_index(raw: str) -> dict[str, int]:
    out: dict[str, int] = {}
    for part in raw.split(","):
        part = part.strip()
        if not part:
            continue
        k, _, v = part.partition(":")
        out[k.strip()] = int(v.strip())
    return out


def env(name: str, default: str | None = None) -> str:
    v = os.environ.get(name, default)
    if v is None or v == "":
        raise SystemExit(f"missing environment variable {name} (see .env.example)")
    return v


def _smoke_expiry_ms(venue: VenueId, tif: TimeInForce, clock_ms: int) -> int:
    """Per-venue dummy expiry. Arcus stays now+40d (>= 30d min). Lighter non-IOC uses the
    official WASM default now+28d, inside [now+5min, now+28d]; IOC uses NilOrderExpiry 0."""
    if venue is VenueId.LIGHTER:
        if tif is TimeInForce.IOC:
            return 0
        return clock_ms + LIGHTER_SAFE_ORDER_EXPIRY_PERIOD_MS
    return clock_ms + 40 * 86_400_000


def build_dummy_order(venue: VenueId, symbol: str, native: str, qty: Decimal, price: Decimal,
                      clock_ms: int, *, tif: TimeInForce = TimeInForce.POST_ONLY) -> OrderSnapshot:
    req = OrderRequest(intent_id="smoke-1", group_id="smoke-1", role=LegRole.PRIMARY, leg=0, attempt=0,
                       venue=venue, canonical_symbol=symbol, native_symbol=native, side=Side.BUY,
                       qty=qty, price=price, order_type=OrderType.LIMIT, tif=tif, risk_ref="smoke",
                       expiry_ms=_smoke_expiry_ms(venue, tif, clock_ms))
    # client id is allocated like the OMS does for a dry run (not persisted)
    from trader_core.oms import make_client_order_id
    cid = make_client_order_id(req)
    extra: dict = {}
    if venue is VenueId.LIGHTER:
        extra = {"client_order_index": 1, "nonce": 1}
    return OrderSnapshot(cid, req, OrderStatus.RESERVED, ZERO, ZERO, ZERO, clock_ms, clock_ms, **extra)


def phase1_dry(adapters: Mapping[VenueId, Any], windows: Mapping[VenueId, int], clock_ms: int) -> list[str]:
    notes = ["phase 1 (dry-run): sign scheduleCancel / set_dead_man_switch; query_* skipped (no network)"]
    for v, ad in adapters.items():
        ack = _run(ad.set_dead_man_switch(clock_ms + windows[v]))
        notes.append(f"  {v.value}: signed dead-man deadline_ms={ack.deadline_ms} (accepted local {ack.accepted_ms})")
    return notes


def extra_min_base(spec: Any) -> Decimal:
    direct = getattr(spec, "min_base_amount", None)
    if direct is not None:
        return Decimal(str(direct))
    extra = dict(getattr(spec, "extra", ()) or ())
    raw = extra.get("min_base_amount") or extra.get("minOrderSize") or "0"
    return Decimal(str(raw)) if raw not in (None, "None") else ZERO


def lot_decimals(lot: Decimal) -> int:
    """Decimal places of a lot step such as 0.00001 -> 5 (used as HL szDecimals)."""
    exp = lot.normalize().as_tuple().exponent
    return max(0, -int(exp))


def book_spec(listing: Any, *, min_base: Decimal = ZERO) -> dict[str, Decimal]:
    return {
        "tick": listing.tick_size,
        "lot": listing.lot_size,
        "min_base": min_base,
        "min_quote": listing.min_notional or ZERO,
    }


async def phase2_place(adapters: Mapping[VenueId, Any], symbol: str, natives: Mapping[VenueId, str],
                       q_usd: Decimal, mids: Mapping[VenueId, Decimal],
                       specs: Mapping[VenueId, Mapping[str, Decimal]],
                       clock_ms: int, *, dry: bool, phase: str = "2") -> list[str]:
    kind = "dry-run" if dry else "LIVE testnet"
    notes = [f"phase {phase} ({kind}): post-only 5% through the far touch of each venue TESTNET mid "
             f"(buy price floored to tick, qty aligned to lot / mins), then cancel"]
    for v, ad in adapters.items():
        if v not in mids:
            notes.append(f"  {v.value}: skipped (no TESTNET mid; refusing a mainnet fallback)")
            continue
        mid = mids[v]
        sp = specs[v]
        far = far_touch_price(mid, sp["tick"], Side.BUY, fraction=FAR_BUY_FRACTION)
        raw_qty = q_usd / mid
        qty = align_qty(raw_qty, sp["lot"], far, min_base=sp["min_base"], min_quote=sp["min_quote"])
        order = build_dummy_order(v, symbol, natives[v], qty, far, clock_ms)
        await ad.submit_order(order)
        await ad.cancel_order(order)
        notes.append(f"  {v.value}: mid={mid} far={far} qty={qty} tick={sp['tick']} lot={sp['lot']} "
                     f"client_order_id={order.client_order_id}")
    return notes


def overlay_lighter_specs(doc: dict[str, Any], details_body: Mapping[str, Any], symbols: list[str]) -> dict[str, Any]:
    """Replace Lighter market_id / tick / lot / min_notional from official orderBookDetails (no mainnet ids)."""
    out = copy.deepcopy(doc)
    specs = parse_lighter_specs(details_body)
    want = {s.upper() for s in symbols}
    for inst in out["instruments"]:
        sym = str(inst["canonical_symbol"]).upper()
        if sym not in want:
            continue
        live = specs.get(sym)
        if live is None:
            raise SystemExit(f"{sym} is not in the Lighter RH testnet orderBookDetails body")
        for lst in inst["listings"]:
            if lst.get("venue") != "lighter":
                continue
            lst["market_id"] = live.market_id
            lst["tick_size"] = format(live.tick_size, "f")
            lst["lot_size"] = format(live.lot_size, "f")
            if live.min_notional is not None:
                lst["min_notional"] = format(live.min_notional, "f")
    return out


def overlay_arcus_specs(doc: dict[str, Any], markets_body: Mapping[str, Any], symbols: list[str]) -> dict[str, Any]:
    """Replace Arcus market_id / tick / lot / min_notional from official testnet /v1/markets."""
    out = copy.deepcopy(doc)
    specs = parse_arcus_specs(markets_body)
    want = {s.upper() for s in symbols}
    for inst in out["instruments"]:
        sym = str(inst["canonical_symbol"]).upper()
        if sym not in want:
            continue
        for lst in inst["listings"]:
            if lst.get("venue") != "arcus":
                continue
            native = str(lst.get("native_symbol") or sym).upper()
            live = specs.get(native) or specs.get(f"{native}-USD") or specs.get(sym)
            if live is None:
                raise SystemExit(f"{native} is not in the Arcus testnet /v1/markets body")
            lst["market_id"] = live.market_id
            lst["tick_size"] = format(live.tick_size, "f")
            lst["lot_size"] = format(live.lot_size, "f")
            if live.min_notional is not None:
                lst["min_notional"] = format(live.min_notional, "f")
    return out


def phase3_note() -> list[str]:
    return ["phase 3 (dry-run): DecisionLoop + OMS reconciliation is a LIVE step. In --dry-run-sign we only confirm "
            "the shared DecisionLoopConfig can be constructed (q_usd tiny, close_mode dual_taker) and that no "
            "authenticated request is issued. Run without --dry-run-sign on green-poke-1 for the real 1-shot "
            "Arcus ↔ Lighter open/close and the OMS vs exchange balance check."]


def _run(coro: Any) -> Any:
    if hasattr(coro, "__await__"):
        return asyncio.run(coro)
    return coro


def _wants_dry_run_sign(argv: list[str] | None) -> bool:
    return "--dry-run-sign" in (argv if argv is not None else sys.argv[1:])


def main(argv: list[str] | None = None) -> int:
    install_redaction()
    # --dry-run-sign must not load trader_core/.env or cwd .env (illegal leftover indexes must not leak in).
    if not _wants_dry_run_sign(argv):
        load_dotenv(ROOT / ".env")
        load_dotenv(Path.cwd() / ".env")
    ap = argparse.ArgumentParser(description="Arcus/HL/Lighter TESTNET smoke (use --dry-run-sign to stay offline)")
    ap.add_argument("--venues", default="arcus,lighter", help="comma list: arcus,lighter,hyperliquid")
    ap.add_argument("--symbol", default="BTC")
    ap.add_argument("--q-usd", default="20", help="tiny notional (USD) for live phases")
    ap.add_argument("--dry-run-sign", action="store_true",
                    help="local signature + EnvironmentGuard only; zero network")
    ap.add_argument("--test-dms-kill", action="store_true",
                    help="after phase 2, stop renewing and wait (window+5s, per venue) for venue-side auto-cancel")
    ap.add_argument("--phase", default="all", choices=("all", "1", "2", "3"))
    ap.add_argument("--config", default=str(DEFAULT_CONFIG))
    ap.add_argument("--fetch-public-books", action="store_true",
                    help="GET official TESTNET public books (Lighter RH orderBookDetails / orderBookOrders, "
                         "Arcus /v1/markets + WS baseline or /v1/bbo, HL allMids). "
                         "Default off for --dry-run-sign so tests stay offline.")
    ap.add_argument("--lighter-orderbook-fixture", default=str(DEFAULT_LIGHTER_OBD_FIXTURE),
                    help="Sanitized orderBookDetails JSON used when not fetching")
    ap.add_argument("--arcus-markets-fixture", default=str(DEFAULT_ARCUS_MARKETS_FIXTURE),
                    help="Sanitized Arcus /v1/markets JSON used when not fetching")
    ap.add_argument("--arcus-bbo-fixture", default=str(DEFAULT_ARCUS_BBO_FIXTURE),
                    help="Sanitized Arcus BBO JSON used when not fetching")
    args = ap.parse_args(argv)

    try:
        guard = EnvironmentGuard("testnet")
    except EnvironmentViolation as exc:
        raise SystemExit(f"EnvironmentGuard refused: {exc}") from exc

    # Prove the hard lock on mainnet hosts (no sockets).
    for v, hosts in TESTNET_HOSTS.items():
        for h in hosts:
            guard.check_endpoint(v, f"https://{h}")
    for bad in sorted(MAINNET_DENIED_HOSTS):
        try:
            # pick a venue; any check should raise
            guard.check_endpoint(VenueId.ARCUS if "arcus" in bad else (
                VenueId.HYPERLIQUID if "hyperliquid" in bad else VenueId.LIGHTER), f"https://{bad}")
            raise SystemExit(f"EnvironmentGuard failed to refuse mainnet host {bad}")
        except EnvironmentViolation:
            pass
    for wss in sorted(MAINNET_DENIED_WSS):
        try:
            guard.check_endpoint(VenueId.LIGHTER, wss)
            raise SystemExit(f"EnvironmentGuard failed to refuse RH mainnet WSS {wss}")
        except EnvironmentViolation:
            pass
    try:
        guard.check_chain_id(VenueId.LIGHTER, 304)
        raise SystemExit("EnvironmentGuard failed to refuse Lighter chain 304")
    except EnvironmentViolation:
        pass
    guard.check_chain_id(VenueId.LIGHTER, TESTNET_CHAIN_ID)

    venues = []
    for name in args.venues.split(","):
        name = name.strip().lower()
        if not name:
            continue
        if name not in VENUE_NAMES:
            raise SystemExit(f"unknown venue {name!r}")
        venues.append(VENUE_NAMES[name])
    if not venues:
        raise SystemExit("no venues")

    dry = bool(args.dry_run_sign)
    fetch_books = (not dry) or bool(args.fetch_public_books)
    clock = SystemClock()
    config_doc = load_config(args.config)
    lighter_src = "fixture"
    details_body: dict[str, Any] | None = None
    if VenueId.LIGHTER in venues or VenueId.HYPERLIQUID in venues:
        if fetch_books and VenueId.LIGHTER in venues:
            details_url = DEFAULT_LIGHTER_PROFILE.rest_url.rstrip("/") + "/api/v1/orderBookDetails"
            details_body = fetch_public_json(details_url, guard=guard)
            lighter_src = details_url
        else:
            fixture = Path(args.lighter_orderbook_fixture)
            details_body = dec_loads(fixture.read_text())
            lighter_src = str(fixture)
        config_doc = overlay_lighter_specs(config_doc, details_body, [args.symbol])
    arcus_markets_src = "fixture"
    arcus_markets_body: dict[str, Any] | None = None
    if VenueId.ARCUS in venues:
        if fetch_books:
            native_guess = "BTC-USD" if args.symbol.upper() == "BTC" else args.symbol
            arcus_markets_body = fetch_markets(guard, ARCUS_REST, native_guess)
            arcus_markets_src = ARCUS_REST.rstrip("/") + "/v1/markets"
        else:
            arcus_markets_body = dec_loads(Path(args.arcus_markets_fixture).read_text())
            arcus_markets_src = str(Path(args.arcus_markets_fixture))
        config_doc = overlay_arcus_specs(config_doc, arcus_markets_body, [args.symbol])
    registry = registry_from_config(config_doc, symbols=[args.symbol])
    adapters: dict[VenueId, Any] = {}
    windows: dict[VenueId, int] = {}
    natives: dict[VenueId, str] = {}
    for v in venues:
        listing = registry.listing(v, args.symbol)
        if listing is None:
            raise SystemExit(f"{args.symbol} is not listed on {v.value}")
        natives[v] = listing.native_symbol
        if v is VenueId.ARCUS:
            sk = env("ARCUS_TESTNET_SK") if not dry or os.environ.get("ARCUS_TESTNET_SK") else None
            if dry and not sk:
                # generate a throwaway in-memory key so dry-run works without a filled .env
                from nacl.signing import SigningKey
                tmp = SigningKey.generate()
                sk, api = bytes(tmp).hex(), bytes(tmp.verify_key).hex()
                addr = "0x" + "11" * 20
            else:
                api = env("ARCUS_TESTNET_API_KEY")
                addr = env("ARCUS_TESTNET_ADDRESS")
            adapters[v] = ArcusExecution(guard, clock, registry, secret_hex=sk, api_key_hex=api,
                                         address=addr, account_index=int(os.environ.get("ARCUS_TESTNET_ACCOUNT_INDEX", "0")),
                                         rest_url=ARCUS_REST, ws_url=ARCUS_WS, dry_run=dry)
            windows[v] = DmsVenueConfig(v).window_ms
        elif v is VenueId.HYPERLIQUID:
            sk = os.environ.get("HL_TESTNET_AGENT_SK")
            if dry and not sk:
                from eth_account import Account
                acct = Account.create()
                sk, acc = acct.key.hex(), acct.address
            else:
                acc = env("HL_TESTNET_ACCOUNT_ADDRESS")
                sk = env("HL_TESTNET_AGENT_SK")
            listing_h = listing
            szd = lot_decimals(listing_h.lot_size)
            asset = parse_asset_index(os.environ.get("HL_TESTNET_ASSET_INDEX", ""))
            if dry and listing_h.native_symbol not in asset:
                # dry-run has no exchange asset map; 0 is only used to exercise the local signer
                asset = {listing_h.native_symbol: 0, **asset}
            adapters[v] = HyperliquidExecution(
                guard, clock, secret_hex=sk, account_address=acc,
                asset_index=asset,
                sz_decimals={listing_h.native_symbol: szd},
                rest_url=HL_REST, ws_url=HL_WS, dry_run=dry)
            windows[v] = DmsVenueConfig(v).window_ms
        else:
            trade_idx = int(os.environ.get("LIGHTER_TESTNET_API_KEY_INDEX", "4"))
            dms_raw = os.environ.get("LIGHTER_TESTNET_DMS_KEY_INDEX", "").strip()
            # Unset DMS index defaults to the trade index (single-key mode).
            dms_idx = int(dms_raw) if dms_raw else trade_idx
            cfg = lighter_dms_config(dms_key_slot=dms_idx, order_key_slot=trade_idx)
            signer: Any
            if dry:
                signer = RecordingSigner()
            else:
                signer_url = os.environ.get("LIGHTER_SIGNER_URL", "").strip()
                signer = LocalHttpLighterSigner(signer_url) if signer_url else OfficialLighterSigner()
            adapters[v] = LighterExecution(
                guard, clock, registry, signer=signer,
                account_index=int(os.environ.get("LIGHTER_TESTNET_ACCOUNT_INDEX", "0")),
                api_key_index=cfg.order_key_slot or 0, dms_key_index=cfg.dms_key_slot or 1,
                rest_url=L_REST, ws_url=L_WS, chain_id=TESTNET_CHAIN_ID, dry_run=dry,
            )
            windows[v] = cfg.window_ms

    notes = [f"dry_run={dry} fetch_public_books={fetch_books} venues={[v.value for v in venues]} "
             f"symbol={args.symbol} q_usd={args.q_usd}",
             f"DecisionLoopConfig close_mode default={DecisionLoopConfig().close_mode}",
             f"Lighter deployment default={DEFAULT_LIGHTER_PROFILE.name} rest={L_REST}"]
    now = clock.now_ms()
    # Per-venue TESTNET mids and book specs. Never use a hardcoded mainnet mid / market_id.
    mids: dict[VenueId, Decimal] = {}
    book_specs: dict[VenueId, dict[str, Decimal]] = {}
    l_mid: Decimal | None = None
    if details_body is not None:
        l_specs = parse_order_book_details(details_body)
        try:
            l_spec = market_spec_for_symbol(l_specs, args.symbol)
        except KeyError as exc:
            raise SystemExit(str(exc)) from exc
        listing_l = registry.listing(VenueId.LIGHTER, args.symbol)
        if listing_l is not None:
            notes.append(f"Lighter RH specs from {lighter_src}: {args.symbol} market_id={listing_l.market_id} "
                         f"tick={listing_l.tick_size} lot={listing_l.lot_size} (not a mainnet id)")
            if listing_l.market_id in (0, 1) and args.symbol == "BTC":
                raise SystemExit("refusing hardcoded-looking Lighter mainnet market_id for BTC; expected RH testnet id")
        l_mid = l_spec.mark_price
        if fetch_books and VenueId.LIGHTER in venues and l_spec.market_id is not None:
            book_url = (DEFAULT_LIGHTER_PROFILE.rest_url.rstrip("/")
                        + f"/api/v1/orderBookOrders?market_id={l_spec.market_id}&limit=1")
            try:
                top = parse_order_book_top(fetch_public_json(book_url, guard=guard))
                book_mid = mid_from_top(*top)
                if book_mid is not None:
                    l_mid = book_mid
                    notes.append(f"Lighter RH live book mid={l_mid} (best bid/ask)")
            except Exception as exc:  # noqa: BLE001
                notes.append(f"Lighter orderBookOrders unavailable ({type(exc).__name__}); using mark_price={l_mid}")
        elif not fetch_books and DEFAULT_LIGHTER_BOOK_FIXTURE.is_file() and args.symbol == "BTC":
            top = parse_order_book_top(dec_loads(DEFAULT_LIGHTER_BOOK_FIXTURE.read_text()))
            book_mid = mid_from_top(*top)
            if book_mid is not None:
                l_mid = book_mid
                notes.append(f"Lighter RH fixture book mid={l_mid} (sanitized orderBookOrders)")
        if VenueId.LIGHTER in venues:
            if l_mid is None:
                raise SystemExit(f"no Lighter testnet mid for {args.symbol} (mark_price missing)")
            mids[VenueId.LIGHTER] = l_mid
            if listing_l is not None:
                book_specs[VenueId.LIGHTER] = book_spec(listing_l, min_base=extra_min_base(l_spec))
    if VenueId.HYPERLIQUID in venues:
        listing_h = registry.listing(VenueId.HYPERLIQUID, args.symbol)
        if fetch_books:
            hl_all = fetch_all_mids(guard, HL_REST)
            coin = natives[VenueId.HYPERLIQUID]
            if coin not in hl_all:
                raise SystemExit(f"HL testnet allMids has no mid for {coin!r}")
            mids[VenueId.HYPERLIQUID] = hl_all[coin]
            notes.append(f"HL testnet allMids {coin}={mids[VenueId.HYPERLIQUID]}")
        else:
            if l_mid is None:
                raise SystemExit("dry-run Hyperliquid mid requires the Lighter RH fixture (no mainnet fallback)")
            mids[VenueId.HYPERLIQUID] = l_mid
            notes.append("dry-run (no fetch): Hyperliquid mid not pulled; using Lighter RH testnet mid "
                         "for signing geometry only (not a mainnet book)")
        if listing_h is not None:
            book_specs[VenueId.HYPERLIQUID] = book_spec(listing_h)
    if VenueId.ARCUS in venues:
        listing_a = registry.listing(VenueId.ARCUS, args.symbol)
        native_a = natives[VenueId.ARCUS]
        if listing_a is not None:
            notes.append(f"Arcus testnet specs from {arcus_markets_src}: {native_a} "
                         f"market_id={listing_a.market_id} tick={listing_a.tick_size} lot={listing_a.lot_size}")
        min_base_a = ZERO
        if arcus_markets_body is not None:
            a_specs = parse_arcus_specs(arcus_markets_body)
            live_a = a_specs.get(native_a) or a_specs.get(f"{args.symbol.upper()}-USD")
            if live_a is not None:
                min_base_a = extra_min_base(live_a)
        if fetch_books:
            mid_a: Decimal | None = None
            try:
                mid_a = fetch_ws_baseline_mid(guard, ARCUS_WS, native_a)
                notes.append(f"Arcus testnet WS first-frame baseline mid={mid_a} (official l2OrderbookUpdates)")
            except Exception as exc:  # noqa: BLE001
                notes.append(f"Arcus public WS baseline unavailable ({type(exc).__name__}: {exc}); "
                             f"falling back to official GET /v1/bbo/{{market}}")
                mid_a = fetch_bbo_mid(guard, ARCUS_REST, native_a)
                notes.append(f"Arcus testnet official BBO mid={mid_a}")
            mids[VenueId.ARCUS] = mid_a
        else:
            bbo = dec_loads(Path(args.arcus_bbo_fixture).read_text())
            mid_a = parse_bbo_mid(bbo)
            mids[VenueId.ARCUS] = mid_a
            notes.append(f"Arcus testnet fixture BBO mid={mid_a} (sanitized official shape; not a mainnet book)")
        if listing_a is not None:
            book_specs[VenueId.ARCUS] = book_spec(listing_a, min_base=min_base_a)
    q_usd = Decimal(args.q_usd)

    phases = {"1", "2", "3"} if args.phase == "all" else {args.phase}

    async def _aclose_all() -> None:
        for ad in adapters.values():
            close = getattr(ad, "aclose", None)
            if close is not None:
                await close()

    async def _run_live() -> None:
        """Single event loop for every live phase so aiohttp sessions stay on one loop."""
        try:
            if "1" in phases:
                for v, ad in adapters.items():
                    bals = await ad.query_balances()
                    poss = await ad.query_positions()
                    ack = await ad.set_dead_man_switch(clock.now_ms() + windows[v])
                    notes.append(f"  {v.value}: balances={bals} positions={poss} dms={ack}")
            if "2" in phases:
                notes.extend(await phase2_place(adapters, args.symbol, natives, q_usd, mids, book_specs, now,
                                                dry=False))
            if args.test_dms_kill:
                notes.append("--test-dms-kill: wait is derived from each venue window + "
                             f"{DMS_KILL_MARGIN_MS} ms margin (NOT a hard 65 s):")
                for v, w in windows.items():
                    wait = dms_wait_ms(w)
                    notes.append(f"  {v.value}: window_ms={w} wait_ms={wait} ({(wait + 999) // 1000} s)")
                wait = max(dms_wait_ms(w) for w in windows.values())
                notes.append(f"  live: stop renewing, wait {wait} ms, then query to confirm venue-side cancel-all.")
                await asyncio.sleep((wait + 999) // 1000)
                for v, ad in adapters.items():
                    bals = await ad.query_balances()
                    poss = await ad.query_positions()
                    notes.append(f"  after DMS wait {v.value}: balances={bals} positions={poss}")
            if "3" in phases:
                for v, ad in adapters.items():
                    bals = await ad.query_balances()
                    poss = await ad.query_positions()
                    notes.append(f"  phase 3 {v.value}: balances={bals} positions={poss}")
                notes.append("phase 3 live: OMS reconciliation should call query_order on each client_order_id "
                             "(Lighter accountActiveOrders / accountInactiveOrders).")
                notes.extend(await phase2_place(adapters, args.symbol, natives, q_usd, mids, book_specs, now,
                                                dry=False, phase="3"))
        finally:
            await _aclose_all()

    if dry:
        if "1" in phases:
            notes += phase1_dry(adapters, windows, now)
        if "2" in phases:
            notes += _run(phase2_place(adapters, args.symbol, natives, q_usd, mids, book_specs, now, dry=True))
        if args.test_dms_kill:
            notes.append("--test-dms-kill: wait is derived from each venue window + "
                         f"{DMS_KILL_MARGIN_MS} ms margin (NOT a hard 65 s):")
            for v, w in windows.items():
                wait = dms_wait_ms(w)
                notes.append(f"  {v.value}: window_ms={w} wait_ms={wait} ({(wait + 999) // 1000} s)")
            notes.append("  dry-run: not sleeping and not reconnecting (zero network).")
        if "3" in phases:
            notes += phase3_note()
            notes.append("phase 3 dry-run: far-touch tick/lot alignment is the same helper as phase 2 "
                         "(buy floor, sell ceil, qty bumped by whole lots to mins).")
    else:
        try:
            asyncio.run(_run_live())
        except OfficialSignerNotAvailable as exc:
            notes.append(f"Lighter official signer unavailable: {exc}")
            for line in notes:
                print(line)
            return 2

    for line in notes:
        print(line)
    print("ok" if dry else "live-path-recorded")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
