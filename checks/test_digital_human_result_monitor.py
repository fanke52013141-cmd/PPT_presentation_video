from types import SimpleNamespace

from account_context import get_current_account_id
import digital_human_result_monitor as monitor


def test_monitor_recovers_pending_jobs_in_project_account(tmp_path, monkeypatch):
    import digital_human_contracts
    import digital_human_routes

    project = SimpleNamespace(id="project", account_id="owner", run_dir=str(tmp_path))
    calls = []

    class DB:
        def query(self, model):
            return self

        def all(self):
            return [project]

        def close(self):
            pass

    monkeypatch.setattr(digital_human_contracts, "load_config", lambda _: {"slides": {
        "full": {"status": "processing", "job_id": "job_1"},
        "old": {"status": "done", "job_id": "job_2"},
    }})
    monkeypatch.setattr(digital_human_routes, "get_dh_job", lambda pid, jid, db: calls.append((pid, jid, get_current_account_id())))
    monitor.monitor_once(DB)
    assert calls == [("project", "job_1", "owner")]
