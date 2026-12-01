"""Quota-aware provider route selection.

Standard library only. This module never reads credential files or environment
secrets. Pool snapshots come from explicitly configured bridges (local JSON
files, authorized commands, or authorized HTTP endpoints) that emit the
normalized snapshot schema documented in QUOTAS.md.
"""

from __future__ import annotations

import argparse
import datetime as dt
import http.client
import json
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

OK = "ok"
EXHAUSTED = "exhausted"
STALE = "stale"
UNKNOWN = "unknown"
BLOCKED = "blocked"
WINDOW_STATUSES = frozenset({OK, EXHAUSTED, STALE, UNKNOWN})

PROVIDERS = frozenset({
    "codex_app_server",
    "gemini_cli",
    "official_query",
    "cc_switch",
    "tt_switch",
    "ioa_command",
    "ioa_file",
    "ioa_http",
})
BRIDGE_TYPES = frozenset({"file", "command", "http"})
CREDENTIAL_KEY_HINTS = (
    "token", "secret", "password", "passwd", "api_key", "apikey",
    "authorization", "credential", "cookie", "private_key",
)
DEFAULT_MAX_SNAPSHOT_AGE_S = 900
DEFAULT_BRIDGE_TIMEOUT_S = 10
DEFAULT_PRIORITY = 100
MAX_BRIDGE_BYTES = 1 << 20


class BridgeError(Exception):
    """Expected failure of one snapshot bridge. The message is safe to display."""


def utc_now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _parse_time(value: Any) -> dt.datetime | None:
    """Parse an ISO-8601 timestamp that carries a timezone; anything else is None."""
    if not isinstance(value, str) or not value:
        return None
    text = value[:-1] + "+00:00" if value[-1] in "Zz" else value
    try:
        parsed = dt.datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(dt.timezone.utc)


def _resolve_now(now: Any) -> dt.datetime:
    if now is None:
        return utc_now()
    if not isinstance(now, dt.datetime) or now.tzinfo is None:
        raise ValueError("now must be a timezone-aware datetime")
    return now


def _check_str_list(value: Any, where: str) -> None:
    if (not isinstance(value, list) or not value
            or not all(isinstance(item, str) and item for item in value)):
        raise ValueError(f"{where} must be a non-empty list of non-empty strings")


def _reject_credential_keys(node: Any, path: str) -> None:
    if isinstance(node, Mapping):
        for key, value in node.items():
            normalized = str(key).lower().replace("-", "_")
            if any(hint in normalized for hint in CREDENTIAL_KEY_HINTS):
                raise ValueError(
                    f"{path}.{key}: credential-like key; config must not contain secrets")
            _reject_credential_keys(value, f"{path}.{key}")
    elif isinstance(node, list):
        for index, item in enumerate(node):
            _reject_credential_keys(item, f"{path}[{index}]")


def validate_config(config: Any) -> Mapping[str, Any]:
    """Check the config shape and return it unchanged. Raises ValueError."""
    if not isinstance(config, Mapping):
        raise ValueError("config must be a mapping")
    _reject_credential_keys(config, "config")
    pools = config.get("pools")
    if not isinstance(pools, Mapping) or not pools:
        raise ValueError("config.pools must be a non-empty mapping")
    for name, pool in pools.items():
        _validate_pool(name, pool)
    routes = config.get("routes")
    if not isinstance(routes, list) or not routes:
        raise ValueError("config.routes must be a non-empty list")
    names: set[str] = set()
    for index, route in enumerate(routes):
        _validate_route(index, route, pools, names)
    prefs = config.get("modelPreferences", {})
    if not isinstance(prefs, Mapping):
        raise ValueError("modelPreferences must map agent names to preferences")
    for agent, pref in prefs.items():
        if not isinstance(pref, Mapping):
            raise ValueError(f"invalid preferences for {agent}")
        _check_str_list(pref.get("preferred"), f"{agent}.preferred")
        economy = pref.get("economy", [])
        if economy != []:
            _check_str_list(economy, f"{agent}.economy")
        if set(pref["preferred"]).intersection(economy):
            raise ValueError("preferred and economy models overlap")
        threshold = pref.get("economyAtPercent", 20)
        if not _is_number(threshold) or not 0 <= threshold <= 20:
            raise ValueError("economyAtPercent must be between 0 and 20")
    return config


