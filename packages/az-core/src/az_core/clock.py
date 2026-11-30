"""The one clock for stored timestamps (az_core 1.3.0, 2026-11-30).

datetime.utcnow() is deprecated since Python 3.12 and scheduled for removal,
and every Architecture Zero backend called it, about 170 times across the
five, for one thing: naive UTC, the shape every stored timestamp holds (a
SQLAlchemy DateTime with no zone, an ISO string with no offset). Swapping each
call for datetime.now(timezone.utc) would not be the same value: an aware time
writes "+00:00" into stored text and refuses to compare with the naive times
already stored. utcnow() here returns exactly what the deprecated call did,
from the call that is not deprecated, so replacing one with the other changes
no stored value, no comparison and no text. Moving to zone-aware times is a
separate change, made column by column.

It imports nothing from a host.
"""
from datetime import datetime, timezone


def utcnow() -> datetime:
    """Now in UTC, with no zone attached: the value datetime.utcnow() returned."""
    return datetime.now(timezone.utc).replace(tzinfo=None)
