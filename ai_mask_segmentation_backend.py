# -*- coding: utf-8 -*-
"""AI Mask 分割引擎层：ComfyUI 原生 SAM 3.1 → SAM 2（前景采点增强）→ 确定性白底检测。

本模块负责分割后端的能力探测、断路器、以及 ComfyUI 推理调用，不引入 torch：

- 自动探测可用的 ComfyUI 后端（支持多地址、/system_stats、/object_info 动态节点与
  输入字段校验），按优先级选择：
    1. Tier 1 (`sam3`)：ComfyUI 官方内核原生 `SAM3_Detect` + `sam3.1_multiplex_fp16.safetensors`
       （支持 Box Prompt + 概念词 Prompt + 墨水正负点联合提示）；
    2. Tier 2 (`sam2`)：`ComfyUI-segment-anything-2` (`Sam2Segmentation`)，使用前景墨水
       多点采样 + 邻组负点（彻底修复旧版单中心点落空白缺陷）；
    3. Tier 3 (`deterministic`)：纯 CPU 确定性路径，静默回退，不阻断主流程。
- 同时提供 `segment_grounded_regions`（配合 Stage 1 VLM Grounding 与 Stage 3 像素吸附）
  和 `run_smart_selection`（手动智能选区，支持点/框/概念词）。

所有 httpx 调用均 trust_env=False，避免系统代理劫持本地/局域网地址。
"""

from __future__ import annotations

import hashlib
import json
import logging
import threading
import time
import uuid
from io import BytesIO
from pathlib import Path
from typing import Any

import httpx
import numpy as np
from PIL import Image

from ai_mask_component_detection import (
    _pad_box,
    _position,
    _rle_pixel_count,
    _write_json,
    detect_elements,
)
from ai_mask_pixel_snap import (
    binary_mask_to_rle,
    sample_foreground_points,
)
from repository_paths import REPO_ROOT

logger = logging.getLogger("PPTStudio.SegmentBackend")

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------

ENGINE_DETERMINISTIC = "deterministic"
ENGINE_SAM2 = "sam2"
ENGINE_SAM3 = "sam3"

DEVICE_MODE_AUTO = "auto"
DEVICE_MODE_CPU = "cpu"
DEVICE_MODE_CUDA = "cuda"
DEVICE_MODES: tuple[str, ...] = (DEVICE_MODE_AUTO, DEVICE_MODE_CPU, DEVICE_MODE_CUDA)

# SAM2 档位（kijai DownloadAndLoadSAM2Model 使用的 safetensors 权重文件名）
SAM2_TIERS: dict[str, str] = {
    "tiny": "sam2.1_hiera_tiny.safetensors",
    "small": "sam2.1_hiera_small.safetensors",
    "base_plus": "sam2.1_hiera_base_plus.safetensors",
    "large": "sam2.1_hiera_large.safetensors",
}
DEFAULT_SAM2_TIER = "large"
DEFAULT_SAM3_CHECKPOINT = "sam3.1_multiplex_fp16.safetensors"

DEFAULT_WORKFLOW_PATH = str(Path(REPO_ROOT) / "config" / "sam2_segmentation_api.json")
DEFAULT_SAM3_WORKFLOW_PATH = str(Path(REPO_ROOT) / "config" / "sam3_segmentation_api.json")
DEFAULT_BASE_URL = "http://127.0.0.1:8188"

# 节点 class_type 匹配模式（小写去空格包含匹配）
NODE_CLASSES = {
    "load_image": ["loadimage"],
    "sam2_loader": ["downloadandloadsam2model", "sam2modelloader", "loadsam2model"],
    "sam2_segment": ["sam2segmentation"],
    "sam3_loader": ["checkpointloadersimple", "sam3modelloader", "loadsam3model"],
    "sam3_detect": ["sam3_detect", "sam3detect", "sam3segmentation"],
    "mask_to_image": ["mask to image", "masktoimage"],
    "save_image": ["saveimage"],
}

# 探测与断路器时序（秒）
PROBE_CACHE_TTL = 60.0
BREAKER_TTL = 120.0
HTTP_CONNECT_TIMEOUT = 1.0
LOOPBACK_CONNECT_TIMEOUT = 0.20
POLL_INTERVAL = 0.6
POLL_TIMEOUT = 120.0


def normalize_device_mode(value: Any) -> str:
    mode = str(value or DEVICE_MODE_AUTO).strip().lower()
    return mode if mode in DEVICE_MODES else DEVICE_MODE_AUTO


def normalize_sam2_tier(value: Any) -> str:
    tier = str(value or DEFAULT_SAM2_TIER).strip().lower()
    return tier if tier in SAM2_TIERS else DEFAULT_SAM2_TIER


def _rle_bounds(rle: dict[str, Any]) -> dict[str, int] | None:
    valid = [
        run for run in rle.get("runs", [])
        if isinstance(run, list) and len(run) >= 3 and int(run[2]) > int(run[1])
    ]
    if not valid:
        return None
    min_x = min(int(run[1]) for run in valid)
    min_y = min(int(run[0]) for run in valid)
    max_x = max(int(run[2]) for run in valid)
    max_y = max(int(run[0]) + 1 for run in valid)
    return {"x": min_x, "y": min_y, "w": max_x - min_x, "h": max_y - min_y}