def _validate_pool(name: str, pool: Any) -> None:
    where = f"pools.{name}"
    if not isinstance(pool, Mapping):
        raise ValueError(f"{where} must be a mapping")
    if pool.get("provider") not in PROVIDERS:
        raise ValueError(f"{where}.provider must be one of {sorted(PROVIDERS)}")
    _check_str_list(pool.get("windows"), f"{where}.windows")
    if len(set(pool["windows"])) != len(pool["windows"]):
        raise ValueError(f"{where}.windows must not repeat names")
    limit = pool.get("max_concurrency")
    if not _is_int(limit) or limit < 1:
        raise ValueError(f"{where}.max_concurrency must be an integer >= 1")
    max_age = pool.get("max_snapshot_age_s", DEFAULT_MAX_SNAPSHOT_AGE_S)
    if not _is_number(max_age) or max_age <= 0:
        raise ValueError(f"{where}.max_snapshot_age_s must be a positive number")
    _validate_source(where, pool.get("source"))


def _validate_source(where: str, source: Any) -> None:
    where = f"{where}.source"
    if not isinstance(source, Mapping):
        raise ValueError(f"{where} must be a mapping")
    kind = source.get("type")
    if kind == "file":
        if not isinstance(source.get("path"), str) or not source["path"]:
            raise ValueError(f"{where}.path must be a non-empty string")
    elif kind == "command":
        _check_str_list(source.get("argv"), f"{where}.argv")
    elif kind == "http":
        url = source.get("url")
        parts = urllib.parse.urlsplit(url) if isinstance(url, str) else None
        if parts is None or parts.scheme not in ("http", "https") or not parts.hostname:
            raise ValueError(f"{where}.url must be an http or https URL")
        if parts.username is not None or parts.password is not None:
            raise ValueError(f"{where}.url must not embed user information")
    else:
        raise ValueError(f"{where}.type must be one of {sorted(BRIDGE_TYPES)}")
    timeout = source.get("timeout_s", DEFAULT_BRIDGE_TIMEOUT_S)
    if not _is_number(timeout) or timeout <= 0:
        raise ValueError(f"{where}.timeout_s must be a positive number")


def _validate_route(index: int, route: Any, pools: Mapping[str, Any], names: set[str]) -> None:
    where = f"routes[{index}]"
    if not isinstance(route, Mapping):
        raise ValueError(f"{where} must be a mapping")
    name = route.get("name")
    if not isinstance(name, str) or not name:
        raise ValueError(f"{where}.name must be a non-empty string")
    if name in names:
        raise ValueError(f"{where}.name {name!r} is duplicated")
    names.add(name)
    pool = route.get("pool")
    if not isinstance(pool, str) or pool not in pools:
        raise ValueError(f"{where}.pool must name a configured pool")
    for field in ("agent", "model"):
        if not isinstance(route.get(field), str) or not route[field]:
            raise ValueError(f"{where}.{field} must be a non-empty string")
    _check_str_list(route.get("argv"), f"{where}.argv")
    _check_str_list(route.get("roles"), f"{where}.roles")
    _check_str_list(route.get("difficulties"), f"{where}.difficulties")
    if not _is_int(route.get("priority", DEFAULT_PRIORITY)):
        raise ValueError(f"{where}.priority must be an integer")


def _validate_occupied(occupied: Any, pools: Mapping[str, Any]) -> dict[str, int]:
    if occupied is None:
        return {}
    if not isinstance(occupied, Mapping):
        raise ValueError("occupied must be a mapping of pool name -> active count")
    for pool, count in occupied.items():
        if pool not in pools:
            raise ValueError(f"occupied references unknown pool {pool!r}")
        if not _is_int(count) or count < 0:
            raise ValueError(f"occupied[{pool!r}] must be an integer >= 0")
    return dict(occupied)


