"""Shared size and configuration contract for decision events and their cache."""

DEFAULT_CACHE_LIMIT = 100
MAX_CACHE_LIMIT = 1000

#: 统一事件编码的字节上限：Core 只投递不超过该值的编码事件（设计 §6.1）。
MIB = 1024 * 1024
MAX_DECISION_EVENT_BYTES = MIB
#: VictoriaLogs 行上界：``_msg`` 最多是原始事件的两倍，再加有界的 id/ts/外层字段。
VICTORIA_LINE_LIMIT = 2 * MAX_DECISION_EVENT_BYTES + 4 * 1024
#: 内存缓存字节预算（设计 §7.1）；最小预算必须容得下一条合法事件。
DEFAULT_CACHE_BYTES_LIMIT = 64 * MIB
MAX_CACHE_BYTES_LIMIT = 64 * MIB
MIN_CACHE_BYTES_LIMIT = MIB


def validate_victoria_line_limit(value: int) -> int:
    """Remote wire budget; independent of the Core event and cache budgets."""
    if (isinstance(value, bool) or not isinstance(value, int)
            or not 1 <= value <= VICTORIA_LINE_LIMIT):
        raise ValueError(
            "logging.victorialogs.max_line_size_bytes must be an integer "
            f"in [1,{VICTORIA_LINE_LIMIT}]")
    return value


def validate_cache_limit(value: int) -> int:
    if (isinstance(value, bool) or not isinstance(value, int)
            or not 1 <= value <= MAX_CACHE_LIMIT):
        raise ValueError("logging.cache_limit must be an integer in [1,1000]")
    return value


def validate_cache_bytes_limit(value: int) -> int:
    """The byte budget is bounded below by one legal event (设计 §7.1)."""
    if (isinstance(value, bool) or not isinstance(value, int)
            or not MIN_CACHE_BYTES_LIMIT <= value <= MAX_CACHE_BYTES_LIMIT):
        raise ValueError(
            "logging.cache_bytes_limit must be an integer in [1MiB,64MiB]")
    return value