# ---------------------------------------------------------------------------
# 后端状态：探测缓存 + 断路器（线程安全）
# ---------------------------------------------------------------------------

class _BackendState:
    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.base_url: str | None = None
        self.status: str = "unknown"  # available / unavailable / breaker_open
        self.engine: str = ENGINE_DETERMINISTIC  # sam3 / sam2 / deterministic
        self.device_name: str = ""
        self.vram_total: int = 0
        self.tier: str = DEFAULT_SAM2_TIER
        self.checkpoint: str = DEFAULT_SAM3_CHECKPOINT
        self.sam3_input_keys: tuple[str, ...] = ()
        self.reason: str = ""
        self.checked_at: float = 0.0
        self.breaker_until: float = 0.0

    def snapshot(self) -> dict[str, Any]:
        with self.lock:
            return {
                "status": self.status,
                "engine": self.engine,
                "base_url": self.base_url,
                "device_name": self.device_name,
                "vram_total": self.vram_total,
                "tier": self.tier,
                "checkpoint": self.checkpoint,
                "sam3_input_keys": list(self.sam3_input_keys),
                "reason": self.reason,
                "checked_at": round(self.checked_at, 2),
                "breaker_until": round(self.breaker_until, 2),
            }


_STATE = _BackendState()


def reset_backend_state() -> None:
    """强制清空缓存与断路器（设置变更或手动重试用）。"""
    with _STATE.lock:
        _STATE.base_url = None
        _STATE.status = "unknown"
        _STATE.engine = ENGINE_DETERMINISTIC
        _STATE.device_name = ""
        _STATE.vram_total = 0
        _STATE.checkpoint = DEFAULT_SAM3_CHECKPOINT
        _STATE.sam3_input_keys = ()
        _STATE.reason = ""
        _STATE.checked_at = 0.0
        _STATE.breaker_until = 0.0


def _trip_breaker(reason: str) -> None:
    with _STATE.lock:
        _STATE.status = "breaker_open"
        _STATE.engine = ENGINE_DETERMINISTIC
        _STATE.base_url = None
        _STATE.reason = reason
        now = time.monotonic()
        _STATE.checked_at = now
        _STATE.breaker_until = now + BREAKER_TTL


# ---------------------------------------------------------------------------
# HTTP 客户端（自定义 base_url，trust_env=False）
# ---------------------------------------------------------------------------

def _is_loopback_url(base_url: str) -> bool:
    lowered = str(base_url or "").strip().lower()
    return (
        lowered.startswith("http://127.0.0.1")
        or lowered.startswith("https://127.0.0.1")
        or lowered.startswith("http://localhost")
        or lowered.startswith("https://localhost")
        or lowered.startswith("http://[::1]")
    )


def _make_client(base_url: str, timeout: float = 30.0) -> httpx.Client:
    connect_timeout = LOOPBACK_CONNECT_TIMEOUT if _is_loopback_url(base_url) else HTTP_CONNECT_TIMEOUT
    return httpx.Client(
        base_url=base_url.rstrip("/"),
        timeout=httpx.Timeout(timeout, connect=connect_timeout),
        trust_env=False,
        limits=httpx.Limits(max_connections=4, max_keepalive_connections=2),
    )


def _candidate_base_urls(settings: dict[str, Any]) -> list[str]:
    """配置地址（可逗号分隔多个）→ 本机回环，去重保序。"""
    configured = str(settings.get("comfyui_base_url") or "").strip()
    urls = [part.strip() for part in configured.split(",") if part.strip()]
    urls.append(DEFAULT_BASE_URL)
    seen: set[str] = set()
    result: list[str] = []
    for url in urls:
        normalized = url.rstrip("/")
        if normalized not in seen:
            seen.add(normalized)
            result.append(normalized)
    return result


# ---------------------------------------------------------------------------
# 能力探测（优先 SAM 3.1 原生 → SAM 2 兼容）
# ---------------------------------------------------------------------------

def _read_system_stats(client: httpx.Client) -> dict[str, Any]:
    resp = client.get("/system_stats")
    resp.raise_for_status()
    data = resp.json()
    system = data.get("system", {}) if isinstance(data, dict) else {}
    devices = system.get("devices") or []
    device = devices[0] if devices else {}
    return {
        "device_name": str(device.get("name") or system.get("gpu_type") or "unknown"),
        "vram_total": int(device.get("vram_total") or 0),
    }


def _extract_node_input_keys(available: dict[str, Any], class_name: str) -> tuple[str, ...]:
    info = available.get(class_name)
    if not isinstance(info, dict):
        return ()
    inp = info.get("input")
    if not isinstance(inp, dict):
        return ()
    keys: list[str] = []
    for section in ("required", "optional"):
        block = inp.get(section)
        if isinstance(block, dict):
            keys.extend(str(k) for k in block.keys())
    return tuple(dict.fromkeys(keys))