def load_config(path: str | Path) -> dict[str, Any]:
    """Load and validate a JSON config. Relative file bridge paths resolve against the config file."""
    config_path = Path(path)
    with config_path.open(encoding="utf-8") as handle:
        config = json.load(handle)
    validate_config(config)
    base = config_path.resolve().parent
    for pool in config["pools"].values():
        source = pool["source"]
        if source["type"] == "file" and not Path(source["path"]).is_absolute():
            source["path"] = str(base / source["path"])
    return config


def window_status(window: Any, now: dt.datetime) -> str:
    """Classify one window snapshot as ok, exhausted, stale, or unknown."""
    if not isinstance(window, Mapping):
        return UNKNOWN
    declared = window.get("status")
    if declared is not None and declared not in WINDOW_STATUSES:
        return UNKNOWN
    if declared in (STALE, UNKNOWN):
        return declared
    remaining = window.get("remaining")
    if declared == EXHAUSTED or (_is_number(remaining) and remaining <= 0):
        resets_at = _parse_time(window.get("resets_at"))
        if resets_at is not None and resets_at <= now:
            return STALE  # the window should have reset; re-query before trusting it
        return EXHAUSTED
    if declared == OK or (_is_number(remaining) and remaining > 0):
        return OK
    return UNKNOWN


def evaluate_pool(name: str, pool: Mapping[str, Any], fetched: Any, now: dt.datetime) -> dict[str, Any]:
    """Compute per-window status for one pool from its collected snapshot entry."""
    windows = pool["windows"]
    if not isinstance(fetched, Mapping) or not isinstance(fetched.get("data"), Mapping):
        error = fetched.get("error") if isinstance(fetched, Mapping) else None
        return _pool_result(name, pool, {w: UNKNOWN for w in windows}, None, error or "no snapshot")
    data = fetched["data"]
    captured = _parse_time(data.get("captured_at"))
    snapshot_state = None
    if captured is None:
        snapshot_state = UNKNOWN
    else:
        age = (now - captured).total_seconds()
        max_age = pool.get("max_snapshot_age_s", DEFAULT_MAX_SNAPSHOT_AGE_S)
        if age < 0:
            snapshot_state = UNKNOWN
        elif age > max_age:
            snapshot_state = STALE
    reported = data.get("windows") if isinstance(data.get("windows"), Mapping) else {}
    statuses: dict[str, str] = {}
    for window in windows:
        if window not in reported:
            statuses[window] = UNKNOWN
        elif snapshot_state is not None:
            statuses[window] = snapshot_state
        else:
            statuses[window] = window_status(reported[window], now)
    captured_text = captured.isoformat() if captured is not None else None
    result = _pool_result(name, pool, statuses, captured_text, None)
    percentages = []
    for key in windows:
        entry = reported.get(key) or {}
        if statuses[key] == EXHAUSTED:
            percentages.append(0)
        elif statuses[key] == OK:
            remaining = entry.get("remaining")
            if _is_number(remaining):
                if entry.get("unit") == "percent" and 0 <= remaining <= 100:
                    percentages.append(remaining)
                elif _is_number(entry.get("limit")) and 0 <= remaining <= entry["limit"] and entry["limit"] > 0:
                    percentages.append(remaining * 100 / entry["limit"])
    result["remainingPercent"] = min(percentages) if percentages and all(
        status in (OK, EXHAUSTED) for status in statuses.values()) else None
    return result


def _pool_result(name: str, pool: Mapping[str, Any], statuses: dict[str, str],
                 captured_at: str | None, error: str | None) -> dict[str, Any]:
    status = OK if all(state == OK for state in statuses.values()) else BLOCKED
    return {
        "pool": name,
        "provider": pool["provider"],
        "status": status,
        "windows": statuses,
        "captured_at": captured_at,
        "error": error,
    }


