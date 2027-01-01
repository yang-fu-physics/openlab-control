"""框架内部允许的显式单位换算。

磁场使用 Tesla 或 Oersted，显示和序列速率按秒，驱动接口按分钟；未知组合必须报错，不能在真实仪表控制前静默猜测单位。
"""

from __future__ import annotations

from decimal import Decimal


def rate_factor(unit: str) -> int:
    """Multiply a displayed rate by this factor for the per-minute driver API."""
    return 60 if unit.strip().lower() in {"t", "oe"} else 1


def rate_unit(unit: str) -> str:
    return f"{unit}/s" if rate_factor(unit) == 60 else f"{unit}/min"


def driver_rate(value: float, unit: str) -> float:
    """Preserve exact decimal ceilings, e.g. 0.27 Oe/s is 16.2 Oe/min."""
    if rate_factor(unit) == 1:
        return value
    return float(Decimal(str(value)) * 60)


def rate_limit(per_minute: float, unit: str, decimals: int) -> float:
    """Round a field limit down to the last selectable tick, preserving exact ticks."""
    if rate_factor(unit) == 1:
        return per_minute
    scale = 10 ** decimals
    return int(Decimal(str(per_minute)) * scale / 60) / scale


class UnitConversionError(ValueError):
    """请求了框架未定义的单位换算。"""


def convert_value(value: float, source_unit: str, target_unit: str) -> float:
    """在已知单位间换算；空单位或相同单位保持原值。"""

    source = source_unit.strip().lower()
    target = target_unit.strip().lower()
    if source == target or not source or not target:
        return value
    if source == "t" and target == "oe":
        return value * 10000.0
    if source == "oe" and target == "t":
        return value / 10000.0
    raise UnitConversionError(f"Cannot convert from {source_unit} to {target_unit}")