def _missing_nodes(available: dict[str, Any], workflow: dict[str, Any]) -> list[str]:
    available_classes = set(available.keys()) if isinstance(available, dict) else set()
    required = {
        str(node.get("class_type", ""))
        for node in workflow.values()
        if isinstance(node, dict) and node.get("class_type")
    }
    return sorted(name for name in required if name not in available_classes)


def _sam3_checkpoint_available(available: dict[str, Any], checkpoint: str) -> bool:
    """If ComfyUI lists checkpoints for CheckpointLoaderSimple, verify presence."""
    loader = available.get("CheckpointLoaderSimple")
    if not isinstance(loader, dict):
        return True
    req = (loader.get("input") or {}).get("required") or {}
    ckpt_spec = req.get("ckpt_name")
    if isinstance(ckpt_spec, list) and ckpt_spec and isinstance(ckpt_spec[0], list):
        names = [str(item) for item in ckpt_spec[0]]
        if not names:
            return True
        return checkpoint in names or any(name.endswith(checkpoint) for name in names)
    return True


def _validate_nodes_and_model(client: httpx.Client, workflow: dict[str, Any]) -> str:
    """向后兼容校验函数：校验指定工作流所需节点是否已安装。"""
    resp = client.get("/object_info")
    resp.raise_for_status()
    available = resp.json()
    missing_nodes = _missing_nodes(available, workflow)
    if missing_nodes:
        return "ComfyUI 缺少节点: " + ", ".join(missing_nodes)
    return ""


def _load_workflow_file(path_value: str) -> dict[str, Any] | None:
    path = Path(path_value)
    if not path.is_absolute():
        path = Path(REPO_ROOT) / path
    if not path.exists():
        return None
    try:
        workflow = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        logger.warning("[segment] 工作流解析失败 %s: %s", path, exc)
        return None
    if not isinstance(workflow, dict) or not any(
        isinstance(node, dict) and node.get("class_type") for node in workflow.values()
    ):
        return None
    return workflow


def _load_workflow(settings: dict[str, Any]) -> dict[str, Any] | None:
    path_value = str(settings.get("sam2_workflow_path") or DEFAULT_WORKFLOW_PATH).strip()
    return _load_workflow_file(path_value)


def _load_sam3_workflow(settings: dict[str, Any]) -> dict[str, Any] | None:
    path_value = str(settings.get("sam3_workflow_path") or DEFAULT_SAM3_WORKFLOW_PATH).strip()
    return _load_workflow_file(path_value)


def probe_backend(settings: dict[str, Any], force: bool = False) -> dict[str, Any]:
    """探测可用 ComfyUI 后端（优先 SAM 3.1 原生，再回退 SAM 2）；结果缓存。"""
    now = time.monotonic()
    with _STATE.lock:
        if not force and _STATE.status == "breaker_open" and now < _STATE.breaker_until:
            return _STATE.snapshot()
        if (
            not force
            and _STATE.status in {"available", "unavailable"}
            and now - _STATE.checked_at < PROBE_CACHE_TTL
        ):
            return _STATE.snapshot()

    sam3_workflow = _load_sam3_workflow(settings)
    sam2_workflow = _load_workflow(settings)
    if sam3_workflow is None and sam2_workflow is None:
        with _STATE.lock:
            _STATE.status = "unavailable"
            _STATE.engine = ENGINE_DETERMINISTIC
            _STATE.base_url = None
            _STATE.reason = "SAM3/SAM2 工作流模板缺失或非法"
            _STATE.checked_at = now
            return _STATE.snapshot()

    checkpoint = str(settings.get("sam3_checkpoint") or DEFAULT_SAM3_CHECKPOINT).strip() or DEFAULT_SAM3_CHECKPOINT
    last_reason = "未发现可达的 ComfyUI 服务"
    for base_url in _candidate_base_urls(settings):
        try:
            with _make_client(base_url, timeout=8.0) as client:
                stats = _read_system_stats(client)
                resp = client.get("/object_info")
                resp.raise_for_status()
                available = resp.json() if isinstance(resp.json(), dict) else {}

                # Tier 1: Prefer native ComfyUI SAM 3.1
                if sam3_workflow is not None:
                    missing_sam3 = _missing_nodes(available, sam3_workflow)
                    if not missing_sam3 and _sam3_checkpoint_available(available, checkpoint):
                        sam3_node_id = _find_node(sam3_workflow, NODE_CLASSES["sam3_detect"])
                        sam3_class = str(sam3_workflow[sam3_node_id]["class_type"]) if sam3_node_id else "SAM3_Detect"
                        input_keys = _extract_node_input_keys(available, sam3_class)
                        with _STATE.lock:
                            _STATE.base_url = base_url
                            _STATE.status = "available"
                            _STATE.engine = ENGINE_SAM3
                            _STATE.device_name = stats["device_name"]
                            _STATE.vram_total = stats["vram_total"]
                            _STATE.checkpoint = checkpoint
                            _STATE.sam3_input_keys = input_keys
                            _STATE.reason = ""
                            _STATE.checked_at = time.monotonic()
                            _STATE.breaker_until = 0.0
                        return _STATE.snapshot()

                # Tier 2: Fallback to SAM 2 custom node
                if sam2_workflow is not None:
                    missing_sam2 = _missing_nodes(available, sam2_workflow)
                    if not missing_sam2:
                        with _STATE.lock:
                            _STATE.base_url = base_url
                            _STATE.status = "available"
                            _STATE.engine = ENGINE_SAM2
                            _STATE.device_name = stats["device_name"]
                            _STATE.vram_total = stats["vram_total"]
                            _STATE.tier = normalize_sam2_tier(settings.get("sam2_tier"))
                            _STATE.sam3_input_keys = ()
                            _STATE.reason = ""
                            _STATE.checked_at = time.monotonic()
                            _STATE.breaker_until = 0.0
                        return _STATE.snapshot()
                    last_reason = "ComfyUI 缺少 SAM3/SAM2 节点: " + ", ".join(missing_sam2)
                    continue
        except Exception as exc:
            last_reason = f"{base_url} 连接失败: {type(exc).__name__}"
            continue

    with _STATE.lock:
        _STATE.status = "unavailable"
        _STATE.engine = ENGINE_DETERMINISTIC
        _STATE.base_url = None
        _STATE.reason = last_reason
        _STATE.checked_at = now
    return _STATE.snapshot()


