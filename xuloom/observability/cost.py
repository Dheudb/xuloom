"""Model prices, request cost and the per-task spending cap.

Prices are per million tokens in USD (default) or CNY, without automatic FX conversion. Xuloom ships no price list (they change and
differ between providers); set them for the models you use, either in
``~/.xuloom/pricing.json``::

    {"models": {
        "claude-sonnet-*": {"input": 3, "output": 15, "cache_write": 3.75, "cache_read": 0.3},
        "gpt-4.1":         {"input": 2, "output": 8}
    }}

or with ``EngineConfig(model_prices={...})``, which takes precedence. Keys are
exact model IDs or ``fnmatch`` patterns; an exact ID wins over a pattern.

Token counts follow the engine's usage record: ``input_tokens`` excludes cache
reads and writes, which are priced separately (``cache_write`` / ``cache_read``
default to the input price, which over- rather than under-estimates).

``EngineConfig(max_cost_usd=...)`` (env ``XULOOM_MAX_COST_USD``) caps one task,
subagents included: before each model request the engine stops with reason
``cost_limit`` once the task's priced cost reached the cap, or when the model
about to be called has no price. The request in flight may overshoot the cap.
"""
from __future__ import annotations

import fnmatch
import json
import math
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Mapping, Optional, Tuple

__all__ = ["ModelPrice", "CostMeter", "CostLimitError", "load_prices", "load_pricing_settings",
           "save_pricing_settings", "pricing_path"]


class CostLimitError(RuntimeError):
    """A model request was refused before it started because of the task cost cap."""


@dataclass(frozen=True)
class ModelPrice:
    input: float
    output: float
    cache_write: Optional[float] = None
    cache_read: Optional[float] = None
    currency: str = "USD"

    @classmethod
    def coerce(cls, value: Any) -> "ModelPrice":
        if isinstance(value, ModelPrice):
            price = value
        elif isinstance(value, Mapping):
            unknown = set(value) - {"input", "output", "cache_write", "cache_read", "currency"}
            if unknown:
                raise ValueError("Unknown price field(s): " + ", ".join(sorted(unknown)))
            if any(isinstance(item, bool) for key, item in value.items() if key != "currency"):
                raise ValueError("Prices must be numbers, not booleans")
            values = {key: (item if key == "currency" else None if item is None else float(item)) for key, item in value.items()}
            if values.get("input") is None or values.get("output") is None:
                raise ValueError("A model price needs input and output prices")
            price = cls(**values)  # type: ignore[arg-type]
        else:
            raise TypeError("A model price is a ModelPrice or a mapping with input/output prices")
        if price.currency not in ("USD", "CNY"):
            raise ValueError("Price currency must be USD or CNY")
        for name in ("input", "output", "cache_write", "cache_read"):
            item = getattr(price, name)
            if (name in {"input", "output"} and item is None) or isinstance(item, bool):
                raise ValueError(f"Price {name} must be a non-negative number")
            if item is not None and (not math.isfinite(item) or item < 0):
                raise ValueError(f"Price {name} must be a non-negative number")
        return price

    def cost(self, usage: Mapping[str, Any]) -> float:
        def tokens(name):
            return max(0, int(usage.get(name, 0) or 0))
        cache_write = self.input if self.cache_write is None else self.cache_write
        cache_read = self.input if self.cache_read is None else self.cache_read
        return (tokens("input_tokens") * self.input + tokens("output_tokens") * self.output
                + tokens("cache_creation_input_tokens") * cache_write
                + tokens("cache_read_input_tokens") * cache_read) / 1_000_000


def price_dict(price: ModelPrice) -> Dict[str, Any]:
    """Default USD remains compatible with existing settings and extensions."""
    return {key: value for key, value in vars(price).items()
            if value is not None and not (key == "currency" and value == "USD")}


def cost_totals(record: Mapping[str, Any]) -> Dict[str, float]:
    """Read native totals or pre-currency USD session metadata without counting it twice."""
    totals = {str(key): float(value) for key, value in (record.get("amounts") or {}).items()}
    if record.get("usd") or ("amounts" not in record):
        totals.setdefault("USD", float(record.get("usd", 0) or 0))
    return totals


def add_cost(record: Dict[str, Any], amount: float, currency: str) -> None:
    totals = cost_totals(record)
    # A legacy zero is not a second currency in an otherwise CNY-only session.
    if currency != "USD" and totals.get("USD") == 0 and "amounts" not in record:
        totals.pop("USD")
    totals[currency] = totals.get(currency, 0) + amount
    record["amounts"] = totals
    record["usd"] = totals.get("USD", 0.0)


def format_costs(amounts: Mapping[str, float]) -> str:
    return " + ".join(("¥" if key == "CNY" else "$") + f"{value:.4f}"
                      for key, value in sorted((amounts or {"USD": 0.0}).items()))


