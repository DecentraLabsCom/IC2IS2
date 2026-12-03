"""Time differences on native clocks and explicitly aligned clocks."""

from datetime import UTC, datetime
from decimal import Decimal

from .evidence import as_utc

NS_PER_MS = 1_000_000
NS_PER_SECOND = 1_000_000_000
_UTC_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


def stamp(source_time: dict) -> tuple[str, str, int]:
    basis = source_time["basis"]
    if basis == "monotonic":
        ns = int(source_time["nanoseconds"])
    elif basis == "model":
        ns = round(Decimal(str(source_time["seconds"])) * NS_PER_SECOND)
    else:
        timestamp = source_time["at"]
        whole = as_utc(timestamp[:19] + "Z") - _UTC_EPOCH
        fractional = timestamp[19:].removesuffix("Z").removesuffix("+00:00").lstrip(".")
        ns = (whole.days * 86400 + whole.seconds) * NS_PER_SECOND
        ns += int(fractional.ljust(9, "0"))
    return basis, source_time["clockId"], ns


def elapsed(start: dict | None, end: dict | None, clocks: dict) -> tuple[int, int] | None:
    if start is None or end is None:
        return None
    start_basis, start_id, start_ns = stamp(start)
    end_basis, end_id, end_ns = stamp(end)
    if (start_basis, start_id) == (end_basis, end_id):
        return end_ns - start_ns, 0
    start_clock, end_clock = clocks.get(start_id), clocks.get(end_id)
    if start_clock is None or end_clock is None:
        return None
    if start_clock["basis"] != start_basis or end_clock["basis"] != end_basis:
        return None
    shift = end_clock["offsetNs"] - start_clock["offsetNs"]
    return end_ns - start_ns + shift, start_clock["uncertaintyNs"] + end_clock["uncertaintyNs"]