# ---------------------------------------------------------------------------
# 工作流节点定位与注入（SAM 2 + SAM 3.1）
# ---------------------------------------------------------------------------

def _find_node(workflow: dict[str, Any], patterns: list[str]) -> str | None:
    for node_id, node in workflow.items():
        class_type = str(node.get("class_type", "")).lower().replace(" ", "")
        if any(pattern.lower().replace(" ", "") in class_type for pattern in patterns):
            return node_id
    return None


def _build_prompt(
    template: dict[str, Any],
    image_name: str,
    positive: list[dict[str, int]],
    negative: list[dict[str, int]],
    model_filename: str | None = None,
) -> dict[str, Any]:
    """构建 SAM 2 单对象工作流，注入图片、权重与正/负提示点。"""
    workflow = {
        node_id: {"inputs": dict(node.get("inputs", {})), "class_type": node["class_type"]}
        for node_id, node in template.items()
        if isinstance(node, dict) and node.get("class_type")
    }
    load_id = _find_node(workflow, NODE_CLASSES["load_image"])
    if load_id is None:
        raise RuntimeError("工作流缺少 LoadImage 节点")
    workflow[load_id]["inputs"]["image"] = image_name

    if model_filename:
        loader_id = _find_node(workflow, NODE_CLASSES["sam2_loader"])
        if loader_id is not None:
            workflow[loader_id]["inputs"]["model"] = model_filename

    seg_id = _find_node(workflow, NODE_CLASSES["sam2_segment"])
    if seg_id is None:
        raise RuntimeError("工作流缺少 Sam2Segmentation 节点")
    workflow[seg_id]["inputs"]["coordinates_positive"] = json.dumps(positive, ensure_ascii=False)
    workflow[seg_id]["inputs"]["coordinates_negative"] = json.dumps(negative, ensure_ascii=False)
    return workflow


def _build_sam3_prompt(
    template: dict[str, Any],
    image_name: str,
    *,
    checkpoint: str,
    text_prompt: str = "",
    bboxes: list[list[int]] | None = None,
    positive: list[dict[str, int]] | None = None,
    negative: list[dict[str, int]] | None = None,
    threshold: float = 0.45,
    refine_iterations: int = 2,
    allowed_input_keys: list[str] | tuple[str, ...] = (),
) -> dict[str, Any]:
    """构建 ComfyUI 原生 SAM 3.1 工作流，支持动态字段名兼容。"""
    workflow = {
        node_id: {"inputs": dict(node.get("inputs", {})), "class_type": node["class_type"]}
        for node_id, node in template.items()
        if isinstance(node, dict) and node.get("class_type")
    }
    load_id = _find_node(workflow, NODE_CLASSES["load_image"])
    if load_id is None:
        raise RuntimeError("SAM3 工作流缺少 LoadImage 节点")
    workflow[load_id]["inputs"]["image"] = image_name

    loader_id = _find_node(workflow, NODE_CLASSES["sam3_loader"])
    if loader_id is not None and checkpoint:
        loader_inputs = workflow[loader_id]["inputs"]
        if "ckpt_name" in loader_inputs:
            loader_inputs["ckpt_name"] = checkpoint
        elif "model" in loader_inputs:
            loader_inputs["model"] = checkpoint

    seg_id = _find_node(workflow, NODE_CLASSES["sam3_detect"])
    if seg_id is None:
        raise RuntimeError("SAM3 工作流缺少 SAM3_Detect 节点")
    inputs = workflow[seg_id]["inputs"]
    schema_keys = set(allowed_input_keys) if allowed_input_keys else set(inputs.keys())

    def _set_first(candidates: tuple[str, ...], value: Any) -> None:
        for key in candidates:
            if key in schema_keys or key in inputs:
                inputs[key] = value
                return

    _set_first(("prompt", "text_prompt", "concept_prompt"), str(text_prompt or "").strip())
    if bboxes is not None:
        _set_first(("bboxes", "boxes", "box_prompts"), bboxes)
    if positive is not None:
        _set_first(("positive_coords", "coordinates_positive"), json.dumps(positive, ensure_ascii=False))
    if negative is not None:
        _set_first(("negative_coords", "coordinates_negative"), json.dumps(negative, ensure_ascii=False))
    _set_first(("threshold", "confidence_threshold"), float(threshold))
    _set_first(("refine_iterations",), int(refine_iterations))

    # Strip keys not accepted by the live ComfyUI node schema when known
    if allowed_input_keys:
        for existing in list(inputs.keys()):
            if existing not in schema_keys:
                inputs.pop(existing, None)
    return workflow


