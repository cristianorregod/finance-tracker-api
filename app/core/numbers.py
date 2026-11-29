"""Integer helpers for exact money arithmetic in minor units."""


def ceil_div(dividend: int, divisor: int) -> int:
    """Integer division rounding up (``divisor`` must be positive)."""
    return -(-dividend // divisor)


def round_up_to(amount: int, step: int) -> int:
    """``amount`` rounded up to a multiple of ``step`` (``step`` must be positive)."""
    return ceil_div(amount, step) * step