def pricing_path(home: Optional[Path] = None) -> Path:
    from xuloom.branding import user_configuration_directory
    return user_configuration_directory(home) / "pricing.json"


def load_prices(path: Optional[Path] = None) -> Dict[str, ModelPrice]:
    """Read ``pricing.json``; a missing file means no prices, a malformed one raises ``ValueError``."""
    return load_pricing_settings(path)[0]


def load_pricing_settings(path: Optional[Path] = None) -> Tuple[Dict[str, ModelPrice], Optional[float]]:
    """Compatibility view of one pricing snapshot: ``(prices, max_cost_usd)``."""
    prices, cap, _ = load_pricing_snapshot(path)
    return prices, cap


def load_pricing_snapshot(path: Optional[Path] = None) -> Tuple[Dict[str, ModelPrice], Optional[float], Optional[float]]:
    """Read model prices and both currency caps from the same file version."""
    path = Path(path) if path is not None else pricing_path()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}, None, None
    except (OSError, json.JSONDecodeError) as error:
        raise ValueError(f"Cannot read {path}: {error}") from error
    cap = raw.get("max_cost_usd") if isinstance(raw, dict) else None
    if cap is not None and (isinstance(cap, bool) or not isinstance(cap, (int, float)) or not math.isfinite(cap) or cap < 0):
        raise ValueError(f"{path}: max_cost_usd must be a non-negative number")
    cny_cap = _validate_cap(raw.get("max_cost_cny") if isinstance(raw, dict) else None, "max_cost_cny")
    return _parse_models(path, raw), (None if cap is None else float(cap)), cny_cap


def _validate_cap(value: Any, name: str) -> Optional[float]:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
        raise ValueError(f"{name} must be a non-negative number")
    return float(value)


def load_cny_limit(path: Optional[Path] = None) -> Optional[float]:
    path = Path(path) if path is not None else pricing_path()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, json.JSONDecodeError) as error:
        raise ValueError(f"Cannot read {path}: {error}") from error
    if not isinstance(raw, dict):
        raise ValueError(f"{path} must contain a pricing object")
    return _validate_cap(raw.get("max_cost_cny"), "max_cost_cny")


_PRESERVE = object()


def save_pricing_settings(models: Mapping[str, Any], max_cost_usd: Optional[float], path: Optional[Path] = None,
                         *, max_cost_cny: Any = _PRESERVE) -> Path:
    """Serialize the read/modify/write, including a preserved currency cap."""
    from xuloom.core.session_lock import SessionLock
    path = Path(path) if path is not None else pricing_path()
    lease = SessionLock(path.resolve().parent, "pricing-writer")
    try:
        lease.acquire()
        return _save_pricing_settings(models, max_cost_usd, path, max_cost_cny=max_cost_cny)
    finally:
        lease.close()


def _save_pricing_settings(models: Mapping[str, Any], max_cost_usd: Optional[float], path: Optional[Path] = None,
                          *, max_cost_cny: Any = _PRESERVE) -> Path:
    """Write while the caller holds pricing-writer (also used by settings import)."""
    path = Path(path) if path is not None else pricing_path()
    prices = {str(name).strip(): ModelPrice.coerce(value) for name, value in (models or {}).items()}
    if any(not name for name in prices):
        raise ValueError("Model names or patterns cannot be empty")
    if isinstance(max_cost_usd, bool):
        raise ValueError("max_cost_usd must be a non-negative number")
    if max_cost_usd is not None:
        max_cost_usd = float(max_cost_usd)
        if not math.isfinite(max_cost_usd) or max_cost_usd < 0:
            raise ValueError("max_cost_usd must be a non-negative number")
    cny_cap = load_cny_limit(path) if max_cost_cny is _PRESERVE else _validate_cap(max_cost_cny, "max_cost_cny")
    payload: Dict[str, Any] = {"models": {name: price_dict(price) for name, price in prices.items()}}
    if cny_cap is not None:
        payload["max_cost_cny"] = cny_cap
    if max_cost_usd is not None:
        payload["max_cost_usd"] = max_cost_usd
    from xuloom.core.storage import atomic_json
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_json(path, payload)
    return path


def _parse_models(path, raw) -> Dict[str, ModelPrice]:
    models = raw.get("models") if isinstance(raw, dict) else None
    if not isinstance(models, dict):
        raise ValueError(f"{path} must contain {{\"models\": {{\"<model>\": {{\"input\": ..., \"output\": ...}}}}}}")
    try:
        return {str(name): ModelPrice.coerce(value) for name, value in models.items()}
    except (TypeError, ValueError) as error:
        raise ValueError(f"{path}: {error}") from error


def scoped_model(connection, model):
    """A backwards-compatible pricing key; connection IDs contain no slashes."""
    return f"@{connection}/{model}" if connection else model