# ---------------------------------------------------------------------------
# 上传 / 提交 / 轮询 / 下载
# ---------------------------------------------------------------------------

def _upload_image(client: httpx.Client, image_path: Path) -> str:
    with open(image_path, "rb") as handle:
        files = {"image": (image_path.name, handle, "application/octet-stream")}
        resp = client.post("/upload/image", files=files)
    resp.raise_for_status()
    return resp.json()["name"]


def _submit(client: httpx.Client, workflow: dict[str, Any]) -> str:
    payload = {"prompt": workflow, "client_id": f"ppt_seg_{uuid.uuid4().hex[:8]}"}
    resp = client.post("/prompt", json=payload)
    if resp.status_code != 200:
        raise RuntimeError(f"提交失败 HTTP {resp.status_code}: {resp.text[:300]}")
    prompt_id = resp.json().get("prompt_id")
    if not prompt_id:
        raise RuntimeError("ComfyUI 未返回 prompt_id")
    return prompt_id


def _poll(client: httpx.Client, prompt_id: str, timeout: float) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        resp = client.get(f"/history/{prompt_id}")
        if resp.status_code == 200:
            entry = resp.json().get(prompt_id)
            if entry:
                status = entry.get("status", {})
                if status.get("status_str") == "error":
                    raise RuntimeError(f"工作流执行错误: {status.get('messages', '')}")
                if status.get("completed"):
                    return entry
        time.sleep(POLL_INTERVAL)
    raise RuntimeError(f"等待结果超时（{timeout:.0f}s）prompt={prompt_id}")


def _output_info(entry: dict[str, Any]) -> dict[str, str] | None:
    outputs = entry.get("outputs", {})
    for node_out in outputs.values():
        items = node_out.get("images") if isinstance(node_out, dict) else None
        if items:
            item = items[0]
            return {
                "filename": item.get("filename", ""),
                "subfolder": item.get("subfolder", ""),
                "type": item.get("type", "output"),
            }
    return None


def _download_mask(client: httpx.Client, info: dict[str, str]) -> bytes:
    resp = client.get(
        "/view",
        params={
            "filename": info["filename"],
            "subfolder": info.get("subfolder", ""),
            "type": info.get("type", "output"),
        },
    )
    resp.raise_for_status()
    return resp.content


def _decode_mask(content: bytes, expected_size: tuple[int, int]) -> np.ndarray:
    image = Image.open(BytesIO(content)).convert("L")
    if image.size != expected_size:
        logger.warning("[segment] mask 尺寸 %s 与原图 %s 不一致，最近邻缩放", image.size, expected_size)
        image = image.resize(expected_size, Image.NEAREST)
    array = np.asarray(image, dtype=np.uint8)
    return array >= 128


_SAM_ENDPOINT_LOCKS_GUARD = threading.Lock()
_SAM_ENDPOINT_LOCKS: dict[str, threading.Lock] = {}


def _sam_endpoint_lock(base_url: str) -> threading.Lock:
    key = str(base_url or "").strip().rstrip("/").lower() or "default"
    with _SAM_ENDPOINT_LOCKS_GUARD:
        lock = _SAM_ENDPOINT_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _SAM_ENDPOINT_LOCKS[key] = lock
        return lock


def _execute_workflow_mask(
    base_url: str,
    workflow: dict[str, Any],
    expected_size: tuple[int, int],
    timeout: float,
) -> np.ndarray:
    # Serialize local GPU segmentation per ComfyUI endpoint so queued slides
    # wait cleanly on the client side instead of burning POLL_TIMEOUT inside
    # ComfyUI's server queue under multi-slide / multi-project concurrency.
    with _sam_endpoint_lock(base_url):
        with _make_client(base_url, timeout=30.0) as client:
            prompt_id = _submit(client, workflow)
            entry = _poll(client, prompt_id, timeout)
            info = _output_info(entry)
            if info is None:
                raise RuntimeError("工作流完成但未找到 SaveImage 输出")
            content = _download_mask(client, info)
    return _decode_mask(content, expected_size)


def _segment_one(
    base_url: str,
    image_name: str,
    template: dict[str, Any],
    positive: list[dict[str, int]],
    negative: list[dict[str, int]],
    expected_size: tuple[int, int],
    timeout: float,
    model_filename: str | None = None,
) -> np.ndarray:
    workflow = _build_prompt(template, image_name, positive, negative, model_filename)
    return _execute_workflow_mask(base_url, workflow, expected_size, timeout)


