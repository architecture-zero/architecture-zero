"""How recency weighs a dated piece (database._recency_multiplier). The splitter
that dates it is az_core.chunking, tested in the package (1.10.0)."""


def test_recency_multiplier_shapes():
    from app.database import _recency_multiplier
    from app.rag_config import RECENCY_FLOOR

    assert _recency_multiplier({}) == 1.0
    assert _recency_multiplier({"entry_date": None}) == 1.0
    assert _recency_multiplier({"entry_date": "not-a-date"}) == 1.0

    from datetime import date, timedelta
    today = date.today()
    fresh = (today - timedelta(days=1)).isoformat()
    old = (today - timedelta(days=5000)).isoformat()
    assert _recency_multiplier({"entry_date": fresh}) > 0.99
    assert _recency_multiplier({"entry_date": old}) == RECENCY_FLOOR
    # Monotonic: older never outweighs newer.
    mid = (today - timedelta(days=200)).isoformat()
    assert (_recency_multiplier({"entry_date": fresh})
            > _recency_multiplier({"entry_date": mid})
            >= _recency_multiplier({"entry_date": old}))
