"""Snapshot presenter inputs and reserve exact requests without replacing published media."""
from __future__ import annotations

from dataclasses import dataclass
import copy
from pathlib import Path
import shutil
import time
from typing import Callable
import uuid

from artifact_fingerprint import sha256_file
from digital_human_client import DigitalHumanSubmissionRejected
from digital_human_source_service import generation_source_fingerprint
from pipeline_lifecycle import project_artifact_lock


@dataclass(frozen=True)
class PresenterSubmissionDependencies:
    read_config: Callable[[], dict]
    write_config: Callable[[dict], None]
    build_payload: Callable[[dict], dict]
    create_job: Callable[[dict], dict]
    impact_snapshot: Callable[[], list]


PENDING_PRESENTER_STATES = frozenset({
    "submitting", "submission_unknown", "queued", "processing", "waiting_external", "publishing",
})


def should_poll_presenter(entry: dict) -> bool:
    if not isinstance(entry, dict) or not entry.get("job_id"):
        return False
    # Recover the old false terminal state persisted by exact retries.
    unpublished_done = entry.get("status") == "done" and entry.get("pending_request") and (
        (entry.get("published") or {}).get("job_id") != entry["job_id"]
    )
    return entry.get("status") in PENDING_PRESENTER_STATES or bool(unpublished_done)


def submit_presenter_job(run_dir: str | Path, slide_id: str,
                         dependencies: PresenterSubmissionDependencies) -> dict:
    root = Path(run_dir).resolve()
    with project_artifact_lock(root):
        config = copy.deepcopy(dependencies.read_config())
        payload = dependencies.build_payload(config)
        audio_hash = sha256_file(payload["audio_path"])
        source_hash = generation_source_fingerprint(root, config, slide_id=slide_id)
        if not audio_hash:
            raise ValueError("旁白音频不存在")
        entry = config.setdefault("slides", {}).setdefault(slide_id, {})
        pending = entry.get("pending_request") or {}
        # A timed-out submission is retried with the same exact request and
        # immutable snapshots. It must never allocate a fresh generation key.
        same_options = all(payload.get(key) == pending.get(key) for key in (
            "avatar_id", "backend", "sync_mode", "offset_sec", "page_windows",
        ))
        retry = ((should_poll_presenter(entry) or entry.get("status") in {"awaiting_retry", "submission_rejected"})
                 and entry.get("audio_sha256") == audio_hash
                 and entry.get("source_sha256") == source_hash and pending and same_options)
        if retry:
            payload = copy.deepcopy(pending)
            if not Path(payload["audio_path"]).is_file():
                raise ValueError("待确认任务的输入快照缺失，请先核对原任务状态")
            if entry.get("status") in {"awaiting_retry", "submission_rejected"}:
                entry.update(status="submitting", submitted_at=time.time())
                dependencies.write_config(config)
        else:
            token = uuid.uuid4().hex
            directory = root / "planning/digital_human/inputs" / token
            directory.mkdir(parents=True)
            audio = directory / "voice.mp3"
            shutil.copyfile(payload["audio_path"], audio)
            if sha256_file(audio) != audio_hash:
                raise ValueError("旁白在快照期间变化，请重新提交")
            payload["audio_path"] = str(audio)
            payload["request_id"] = token
            # Preserve the published envelope even while another job is pending.
            entry.update(job_id="job_" + token, status="submitting",
                         audio_sha256=audio_hash, source_sha256=source_hash,
                         pending_request=copy.deepcopy(payload), submitted_at=time.time(),
                         impact_snapshot=dependencies.impact_snapshot())
            dependencies.write_config(config)
        token = payload["request_id"]
    try:
        result = dependencies.create_job(payload)
        if not isinstance(result, dict) or result.get("job_id") != "job_" + token:
            raise RuntimeError("数字人服务未确认原请求标识")
    except Exception as exc:
        with project_artifact_lock(root):
            latest = dependencies.read_config()
            current = (latest.get("slides") or {}).get(slide_id) or {}
            if ((current.get("pending_request") or {}).get("request_id") == token
                    and current.get("status") in {"submitting", "submission_unknown", "awaiting_retry", "submission_rejected"}):
                current["status"] = "submission_rejected" if isinstance(exc, DigitalHumanSubmissionRejected) else "submission_unknown"
                dependencies.write_config(latest)
        raise
    status = str(result.get("status") or "queued")
    # The engine result being ready does not mean the project owns a decoded,
    # atomically published file. Both reload and the monitor must keep polling.
    status = "publishing" if status == "done" else status
    with project_artifact_lock(root):
        latest = dependencies.read_config()
        current = (latest.get("slides") or {}).get(slide_id) or {}
        if (current.get("pending_request") or {}).get("request_id") == token:
            if not (current.get("status") == "publishing" and status in {"queued", "processing"}):
                current.update(job_id=result["job_id"], status=status)
                dependencies.write_config(latest)
            status = current.get("status", status)
        elif (current.get("published") or {}).get("job_id") == result["job_id"]:
            status = "done"
    return {**result, "status": status}