# ---------------------------------------------------------------------------
# Stage 2 新核心：消费 VLM Grounding 区域，调用 SAM 3.1 / 增强 SAM 2 出组掩码
# ---------------------------------------------------------------------------

def segment_grounded_regions(
    capabilities: Any,
    image_path: Path,
    grounding_payload: dict[str, Any],
    ink_mask: np.ndarray | None,
    settings: dict[str, Any],
) -> tuple[dict[str, np.ndarray], dict[str, Any]]:
    """Run SAM 3.1 (preferred) or ink-sampled SAM 2 on Stage 1 grounded regions.

    Returns ``(group_masks, meta)``. If no GPU backend is available or an error
    occurs, returns ``({}, meta)`` so Stage 3 falls back seamlessly to CPU
    pixel-evidence snapping.
    """
    device_mode = normalize_device_mode(settings.get("segmentation_device_mode"))
    if device_mode == DEVICE_MODE_CPU:
        return {}, {"engine": ENGINE_DETERMINISTIC, "status": "cpu_bypass", "calls": 0}

    probe = probe_backend(settings)
    if probe.get("status") != "available" or not probe.get("base_url"):
        return {}, {
            "engine": ENGINE_DETERMINISTIC,
            "status": "unavailable",
            "reason": probe.get("reason", ""),
            "calls": 0,
        }
    if device_mode == DEVICE_MODE_CUDA and not _is_cuda(probe):
        return {}, {
            "engine": ENGINE_DETERMINISTIC,
            "status": "cuda_required_unavailable",
            "reason": f"backend device is {probe.get('device_name', '')}",
            "calls": 0,
        }

    engine = str(probe.get("engine") or ENGINE_SAM2)
    base_url = str(probe["base_url"])
    template = _load_sam3_workflow(settings) if engine == ENGINE_SAM3 else _load_workflow(settings)
    if template is None:
        return {}, {
            "engine": ENGINE_DETERMINISTIC,
            "status": "template_missing",
            "calls": 0,
        }

    with Image.open(image_path).convert("RGB") as source:
        width, height = source.size

    # Collect all grounded regions with their group_id for neighbor negative sampling
    all_regions: list[tuple[str, dict[str, Any]]] = []
    for g in grounding_payload.get("groups", []) or []:
        gid = str(g.get("group_id") or "").strip()
        for reg in g.get("regions", []) or []:
            if gid and isinstance(reg, dict) and isinstance(reg.get("bbox_px"), dict):
                all_regions.append((gid, reg))

    if not all_regions:
        return {}, {"engine": ENGINE_DETERMINISTIC, "status": "no_grounded_regions", "calls": 0}

    started = time.perf_counter()
    group_masks: dict[str, np.ndarray] = {}
    calls = 0
    checkpoint = str(settings.get("sam3_checkpoint") or DEFAULT_SAM3_CHECKPOINT).strip() or DEFAULT_SAM3_CHECKPOINT
    sam3_threshold = float(settings.get("sam3_threshold", 0.45))
    sam3_refine = int(settings.get("sam3_refine_iterations", 2))
    sam2_filename = SAM2_TIERS[normalize_sam2_tier(settings.get("sam2_tier"))]
    allowed_keys = probe.get("sam3_input_keys") or []

    try:
        with _make_client(base_url, timeout=30.0) as upload_client:
            image_name = _upload_image(upload_client, Path(image_path))

        for gid, reg in all_regions:
            if capabilities is not None:
                capabilities.check_cancelled("")
            bbox = reg["bbox_px"]
            other_boxes = [r["bbox_px"] for ogid, r in all_regions if ogid != gid]
            positive, negative = sample_foreground_points(
                ink_mask, bbox, other_boxes, max_pos=5, max_neg=4
            )
            if engine == ENGINE_SAM3:
                strategy = str(reg.get("segment_strategy") or "box_only")
                # Only pass concept_prompt for graphic/icon/arrow targets so
                # Chinese typography is never dropped by English concept filtering.
                text_prompt = (
                    str(reg.get("concept_prompt") or "").strip()
                    if strategy == "box_and_concept"
                    else ""
                )
                workflow = _build_sam3_prompt(
                    template,
                    image_name,
                    checkpoint=checkpoint,
                    text_prompt=text_prompt,
                    bboxes=[[int(bbox["x1"]), int(bbox["y1"]), int(bbox["x2"]), int(bbox["y2"])]],
                    positive=positive,
                    negative=negative,
                    threshold=sam3_threshold,
                    refine_iterations=sam3_refine,
                    allowed_input_keys=allowed_keys,
                )
                mask = _execute_workflow_mask(base_url, workflow, (width, height), POLL_TIMEOUT)
            else:
                mask = _segment_one(
                    base_url,
                    image_name,
                    template,
                    positive,
                    negative,
                    (width, height),
                    POLL_TIMEOUT,
                    sam2_filename,
                )
            calls += 1
            if mask.any():
                if gid in group_masks:
                    group_masks[gid] |= mask
                else:
                    group_masks[gid] = mask
    except Exception as exc:
        if _is_cancellation(exc):
            raise
        logger.warning("[segment] %s 区域分割失败，回退像素吸附: %s", engine, exc)
        _trip_breaker(f"{engine} 调用失败: {type(exc).__name__}: {str(exc)[:200]}")
        return {}, {
            "engine": ENGINE_DETERMINISTIC,
            "status": "error_fallback",
            "failed_engine": engine,
            "reason": f"{type(exc).__name__}: {str(exc)[:200]}",
            "calls": calls,
            "elapsed_ms": round((time.perf_counter() - started) * 1000, 1),
        }

    return group_masks, {
        "engine": engine,
        "status": "ok",
        "device_name": probe.get("device_name", ""),
        "checkpoint": checkpoint if engine == ENGINE_SAM3 else sam2_filename,
        "calls": calls,
        "elapsed_ms": round((time.perf_counter() - started) * 1000, 1),
    }


