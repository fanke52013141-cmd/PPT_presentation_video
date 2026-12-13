"""Recover and publish presenter jobs independently of browser sessions."""

import logging
import threading

logger = logging.getLogger("PPTStudio.PresenterMonitor")
_start_lock = threading.Lock()
_started = False
_INTERVAL_SEC = 10
from digital_human_job_submission import should_poll_presenter


def monitor_once(session_factory=None):
    from account_context import account_scope
    from database import Project, SessionLocal
    from digital_human_contracts import load_config
    from digital_human_routes import get_dh_job

    db = (session_factory or SessionLocal)()
    try:
        projects = db.query(Project).all()
        candidates = [(project.id, project.account_id, project.run_dir) for project in projects]
    finally:
        db.close()
    for project_id, account_id, run_dir in candidates:
        try:
            cfg = load_config(run_dir)
            jobs = [item.get("job_id") for item in (cfg.get("slides") or {}).values()
                    if should_poll_presenter(item)]
            for job_id in jobs:
                db = (session_factory or SessionLocal)()
                try:
                    with account_scope(account_id):
                        get_dh_job(project_id, job_id, db)
                except Exception as exc:  # unavailable workers are retried without resubmitting jobs
                    logger.debug("Presenter job %s pending: %s", job_id, exc)
                finally:
                    db.close()
        except Exception:
            logger.exception("Presenter monitor failed for project %s", project_id)


def start_monitor():
    global _started
    with _start_lock:
        if _started:
            return
        _started = True
    def loop():
        while True:
            try:
                monitor_once()
            except Exception:
                logger.exception("Presenter monitor scan failed")
            threading.Event().wait(_INTERVAL_SEC)
    threading.Thread(target=loop, name="presenter-result-monitor", daemon=True).start()
