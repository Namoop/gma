from dataclasses import replace

import pytest

from gma.api import Session, open_recording
from gma.models import RunState
from gma.storage.run_store import RunStore


def failed_session(tmp_path, config, fixture_device, clock, *, ambiguous=False):
    class FaultyStore(RunStore):
        def append(self, event, samples):
            if event.sequence == 2:
                if ambiguous:
                    super().append(event, samples)
                raise OSError("injected persistence failure")
            super().append(event, samples)

    frames = [(i / 10, [0, 0.25 if i % 2 else 0.75, 0, 0]) for i in range(1, 9)]
    session = Session(config, fixture_device(clock, frames), tmp_path / "run.sqlite",
                      clock=clock, store_factory=FaultyStore)
    session.start().result(2)
    session.wait(3)
    return session


@pytest.mark.parametrize("ambiguous", [False, True])
def test_retry_recovers_without_duplicates_and_retains_failed_run_state(tmp_path, config, fixture_device, clock, ambiguous):
    session = failed_session(tmp_path, config, fixture_device, clock, ambiguous=ambiguous)
    before = session.status()
    assert before.pending_recovery > 0
    status = session.retry_persistence().result(3)
    assert status.state == RunState.FAILED
    assert status.errors == before.errors
    assert status.received == status.processed == status.committed
    assert status.pending_recovery == 0
    summary = open_recording(session.destination).summary()
    assert summary.committed == status.received
    assert summary.state == "failed"
    assert sum(session.snapshot().histogram_counts) == status.accepted
    assert session.retry_persistence().result(3) == status


def test_failed_retry_preserves_pending_for_a_later_attempt(tmp_path, config, fixture_device, clock, monkeypatch):
    from gma.storage import recovery

    session = failed_session(tmp_path, config, fixture_device, clock)
    pending = session.status().pending_recovery
    original = recovery.recover_records

    def fail(*args):
        raise OSError("still full")

    monkeypatch.setattr(recovery, "recover_records", fail)
    with pytest.raises(OSError, match="still full"):
        session.retry_persistence().result(3)
    assert session.status().pending_recovery == pending
    monkeypatch.setattr(recovery, "recover_records", original)
    assert session.retry_persistence().result(3).pending_recovery == 0


def test_uncertain_commit_stays_out_of_views_until_recovery_acknowledges_it(tmp_path, config, fixture_device, clock):
    from gma.views.models import RequestToken, ViewSpec
    from gma.views.service import ViewService
    session = failed_session(tmp_path, config, fixture_device, clock, ambiguous=True)
    service = ViewService()
    try:
        source = service.register_live(session)
        payload = service.request_view(source, ViewSpec(kind='histogram'), RequestToken(source.source_id, 'histogram')).result(3)
        assert payload.watermark == 1
        assert sum(payload.snapshot.histogram_counts) == 1
        assert open_recording(session.destination).summary().committed == 2
        recovered = session.retry_persistence().result(3)
        payload = service.request_view(source, ViewSpec(kind='histogram'), RequestToken(source.source_id, 'histogram')).result(3)
        assert payload.watermark == recovered.received
        assert sum(payload.snapshot.histogram_counts) == recovered.accepted
    finally:
        service.shutdown()


def test_audit_failure_preserves_all_pending_captures(tmp_path, config, fixture_device, clock):
    from unittest.mock import patch
    session = failed_session(tmp_path, config, fixture_device, clock)
    pending = session.status().pending_recovery
    with patch('sqlite3.connect', side_effect=OSError('cannot audit discard')):
        with pytest.raises(OSError, match='cannot audit'):
            session.discard_pending()
    assert session.status().pending_recovery == pending
    assert session.retry_persistence().result(3).pending_recovery == 0


def test_discard_waits_for_recovery_and_does_not_discard_saved_captures(tmp_path, config, fixture_device, clock, monkeypatch):
    import threading
    from concurrent.futures import ThreadPoolExecutor
    from gma.storage import recovery
    session = failed_session(tmp_path, config, fixture_device, clock)
    entered, release = threading.Event(), threading.Event()
    original = recovery.recover_records
    def held(*args):
        entered.set()
        assert release.wait(5)
        return original(*args)
    monkeypatch.setattr(recovery, 'recover_records', held)
    retried = session.retry_persistence()
    assert entered.wait(3)
    with ThreadPoolExecutor(max_workers=1) as executor:
        discarded = executor.submit(session.discard_pending)
        assert not discarded.done()
        release.set()
        assert retried.result(3).pending_recovery == 0
        assert discarded.result(3) == 0
    assert open_recording(session.destination).summary().committed == session.status().received