# ---------------------------------------------------------------------------
# 向后兼容：传统 DocLayout 框 → 整页逐对象分割路由
# ---------------------------------------------------------------------------

def _build_element(
    mask: np.ndarray,
    index: int,
    width: int,
    height: int,
    padding: int,
) -> dict[str, Any]:
    rle = binary_mask_to_rle(mask)
    raw_bbox = _rle_bounds(rle)
    if raw_bbox is None:
        return {}
    bbox = _pad_box(raw_bbox, width, height, padding)
    cx = bbox["x"] + bbox["w"] / 2
    cy = bbox["y"] + bbox["h"] / 2
    pixel_count = _rle_pixel_count(rle)
    return {
        "element_id": f"el_auto_{index:03d}",
        "bbox": bbox,
        "raw_bbox": raw_bbox,
        "center": {"x": round(cx, 2), "y": round(cy, 2)},
        "area": pixel_count,
        "mask_pixel_count": pixel_count,
        "source_ink_pixel_count": pixel_count,
        "position": _position(cx, cy, width, height),
        "ocr_text": "",
        "source_ink_rle": rle,
        "mask_rle": rle,
    }


def _run_sam2(
    capabilities: Any,
    image_path: Path,
    slide_dir: Path,
    settings: dict[str, Any],
    layout_boxes: list[dict[str, Any]],
) -> dict[str, Any]:
    started = time.perf_counter()
    probe = probe_backend(settings)
    base_url = probe.get("base_url")
    if not base_url:
        raise RuntimeError(probe.get("reason") or "SAM 后端不可用")

    engine = str(probe.get("engine") or ENGINE_SAM2)
    template = _load_sam3_workflow(settings) if engine == ENGINE_SAM3 else _load_workflow(settings)
    if template is None:
        raise RuntimeError("SAM 工作流模板缺失")

    with Image.open(image_path).convert("RGB") as source:
        width, height = source.size

    boxes_px: list[dict[str, int]] = []
    for box in layout_boxes or []:
        x1 = int(min(max(round(float(box.get("x1", 0))), 0), width - 1))
        y1 = int(min(max(round(float(box.get("y1", 0))), 0), height - 1))
        x2 = int(min(max(round(float(box.get("x2", width))), x1 + 1), width))
        y2 = int(min(max(round(float(box.get("y2", height))), y1 + 1), height))
        boxes_px.append({"x1": x1, "y1": y1, "x2": x2, "y2": y2})
    if not boxes_px:
        raise RuntimeError("无 DocLayout 框可作为 SAM 提示")

    padding = int(settings.get("component_padding_px", 12))
    model_filename = SAM2_TIERS[normalize_sam2_tier(settings.get("sam2_tier"))]
    checkpoint = str(settings.get("sam3_checkpoint") or DEFAULT_SAM3_CHECKPOINT).strip() or DEFAULT_SAM3_CHECKPOINT
    elements: list[dict[str, Any]] = []
    with _make_client(base_url, timeout=30.0) as upload_client:
        image_name = _upload_image(upload_client, image_path)

    for idx, bbox in enumerate(boxes_px):
        if capabilities is not None:
            capabilities.check_cancelled("")
        cx = (bbox["x1"] + bbox["x2"]) // 2
        cy = (bbox["y1"] + bbox["y2"]) // 2
        if engine == ENGINE_SAM3:
            workflow = _build_sam3_prompt(
                template,
                image_name,
                checkpoint=checkpoint,
                bboxes=[[bbox["x1"], bbox["y1"], bbox["x2"], bbox["y2"]]],
                positive=[{"x": cx, "y": cy}],
                negative=[],
                threshold=float(settings.get("sam3_threshold", 0.45)),
                refine_iterations=int(settings.get("sam3_refine_iterations", 2)),
                allowed_input_keys=probe.get("sam3_input_keys") or [],
            )
            mask = _execute_workflow_mask(base_url, workflow, (width, height), POLL_TIMEOUT)
        else:
            mask = _segment_one(
                base_url,
                image_name,
                template,
                [{"x": cx, "y": cy}],
                [],
                (width, height),
                POLL_TIMEOUT,
                model_filename,
            )
        element = _build_element(mask, len(elements), width, height, padding)
        if element:
            elements.append(element)

    if not elements:
        raise RuntimeError("SAM 未产出有效元素")

    elapsed_ms = round((time.perf_counter() - started) * 1000, 1)
    source_sha256 = _sha256(image_path)
    payload = {
        "stage_timing_ms": {"smart_segment": elapsed_ms},
        "layout_detection": {},
        "layout_binding": {"engine": engine},
        "slide_id": slide_dir.name,
        "source_sha256": source_sha256,
        "detection_settings_fingerprint": "",
        "detection_settings": settings,
        "canvas": {"width": width, "height": height},
        "elements": elements,
        "residual_elements": [],
        "source_foreground_pixel_count": sum(int(e["area"]) for e in elements),
        "grouping_pixel_count": sum(int(e["area"]) for e in elements),
        "pixel_evidence_separation": True,
        "foreground_pixel_count": sum(int(e["area"]) for e in elements),
        "segmentation_engine": engine,
        "engine_device": probe,
    }
    out_dir = slide_dir / "auto_mask"
    _write_json(out_dir / "auto_elements.json", payload)
    return payload


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def segment_elements(
    capabilities: Any,
    image_path: Path,
    slide_dir: Path,
    settings: dict[str, Any],
    layout_boxes: list[dict[str, Any]] | None = None,
    layout_record: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """分割引擎路由。任何智能路径失败都回退确定性 ``detect_elements``。"""
    device_mode = normalize_device_mode(settings.get("segmentation_device_mode"))
    layout_boxes = layout_boxes or []

    if device_mode == DEVICE_MODE_CPU:
        return detect_elements(image_path, slide_dir, settings, layout_boxes, layout_record)

    if device_mode in (DEVICE_MODE_AUTO, DEVICE_MODE_CUDA):
        try:
            probe = probe_backend(settings)
            if probe.get("status") == "available" and (
                device_mode == DEVICE_MODE_AUTO or _is_cuda(probe)
            ):
                return _run_sam2(capabilities, image_path, slide_dir, settings, layout_boxes)
        except Exception as exc:
            if _is_cancellation(exc):
                raise
            logger.warning("[segment] SAM 路径失败，回退确定性方案: %s", exc)
            _trip_breaker(f"SAM 调用失败: {type(exc).__name__}: {str(exc)[:200]}")

    return detect_elements(image_path, slide_dir, settings, layout_boxes, layout_record)


def _is_cuda(probe: dict[str, Any]) -> bool:
    name = str(probe.get("device_name", "")).lower()
    return bool(name) and "cpu" not in name


def _is_cancellation(exc: BaseException) -> bool:
    return type(exc).__name__ in {"CancelledError", "GenerationStopped", "StopRequested"}


# ---------------------------------------------------------------------------
# 手动智能选区：优先 SAM 3.1（支持点/框/概念词），自动兼容 SAM 2
# ---------------------------------------------------------------------------

def run_smart_selection(
    image_path: Path,
    positive: list[dict[str, int]],
    negative: list[dict[str, int]] | None = None,
    settings: dict[str, Any] | None = None,
    *,
    bbox: list[int] | None = None,
    text_prompt: str = "",
) -> dict[str, Any]:
    """手动勾画智能选区：返回 mask 的 row_runs_v1 与后端信息。"""
    settings = settings or {}
    probe = probe_backend(settings)
    base_url = probe.get("base_url")
    if not base_url:
        return {
            "success": False,
            "reason": probe.get("reason") or "智能分割后端不可用",
            "backend": probe,
        }
    engine = str(probe.get("engine") or ENGINE_SAM2)
    template = _load_sam3_workflow(settings) if engine == ENGINE_SAM3 else _load_workflow(settings)
    if template is None:
        return {"success": False, "reason": f"{engine.upper()} 工作流模板缺失", "backend": probe}

    with Image.open(image_path).convert("RGB") as source:
        width, height = source.size

    with _make_client(base_url, timeout=30.0) as upload_client:
        image_name = _upload_image(upload_client, Path(image_path))

    if engine == ENGINE_SAM3:
        checkpoint = str(settings.get("sam3_checkpoint") or DEFAULT_SAM3_CHECKPOINT).strip() or DEFAULT_SAM3_CHECKPOINT
        workflow = _build_sam3_prompt(
            template,
            image_name,
            checkpoint=checkpoint,
            text_prompt=text_prompt,
            bboxes=[bbox] if bbox and len(bbox) == 4 else [],
            positive=positive,
            negative=negative or [],
            threshold=float(settings.get("sam3_threshold", 0.45)),
            refine_iterations=int(settings.get("sam3_refine_iterations", 2)),
            allowed_input_keys=probe.get("sam3_input_keys") or [],
        )
        mask = _execute_workflow_mask(base_url, workflow, (width, height), POLL_TIMEOUT)
    else:
        model_filename = SAM2_TIERS[normalize_sam2_tier(settings.get("sam2_tier"))]
        mask = _segment_one(
            base_url,
            image_name,
            template,
            positive,
            negative or [],
            (width, height),
            POLL_TIMEOUT,
            model_filename,
        )
    rle = binary_mask_to_rle(mask)
    return {
        "success": True,
        "width": width,
        "height": height,
        "rle": rle,
        "pixel_count": _rle_pixel_count(rle),
        "engine": engine,
        "backend": probe,
    }
