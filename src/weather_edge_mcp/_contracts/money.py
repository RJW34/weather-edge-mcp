"""Money and quantity units with explicit scale, asset and fee sign (WP-02-A1).

Boundaries carry Decimal strings. Nothing here coerces a missing or garbage amount to zero: that is how a
"free trade" or a $0 floor gets manufactured. Conversions between units are explicit functions with a
documented rounding rule; floating point is never used for ledger arithmetic.

Units
-----
``DOLLARS``       cash or price in venue currency (USD / USDC), scale = decimal places the venue reports
``CENTS``         legacy integer cents (Kalshi pre-fixed-point); converted with ``cents_to_dollars``
``CONTRACTS``     quantity; Kalshi ``*_fp`` allows 2 dp (min 0.01), Polymarket US allows decimals on some markets
``PROBABILITY``   0..1 model output; NOT money and never added to money
``BPS``           basis points (fees expressed as rate * 10_000)

Fee sign: a fee is a debit from the account (``FeeSign.DEBIT``); a rebate is a credit (``FeeSign.CREDIT``).
A payload that carries a fee without a documented sign convention refuses (``money_fee_sign_unknown``).
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_EVEN, Decimal, InvalidOperation
from enum import Enum
from typing import Any

from .errors import ContractError


class Unit(str, Enum):
    DOLLARS = "dollars"
    CENTS = "cents"
    CONTRACTS = "contracts"
    PROBABILITY = "probability"
    BPS = "bps"


class FeeSign(str, Enum):
    DEBIT = "debit"    # fee paid by the account (positive amount reduces cash)
    CREDIT = "credit"  # rebate/reward paid to the account


_ROUNDING = {"ceil": ROUND_CEILING, "floor": ROUND_FLOOR, "half_even": ROUND_HALF_EVEN}


def parse_decimal(value: Any, *, field: str = "amount") -> Decimal:
    """Strict Decimal parse. None/''/bool/float-NaN refuse. Floats are refused: callers must pass strings."""
    if value is None or (isinstance(value, str) and not value.strip()):
        raise ContractError("money_amount_missing", field)
    if isinstance(value, bool) or isinstance(value, float):
        raise ContractError("money_amount_unparseable", f"{field}: floats/bools are not accepted, pass a string")
    try:
        d = Decimal(str(value).strip())
    except (InvalidOperation, ValueError) as exc:
        raise ContractError("money_amount_unparseable", f"{field}={value!r}") from exc
    if not d.is_finite():
        raise ContractError("money_amount_not_finite", field)
    return d


@dataclass(frozen=True)
class Money:
    amount: Decimal
    unit: Unit
    asset: str = "USD"          # USD (Kalshi, Polymarket US), USDC (Polymarket international)
    scale: int = 4              # decimal places the source reports (Kalshi *_dollars: 4; Polymarket intl: 6)

    def __post_init__(self) -> None:
        if not isinstance(self.amount, Decimal) or not self.amount.is_finite():
            raise ContractError("money_amount_not_finite")
        if not isinstance(self.unit, Unit):
            raise ContractError("money_unit_unknown", str(self.unit))
        if type(self.scale) is not int or self.scale < 0 or self.scale > 18:
            raise ContractError("money_scale_invalid", str(self.scale))
        exp = -self.amount.as_tuple().exponent if self.amount.as_tuple().exponent < 0 else 0
        if exp > self.scale:
            raise ContractError("money_precision_exceeded", f"{self.amount} exceeds scale {self.scale}")

    @classmethod
    def parse(cls, value: Any, unit: Unit, *, asset: str = "USD", scale: int = 4, field: str = "amount") -> "Money":
        return cls(parse_decimal(value, field=field), unit, asset, scale)

    def as_str(self) -> str:
        return f"{self.amount:.{self.scale}f}"

    def _check_same(self, other: "Money") -> None:
        if not isinstance(other, Money) or other.unit is not self.unit or other.asset != self.asset:
            raise ContractError("money_unit_mismatch", f"{self.unit.value}/{self.asset} vs {getattr(other, 'unit', '?')}/{getattr(other, 'asset', '?')}")

    def __add__(self, other: "Money") -> "Money":
        self._check_same(other)
        return Money(self.amount + other.amount, self.unit, self.asset, max(self.scale, other.scale))

    def __sub__(self, other: "Money") -> "Money":
        self._check_same(other)
        return Money(self.amount - other.amount, self.unit, self.asset, max(self.scale, other.scale))

    def scaled(self, factor: Decimal, *, rounding: str = "half_even", scale: int | None = None) -> "Money":
        """Multiply by a dimensionless Decimal (e.g. a quantity or a fee rate) with explicit rounding."""
        if not isinstance(factor, Decimal):
            raise ContractError("money_amount_unparseable", "factor must be Decimal")
        target = self.scale if scale is None else scale
        q = Decimal(1).scaleb(-target)
        return Money((self.amount * factor).quantize(q, rounding=_ROUNDING[rounding]), self.unit, self.asset, target)


@dataclass(frozen=True)
class Fee:
    money: Money
    sign: FeeSign
    source: str = ""   # "venue_reported" | "model:<name>@<version>"

    @property
    def cash_effect(self) -> Decimal:
        """Signed effect on cash: fees negative, rebates positive."""
        return -self.money.amount if self.sign is FeeSign.DEBIT else self.money.amount


def cents_to_dollars(cents: Any, *, field: str = "cents") -> Money:
    """Legacy integer-cent price/amount -> dollars at scale 2. Non-integer cents refuse (sub-cent needs *_dollars)."""
    d = parse_decimal(cents, field=field)
    if d != d.to_integral_value():
        raise ContractError("money_precision_exceeded", f"{field}: sub-cent value {d} must come from a *_dollars field")
    return Money((d / Decimal(100)).quantize(Decimal("0.01")), Unit.DOLLARS, "USD", 2)


def dollars(value: Any, *, scale: int = 4, asset: str = "USD", field: str = "dollars") -> Money:
    return Money.parse(value, Unit.DOLLARS, asset=asset, scale=scale, field=field)


def contracts(value: Any, *, step: Decimal = Decimal("0.01"), field: str = "count") -> Money:
    """Contract quantity honoring the venue's minimum step (Kalshi count_fp: 0.01). Negative refuses."""
    d = parse_decimal(value, field=field)
    if d < 0:
        raise ContractError("money_negative_quantity", f"{field}={d}")
    if step <= 0:
        raise ContractError("money_quantity_step_violation", "step must be positive")
    if (d / step) != (d / step).to_integral_value():
        raise ContractError("money_quantity_step_violation", f"{field}={d} not a multiple of {step}")
    scale = max(0, -step.as_tuple().exponent)
    return Money(d.quantize(step), Unit.CONTRACTS, "", scale)


def probability(value: Any, *, field: str = "p") -> Decimal:
    """Model probability as Decimal in [0, 1]. Distinct type from Money by construction (never a Money)."""
    d = parse_decimal(value, field=field)
    if d < 0 or d > 1:
        raise ContractError("money_unit_mismatch", f"{field}={d} is not a probability in [0,1]")
    return d


def bps_to_rate(bps: Any, *, field: str = "bps") -> Decimal:
    return parse_decimal(bps, field=field) / Decimal(10_000)


def binary_payout(payout_per_contract: Money, qty: Money) -> Money:
    """Cash from settlement = payout/contract * quantity (both Decimal). Scalar payouts use the same function
    with a scalar payout Money; the caller must never convert a scalar value through bool()."""
    if payout_per_contract.unit is not Unit.DOLLARS or qty.unit is not Unit.CONTRACTS:
        raise ContractError("money_unit_mismatch", "payout must be dollars, quantity must be contracts")
    return payout_per_contract.scaled(qty.amount, rounding="half_even", scale=max(payout_per_contract.scale, 2))
