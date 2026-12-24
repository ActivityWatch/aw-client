from datetime import datetime, timedelta, timezone

import pytest

from aw_client.cli import print_top
from aw_core.models import Event


@pytest.mark.parametrize("n, out_of", [(3, True), (12, False)])
def test_print_top_prints_n_events(capsys, n: int, out_of: bool) -> None:
    now = datetime(2026, 1, 1, tzinfo=timezone.utc)
    events = [
        Event(timestamp=now, duration=timedelta(minutes=i + 1), data={"app": f"app{i}"})
        for i in range(12)
    ]
    print_top(events, lambda e: e.data["app"], title="Apps", n=n)
    lines = capsys.readouterr().out.strip().splitlines()

    assert lines[0] == f"Top {n} Apps" + (" (out of 12)" if out_of else "")
    assert len([line for line in lines if "app" in line]) == n
    assert "app11" in lines[3]  # the longest comes first