def evaluate_pools(config: Any, *, now: dt.datetime | None = None,
                   snapshots: Mapping[str, Any] | None = None,
                   names: Iterable[str] | None = None) -> dict[str, dict[str, Any]]:
    """Evaluate pools. Fetches snapshots through bridges unless snapshots is given."""
    validate_config(config)
    selected = list(config["pools"]) if names is None else list(names)
    unknown = [name for name in selected if name not in config["pools"]]
    if unknown:
        raise ValueError(f"unknown pool(s): {', '.join(map(str, unknown))}")
    if snapshots is None:
        snapshots = collect_snapshots(config, selected)
    now = _resolve_now(now)
    return {name: evaluate_pool(name, config["pools"][name], snapshots.get(name), now)
            for name in selected}


def collect_snapshots(config: Any, names: Iterable[str] | None = None) -> dict[str, dict[str, Any]]:
    """Run each pool's bridge. Returns {pool: {"data": dict|None, "error": str|None}}."""
    validate_config(config)
    selected = list(config["pools"]) if names is None else list(names)
    fetched: dict[str, dict[str, Any]] = {}
    for name in selected:
        if name not in config["pools"]:
            raise ValueError(f"unknown pool {name!r}")
        try:
            data = _read_bridge(config["pools"][name]["source"])
            fetched[name] = {"data": data, "error": None}
        except BridgeError as exc:
            fetched[name] = {"data": None, "error": str(exc)}
    return fetched


def _read_bridge(source: Mapping[str, Any]) -> dict[str, Any]:
    kind = source["type"]
    timeout = source.get("timeout_s", DEFAULT_BRIDGE_TIMEOUT_S)
    if kind == "file":
        text = _read_file(source["path"])
    elif kind == "command":
        text = _run_command(source["argv"], timeout)
    else:
        text = _fetch_http(source["url"], timeout)
    return _parse_snapshot(text)


def _bounded(raw: bytes) -> str:
    if len(raw) > MAX_BRIDGE_BYTES:
        raise BridgeError("bridge output exceeds size limit")
    return raw.decode("utf-8", errors="replace")


def _read_file(path: str) -> str:
    try:
        with open(path, "rb") as handle:
            raw = handle.read(MAX_BRIDGE_BYTES + 1)
    except OSError:
        raise BridgeError("file bridge: file unreadable") from None
    return _bounded(raw)


