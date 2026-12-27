from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from unittest.mock import Mock

from search_engine.bootstrap.replay import Replay
from search_engine.ports import Query, Snapshot


def test_replay_never_reuses_independent_manifests_or_reports():
    now = datetime.now(UTC)
    snapshot = Snapshot(owner="one", as_of=now, expires_at=now + timedelta(days=1), observations=())
    query = Query(market="RU", title_keywords=("python",))
    search = Mock()
    search.report.return_value = {"warnings": []}
    memo = Replay()
    with ThreadPoolExecutor(max_workers=5) as pool:
        calls = list(pool.map(lambda _: memo.run(search, query, snapshot, ()), range(5)))
    assert search.evaluate.call_count == 1
    calls[0][1]["warnings"].append("local")
    assert not calls[-1][1]["warnings"]
    memo.run(search, query, snapshot.model_copy(), ())
    memo.run(search, query.model_copy(update={"market": "INTERNATIONAL"}), snapshot, ())
    assert search.evaluate.call_count == 3