def runtime_connection(engine):
    """Resolve once when a runtime is configured; never infer from model name alone."""
    explicit = engine.config.model_connection_id
    if explicit:
        return explicit
    from xuloom.core.config import load_config
    from xuloom.core.model_catalog import connections
    try:
        cfg = load_config()
        matches = [row for row in connections(cfg, defaults=False)
                   if row["provider"] == engine.model_provider
                   and (row.get("base_url") or "").rstrip("/") == (engine.api_base_url or "").rstrip("/")
                   and row.get("api_key") == engine._api_key and engine.primary_model in row.get("models", [])]
        if len(matches) == 1:
            return matches[0]["id"]
        return next((row["id"] for row in matches if row["id"] == cfg.get("active_model_connection")), None)
    except (OSError, ValueError):
        return None


class CostMeter:
    """Prices requests and enforces the task cap. Subagents share their parent's meter."""

    def __init__(self, prices: Optional[Mapping[str, Any]] = None, *, limit_usd: Optional[float] = None,
                 limit_cny: Optional[float] = None):
        self.prices: Dict[str, ModelPrice] = {str(name): ModelPrice.coerce(value) for name, value in (prices or {}).items()}
        if isinstance(limit_usd, bool) or limit_usd is not None and (not math.isfinite(float(limit_usd)) or float(limit_usd) < 0):
            raise ValueError("max_cost_usd must be a non-negative number")
        self.limit_usd = None if limit_usd is None else float(limit_usd)
        self.limit_cny = _validate_cap(limit_cny, "max_cost_cny")
        self.task_amounts: Dict[str, float] = {}
        self.task_unpriced = 0

    @property
    def task_usd(self) -> float:
        """Legacy USD subtotal only; never contains CNY."""
        return self.task_amounts.get("USD", 0.0)

    @task_usd.setter
    def task_usd(self, value: float) -> None:
        if value or "USD" in self.task_amounts:
            self.task_amounts["USD"] = value

    def price_for(self, model: Optional[str], *, connection: Optional[str] = None) -> Optional[ModelPrice]:
        name = str(model or "")
        if not name:
            return None
        if connection:
            scoped = scoped_model(connection, name)
            if scoped in self.prices:
                return self.prices[scoped]
            prefix = "@" + connection + "/"
            for pattern, price in self.prices.items():
                if pattern.startswith(prefix) and fnmatch.fnmatchcase(name, pattern[len(prefix):]):
                    return price
        if name in self.prices:
            return self.prices[name]
        for pattern, price in self.prices.items():
            if not pattern.startswith("@") and any(char in pattern for char in "*?[") and fnmatch.fnmatchcase(name, pattern):
                return price
        return None

    def start_task(self) -> None:
        self.task_amounts.clear()
        self.task_unpriced = 0

    def record(self, model: Optional[str], usage: Mapping[str, Any], *, connection: Optional[str] = None) -> Optional[float]:
        """Add one request to the task total; returns its cost or ``None`` when the model has no price."""
        price = self.price_for(model, connection=connection)
        if price is None:
            self.task_unpriced += 1
            return None
        cost = price.cost(usage)
        self.task_amounts[price.currency] = self.task_amounts.get(price.currency, 0) + cost
        return cost

    def blocked_reason(self, model: Optional[str], *, connection: Optional[str] = None) -> Optional[str]:
        """Why the next request to ``model`` must not start, or ``None``."""
        if self.limit_usd is None and self.limit_cny is None:
            return None
        limits = {"USD": self.limit_usd, "CNY": self.limit_cny}
        for currency, limit in limits.items():
            spent = self.task_amounts.get(currency, 0)
            if currency == "CNY" and limit is not None and spent >= limit:
                return f"Task cost limit reached: CNY {spent:.4f} spent of CNY {limit:.4f}. Raise max_cost_cny or continue in a new task."
        price = self.price_for(model, connection=connection)
        required = set(self.task_amounts) | ({price.currency} if price is not None else set())
        for currency in sorted(required):
            if limits[currency] is None:
                return f"A task cost limit is set but {currency} has no cap. Set max_cost_{currency.lower()}; currencies are not converted."
        if self.limit_usd is not None and self.task_usd >= self.limit_usd:
            return (f"Task cost limit reached: ${self.task_usd:.4f} spent of ${self.limit_usd:.4f}. "
                    "Raise max_cost_usd (XULOOM_MAX_COST_USD) or continue in a new task.")
        if self.price_for(model, connection=connection) is None:
            return (f"A task cost limit is set but model {model!r} has no price, so its cost cannot be limited. "
                    "Add it to ~/.xuloom/pricing.json or EngineConfig.model_prices.")
        if self.task_unpriced:
            return ("A task cost limit is set but earlier requests in this task used unpriced models; "
                    "add their prices before continuing.")
        return None