def _run_command(argv: list[str], timeout: float) -> str:
    # stderr is discarded so a failing bridge cannot echo secrets into results.
    try:
        proc = subprocess.run(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        raise BridgeError("command bridge: timed out") from None
    except OSError:
        raise BridgeError("command bridge: could not start") from None
    if proc.returncode != 0:
        raise BridgeError(f"command bridge: exited with status {proc.returncode}")
    return _bounded(proc.stdout)


def _fetch_http(url: str, timeout: float) -> str:
    request = urllib.request.Request(url, headers={"Accept": "application/json"}, method="GET")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read(MAX_BRIDGE_BYTES + 1)
    except urllib.error.HTTPError as exc:
        exc.close()
        raise BridgeError("http bridge: request failed") from None
    except (OSError, ValueError, http.client.HTTPException):
        raise BridgeError("http bridge: request failed") from None
    return _bounded(raw)


def _parse_snapshot(text: str) -> dict[str, Any]:
    try:
        data = json.loads(text)
    except ValueError:
        raise BridgeError("bridge returned invalid JSON") from None
    if not isinstance(data, dict):
        raise BridgeError("bridge returned a non-object snapshot")
    return data


def _route_matches(route: Mapping[str, Any], role: str, difficulty: str) -> bool:
    roles = route["roles"]
    difficulties = route["difficulties"]
    return (role in roles or "*" in roles) and (difficulty in difficulties or "*" in difficulties)


def select_route(config: Any, role: str, difficulty: str, occupied: Mapping[str, int] | None,
                 *, now: dt.datetime | None = None,
                 snapshots: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Return the first eligible route for role and difficulty, or raise ValueError.

    occupied maps pool name -> active runs sharing that account. snapshots is an
    optional output of collect_snapshots(); when omitted, only the pools used by
    candidate routes are fetched through their bridges.
    """
    validate_config(config)
    if not isinstance(role, str) or not role:
        raise ValueError("role must be a non-empty string")
    if not isinstance(difficulty, str) or not difficulty:
        raise ValueError("difficulty must be a non-empty string")
    active_counts = _validate_occupied(occupied, config["pools"])

    candidates = sorted(
        (route for route in config["routes"] if _route_matches(route, role, difficulty)),
        key=lambda route: route.get("priority", DEFAULT_PRIORITY),
    )
    if not candidates:
        raise ValueError(f"no route configured for role={role!r} difficulty={difficulty!r}")

    needed = {route["pool"] for route in candidates}
    states = evaluate_pools(config, now=now, snapshots=snapshots, names=needed)
    preferences = config.get("modelPreferences", {})
    rejected: list[str] = []
    ranked = []
    for route in candidates:
        agent, model = route["agent"], route["model"]
        pref = preferences.get(agent)
        if not pref:
            ranked.append((0, 0, route))
            continue
        preferred = pref["preferred"]
        economy = pref.get("economy", [])
        if model in economy:
            levels = [states[r["pool"]].get("remainingPercent") for r in candidates
                      if r["agent"] == agent and r["model"] in preferred]
            if not levels or any(x is None or x > pref.get("economyAtPercent", 20) for x in levels):
                rejected.append(f"{route['name']}: preferred pool above threshold or unmeasured")
                continue
            ranked.append((-1, economy.index(model), route))
        elif model in preferred:
            ranked.append((0, preferred.index(model), route))
        else:
            rejected.append(f"{route['name']}: model outside configured preferences")
    # Apply each agent's model order, then arbitrate between agents by route priority.
    by_agent = {}
    for tier, model_order, route in sorted(ranked, key=lambda item: item[:2]):
        by_agent.setdefault(route["agent"], []).append(route)
    candidates = []
    while by_agent:
        agent = min(by_agent, key=lambda key: by_agent[key][0].get("priority", DEFAULT_PRIORITY))
        candidates.append(by_agent[agent].pop(0))
        if not by_agent[agent]:
            del by_agent[agent]

    for route in candidates:
        pool_name = route["pool"]
        state = states[pool_name]
        if state["status"] != OK:
            problems = ", ".join(f"{window}={status}"
                                 for window, status in state["windows"].items() if status != OK)
            rejected.append(f"{route['name']}: pool {pool_name} {problems}")
            continue
        limit = config["pools"][pool_name]["max_concurrency"]
        active = active_counts.get(pool_name, 0)
        if active >= limit:
            rejected.append(f"{route['name']}: pool {pool_name} concurrency full ({active}/{limit})")
            continue
        return {
            "route": route["name"],
            "agent": route["agent"],
            "pool": pool_name,
            "provider": config["pools"][pool_name]["provider"],
            "model": route["model"],
            "argv": [part.replace("{model}", route["model"]) for part in route["argv"]],
            "reason": (f"selected {route['name']} for role={role} difficulty={difficulty}: "
                       f"pool {pool_name} windows ok, concurrency {active + 1}/{limit}"),
            "rejected": rejected,
        }
    raise ValueError(f"no eligible route for role={role!r} difficulty={difficulty!r}: "
                     + "; ".join(rejected))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Select a provider route from quota snapshots.")
    parser.add_argument("--config", required=True, help="path to a quotas config JSON file")
    parser.add_argument("--role", required=True)
    parser.add_argument("--difficulty", required=True)
    parser.add_argument("--occupied", default="{}", help='JSON object, e.g. {"codex-main": 1}')
    parser.add_argument("--now", help="ISO-8601 time with timezone (default: current UTC time)")
    args = parser.parse_args(argv)
    try:
        config = load_config(args.config)
        now = _parse_time(args.now) if args.now else None
        if args.now and now is None:
            raise ValueError("--now must be ISO-8601 with a timezone")
        occupied = json.loads(args.occupied)
        route = select_route(config, args.role, args.difficulty, occupied, now=now)
    except (OSError, ValueError) as exc:
        print(f"quotas: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(route, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
