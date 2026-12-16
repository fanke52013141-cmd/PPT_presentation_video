# -*- coding: utf-8 -*-
"""勾画标注 AI 规划器(W3):最小载荷、输出校验、与人工修改合并。

- 窄 LLM 依赖:``llm_generate(system, user) -> dict`` 由装配注入(生产为
  ``json_llm_service.generate_json_with_configured_llm`` 的受控包装);
  本模块不导入 server、不持有客户端。
- 格式损坏最多一次修复/重试(LLM 服务内建);解析失败保留现有草稿并报告。
- 重规划不覆盖 locked/modified 条目;AI 初始建议作为可恢复快照保存
  (页级 ai_suggestion_snapshot)。
- 校验:beat 存在、码点切片与 quote 一致、token 存在、样式合法、
  密度上限(默认每页最多 3 条,emphasis=weak 1 条)、重复建议剔除。
"""
from __future__ import annotations
from annotation_contracts import EMPHASIS_LIMITS

import logging
from annotation_precision import (
    normalize_compare_text as _normalize_compare_text,
    values_equivalent as _values_equivalent,
)
from artifact_fingerprint import sha256_json
from runtime_support import is_timeout_exception
from dataclasses import dataclass, replace
from typing import Any, Callable, Dict, List, Optional, Tuple

from annotation_contracts import (
    AnnotationItem,
    AnnotationPage,
    Issue,
    RECOMMENDATION_CATEGORIES,
    anchor_quote_matches,
)
from annotation_prompt_templates import AnnotationPromptStore, compose_plan_prompts

logger = logging.getLogger("PPTStudio.AnnotationPlanner")

VALID_STYLES = ("ellipse", "underline", "highlighter")
MAX_SUGGESTIONS = EMPHASIS_LIMITS
DENSE_EMPHASIS_LIMITS = {"weak": 2, "moderate": 4, "strong": 6}
DENSE_BEAT_THRESHOLD = 6
MAX_RANGE_CODEPOINTS = 40


def effective_max_suggestions(emphasis: str, beat_count: int) -> int:
    """Scale annotation cap smoothly for high-density panoramic slides (>=6 beats)."""
    if beat_count >= DENSE_BEAT_THRESHOLD:
        return DENSE_EMPHASIS_LIMITS.get(emphasis, DENSE_EMPHASIS_LIMITS["moderate"])
    return MAX_SUGGESTIONS.get(emphasis, MAX_SUGGESTIONS["moderate"])


@dataclass(frozen=True)
class AnnotationPlannerDependencies:
    prompt_store: AnnotationPromptStore
    llm_generate: Callable[..., Dict[str, Any]]  # (system_prompt=, user_prompt=, ...) -> dict


class AnnotationPlanningError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


class AnnotationPlanner:
    def __init__(self, dependencies: AnnotationPlannerDependencies):
        self._deps = dependencies

    # ------------------------------------------------------------ 主流程

    def plan_slide(
        self,
        run_dir: str,
        slide_id: str,
        beats: List[Dict[str, Any]],
        candidates: List[Dict[str, Any]],
        page: Optional[AnnotationPage],
        *,
        emphasis: str,
        image_hash: Optional[str],
        narration_hash: Optional[str],
        now_iso: str,
    ) -> Tuple[List[AnnotationItem], Dict[str, Any], List[Issue]]:
        """对本页执行一次 AI 规划,返回 (新增条目, 建议快照, 校验问题)。

        - 不覆盖 locked/modified 条目;本函数只产出新增条目，删除由用户显式操作。
        - LLM 输出非法字段一律拒绝并记录 issue;不猜测 ID。
        """
        system_prompt, source = self._deps.prompt_store.effective_system_prompt(run_dir)
        protected = self._protected_summaries(page)
        prompts = compose_plan_prompts(
            system_prompt=system_prompt,
            beats=beats,
            candidates=candidates,
            protected_items=protected,
            emphasis=emphasis,
        )
        schema_hint = (
            '{"schema_version":"annotation_plan_v2","suggestions":[{"beat_id":"...","range":[0,1],"quote":"...","target_lines":[{"line_id":"...","text":"..."}],"category":"conclusion|contrast|condition|action|evidence|concept","priority":1,"style":"ellipse|underline|highlighter","reason":"...","ambiguous":false}]}'
            if "target_lines" in (system_prompt or "")
            else '{"schema_version":"annotation_plan_v2","suggestions":[{"beat_id":"...","range":[0,1],"quote":"...","target_candidate_ids":["..."],"category":"conclusion|contrast|condition|action|evidence|concept","priority":1,"style":"ellipse|underline|highlighter","reason":"...","ambiguous":false}]}'
        )
        for attempt in range(2):
            try:
                raw = self._deps.llm_generate(
                    system_prompt=prompts["system"],
                    user_prompt=prompts["user"],
                    run_dir=run_dir,
                    artifact_prefix=f"annotation_plan_{slide_id}",
                    schema_hint=schema_hint,
                )
                break
            except Exception as exc:
                if is_timeout_exception(exc) and attempt == 0:
                    logger.warning("Annotation recommendation timed out for %s; retrying once", slide_id)
                    continue
                if is_timeout_exception(exc):
                    raise AnnotationPlanningError("llm_timeout", "AI 重点推荐两次请求均超时，请稍后重试；已有标注已保留。") from exc
                raise AnnotationPlanningError("llm_failed", str(exc)) from exc

        snapshot = {
            "version": 1,
            "schema_version": "annotation_plan_v2",
            "prompt_source": source,
            "prompt_hash": sha256_json([system_prompt, source]),
            "emphasis": emphasis,
            "created_at": now_iso,
            "suggestions": raw.get("suggestions") if isinstance(raw, dict) else None,
        }
        issues: List[Issue] = []
        suggestions = self._normalize_suggestions(
            raw,
            beats,
            candidates,
            issues,
            max_suggestions=effective_max_suggestions(emphasis, len(beats)),
            protected_items=protected,
            existing_targets=[
                tuple(item.target.token_ids)
                for item in (page.items if page else ())
                if item.target.token_ids
            ],
        )
        suggestions = [replace(item, inputs=replace(item.inputs, image_hash=image_hash, narration_hash=narration_hash)) for item in suggestions]
        from annotation_spatial import snap_polygons_to_ink
        from annotation_visual_quality import fit_ai_annotation
        from project_storage import slide_file
        image_path = slide_file(run_dir, slide_id, "visual_draft.png")
        snapped_suggestions: List[AnnotationItem] = []
        for item in suggestions:
            tight_polys = snap_polygons_to_ink(image_path, item.target.polygons)
            tight_target = replace(item.target, polygons=tight_polys)
            snapped_suggestions.append(fit_ai_annotation(
                image_path, replace(item, target=tight_target), candidates,
            ))
        suggestions = snapped_suggestions
        snapshot.update(image_hash=image_hash, narration_hash=narration_hash)
        return suggestions, snapshot, issues

    # ------------------------------------------------------------ 校验

    def _protected_summaries(self, page: Optional[AnnotationPage]) -> List[Dict[str, Any]]:
        protected: List[Dict[str, Any]] = []
        for item in page.items if page else ():
            if item.protection.source != "manual" and not item.protection.locked and not item.protection.modified_fields:
                continue
            protected.append(
                {
                    "quote": item.anchor.quote if item.anchor else (item.target.quote or ""),
                    "beat_id": item.anchor.beat_id if item.anchor else None,
                    "style": item.style.type,
                    "locked": item.protection.locked,
                    "source": item.protection.source,
                    "target_kind": item.target.kind,
                    "target_candidate_ids": list(item.target.token_ids),
                }
            )
        return protected

    def _normalize_suggestions(
        self,
        raw: Any,
        beats: List[Dict[str, Any]],
        candidates: List[Dict[str, Any]],
        issues: List[Issue],
        *,
        max_suggestions: int,
        protected_items: List[Dict[str, Any]],
        existing_targets: List[Tuple[str, ...]],
    ) -> List[AnnotationItem]:
        from annotation_contracts import (
            AnnotationAnchor,
            AnnotationInputs,
            AnnotationProtection,
            AnnotationStatus,
            AnnotationStyle,
            AnnotationTarget,
            AnnotationTiming,
        )

        if not isinstance(raw, dict) or not isinstance(raw.get("suggestions"), list):
            issues.append(Issue("suggestions", "bad_structure", "模型输出缺少 suggestions 数组"))
            return []
        if raw.get("schema_version") != "annotation_plan_v2":
            issues.append(Issue("schema_version", "bad_version", "模型输出 schema_version 必须为 annotation_plan_v2"))
            return []
        unexpected = set(raw) - {"schema_version", "suggestions"}
        if unexpected:
            issues.append(Issue("output", "unexpected_fields", f"模型输出包含未定义字段: {', '.join(sorted(unexpected))}"))
            return []
        beat_map = {str(b.get("beat_id")): str(b.get("spoken_text") or "") for b in beats}
        beat_meta = {str(b.get("beat_id")): b for b in beats}
        candidate_map = {str(c.get("token_id")): c for c in candidates}
        token_order = {str(c.get("token_id")): index for index, c in enumerate(candidates)}
        existing_target_sets = {frozenset(ids) for ids in existing_targets if ids}
        protected_beat_quotes = {
            (str(p.get("beat_id")), str(p.get("quote") or ""))
            for p in protected_items
            if p.get("beat_id") and p.get("quote")
        }

        items: List[AnnotationItem] = []
        seen_quotes: set[tuple[str, str]] = set()
        seen_targets: set[tuple[str, tuple[str, ...]]] = set()
        for index, suggestion in enumerate(raw["suggestions"]):
            path = f"suggestions[{index}]"
            if not isinstance(suggestion, dict):
                issues.append(Issue(path, "bad_structure", "建议必须是对象"))
                continue
            base_required_fields = {
                "beat_id", "range", "quote", "category", "priority",
                "style", "reason", "ambiguous",
            }
            missing_fields = base_required_fields - set(suggestion)
            if "target_lines" not in suggestion and "target_candidate_ids" not in suggestion:
                missing_fields.add("target_lines|target_candidate_ids")
            if missing_fields:
                issues.append(Issue(path, "missing_fields", f"建议缺少必需字段: {', '.join(sorted(missing_fields))}"))
                continue
            beat_id = suggestion.get("beat_id")
            spoken = beat_map.get(str(beat_id))
            if spoken is None:
                issues.append(Issue(f"{path}.beat_id", "unknown_beat", f"语块 {beat_id} 不存在"))
                continue
            style_type = suggestion.get("style")
            if style_type not in VALID_STYLES:
                issues.append(Issue(f"{path}.style", "bad_enum", f"style 必须是 {VALID_STYLES} 之一"))
            category = suggestion.get("category")
            if category not in RECOMMENDATION_CATEGORIES:
                issues.append(Issue(f"{path}.category", "bad_enum", "category 必须是定义的重点类型之一"))
                continue
            priority = suggestion.get("priority")
            if isinstance(priority, bool) or not isinstance(priority, int) or priority not in (1, 2, 3):
                issues.append(Issue(f"{path}.priority", "bad_range", "priority 必须是 1、2 或 3"))
                continue
            ambiguous = suggestion.get("ambiguous")
            reason = suggestion.get("reason")
            if not isinstance(ambiguous, bool):
                issues.append(Issue(f"{path}.ambiguous", "bad_type", "ambiguous 必须是布尔值"))
                continue
            if not isinstance(reason, str) or len(reason) > 40:
                issues.append(Issue(f"{path}.reason", "bad_string", "reason 必须是 40 字以内的字符串"))
                continue
            if ambiguous and not reason.strip():
                issues.append(Issue(f"{path}.reason", "required", "ambiguous=true 时必须说明分歧点"))
                continue
            unexpected = set(suggestion) - {
                "beat_id", "range", "quote", "target_lines", "target_candidate_ids",
                "category", "priority", "style", "reason", "ambiguous",
            }
            if unexpected:
                issues.append(Issue(path, "unexpected_fields", f"建议包含未定义字段: {', '.join(sorted(unexpected))}"))
                continue
            range_value = suggestion.get("range")
            quote = suggestion.get("quote")
            if (
                not isinstance(range_value, list)
                or len(range_value) != 2
                or not all(isinstance(v, int) and not isinstance(v, bool) for v in range_value)
            ):
                issues.append(Issue(f"{path}.range", "bad_range", "range 必须是 [start, end] 整数"))
                continue
            start, end = range_value
            if not isinstance(quote, str) or not quote:
                issues.append(Issue(f"{path}.quote", "bad_quote", "quote 必须是非空字符串"))
                continue
            if end - start > MAX_RANGE_CODEPOINTS or len(quote) > MAX_RANGE_CODEPOINTS:
                issues.append(Issue(f"{path}.range", "too_long", f"锚点范围超过 {MAX_RANGE_CODEPOINTS} 个码点"))
                continue
            range_valid = (
                0 <= start < end <= len(spoken)
                and anchor_quote_matches(spoken, AnnotationAnchor(
                    beat_id=str(beat_id), range_start=start, range_end=end, quote=quote,
                    occurrence=1, context_before="", context_after="",
                ))
            )
            if not range_valid:
                # LLMs frequently miscount Unicode codepoint offsets by 1-2 chars
                # even when `quote` is an exact verbatim substring of `spoken`.
                # Only a unique quote permits offset repair. Even a nearby
                # repeated phrase may be spoken at a very different time.
                pos = spoken.find(quote)
                if pos < 0:
                    issues.append(Issue(f"{path}.quote", "quote_mismatch", "quote 与讲稿码点切片不一致"))
                    continue
                if spoken.find(quote, pos + 1) >= 0:
                    issues.append(Issue(f"{path}.range", "ambiguous_anchor", "讲稿中存在重复内容，无法确定本次讲解时间"))
                    continue
                start, end = pos, pos + len(quote)

            from annotation_spatial import check_spatial_target_continuity, expand_target_lines, selection_review_issue

            explicit_ordinal = False
            if "target_lines" in suggestion and suggestion.get("target_lines") is not None:
                entries = suggestion["target_lines"]
                expanded_ids, expand_err = expand_target_lines(entries, candidates, spoken_prefix=spoken[:start])
                if expand_err is not None or not expanded_ids:
                    err_code, err_msg = expand_err or ("required", "必须给出画面候选")
                    issues.append(Issue(f"{path}.target_lines", err_code, err_msg))
                    continue
                token_ids = sorted(set(expanded_ids), key=lambda token_id: token_order[token_id])
                explicit_ordinal = len(entries) == 1 and "occurrence" in entries[0]
                target_field_path = f"{path}.target_lines"
            else:
                token_ids_raw = suggestion.get("target_candidate_ids")
                if not isinstance(token_ids_raw, list) or not token_ids_raw or not all(isinstance(token_id, str) and token_id for token_id in token_ids_raw):
                    issues.append(Issue(f"{path}.target_candidate_ids", "required", "必须给出画面候选"))
                    continue
                token_ids = []
                unknown_tokens = False
                for token_id in token_ids_raw:
                    candidate = candidate_map.get(str(token_id))
                    if candidate is None:
                        issues.append(Issue(f"{path}.target_candidate_ids", "unknown_token", f"候选 {token_id} 不存在"))
                        unknown_tokens = True
                        break
                    token_ids.append(str(token_id))
                if unknown_tokens:
                    continue
                token_ids = sorted(set(token_ids), key=lambda token_id: token_order[token_id])
                target_field_path = f"{path}.target_candidate_ids"

            # Verify spatial visual continuity: strict intra-line contiguity +
            # spatially adjacent line wraps without skipping intervening text in
            # the same column/card (multi-column OCR order interleaving is allowed).
            if not check_spatial_target_continuity(candidates, token_ids):
                issues.append(Issue(
                    target_field_path, "discontinuous_target",
                    "画面目标跳过了中间文字或跨越无关区域，已剔除；请选择连续完整的目标",
                ))
                continue
            polygons = [candidate_map[token_id].get("polygon") or [] for token_id in token_ids]
            from annotation_contracts import LIMITS as _ANN_LIMITS

            max_polys = int(_ANN_LIMITS.get("max_polygons_per_target", 12))
            if len(polygons) > max_polys:
                # Merge char-level polygons per OCR line_id so multi-character phrases
                # stay crisp and never exceed annotation_contracts' polygon cap.
                by_line: Dict[str, List[List[Any]]] = {}
                line_order: List[str] = []
                for tid in token_ids:
                    cand = candidate_map[tid]
                    poly = cand.get("polygon") or []
                    if len(poly) != 4:
                        continue
                    lid = str(cand.get("line_id") or tid)
                    if lid not in by_line:
                        by_line[lid] = []
                        line_order.append(lid)
                    by_line[lid].append(poly)
                merged_polys: List[List[List[float]]] = []
                for lid in line_order:
                    xs = [p[0] for poly in by_line[lid] for p in poly]
                    ys = [p[1] for poly in by_line[lid] for p in poly]
                    if xs and ys:
                        x0, x1, y0, y1 = min(xs), max(xs), min(ys), max(ys)
                        merged_polys.append([[x0, y0], [x1, y0], [x1, y1], [x0, y1]])
                polygons = merged_polys[:max_polys]
            # Step 4 Mask spatial ownership guard (when candidates carry group metadata)
            selected_group_ids: List[str] = []
            selected_group_roles: List[str] = []
            selected_reveal_orders: List[int] = []
            for tid in token_ids:
                cand = candidate_map[tid]
                cgid = str(cand.get("group_id") or "").strip()
                if cgid and cgid not in selected_group_ids:
                    selected_group_ids.append(cgid)
                crole = str(cand.get("group_role") or "").strip().lower()
                if crole:
                    selected_group_roles.append(crole)
                if isinstance(cand.get("reveal_order"), int):
                    selected_reveal_orders.append(cand["reveal_order"])
            beat_info = beat_meta.get(str(beat_id), {})
            beat_role = str(beat_info.get("group_role") or "").strip().lower()
            beat_order = beat_info.get("reveal_order") if isinstance(beat_info.get("reveal_order"), int) else None
            if len(selected_group_ids) > 1:
                issues.append(Issue(
                    target_field_path,
                    "cross_mask_group_target",
                    "目标跨越了多个视觉组，请只选择同一视觉组内的连续文字",
                ))
                continue
            if selected_group_roles and beat_role and beat_role != "title" and all(r == "title" for r in selected_group_roles):
                issues.append(Issue(
                    target_field_path,
                    "title_target_for_body_beat",
                    "正文语块不得勾画主标题区域文字",
                ))
                continue
            if beat_order is not None and selected_reveal_orders and min(selected_reveal_orders) > beat_order:
                issues.append(Issue(
                    target_field_path,
                    "future_mask_group_target",
                    "目标文字属于尚未出现的后续视觉组，已拦截",
                ))
                continue

            canonical_target = frozenset(token_ids)
            if canonical_target in existing_target_sets or (str(beat_id), quote) in protected_beat_quotes:
                continue
            if style_type not in VALID_STYLES:
                continue
            granularity = "line" if any(candidate_map[t].get("granularity") == "line" for t in token_ids) else "char"
            screen_quote = "".join(str(candidate_map[t].get("text") or "") for t in token_ids)
            uncertain_ocr = any(marker in screen_quote for marker in ("▣", "�", "\ufffc"))
            # OCR commonly renders a value compactly while narration says it
            # aloud.  Admit only the narrow value forms validated in
            # annotation_precision.  All other textual differences, including
            # percentage points, signs and units, remain explicit review work.
            mismatched_text = (_normalize_compare_text(screen_quote) != _normalize_compare_text(quote)
                               and not _values_equivalent(quote, screen_quote))
            from annotation_target_resolver import candidate_review_issues
            review_issues = candidate_review_issues([candidate_map[t] for t in token_ids])
            if ambiguous:
                review_issues.append({"code": "ambiguous", "message": reason})
            if uncertain_ocr:
                review_issues.append({"code": "ocr_text_uncertain", "message": "画面文字含未识别字符，请先核对 OCR 文字"})
            if mismatched_text:
                numeric = any(c.isdigit() for c in quote + screen_quote)
                review_issues.append({
                    "code": "screen_narration_mismatch",
                    "message": "画面与讲稿不一致，请核对数字、符号和单位" if numeric else "画面文字与讲稿用词不同，请核对对应关系",
                })
            else:
                issue = selection_review_issue(
                    candidates, token_ids, spoken=spoken, start=start, end=end,
                    beat_group=str(beat_info.get("group_id") or ""), explicit_ordinal=explicit_ordinal,
                )
                if issue:
                    review_issues.append(issue)
            quote_key = (str(beat_id), quote)
            target_key = (str(beat_id), tuple(token_ids))
            if quote_key in seen_quotes or target_key in seen_targets:
                continue  # 重复建议静默剔除(同语块同短语只保留一条)
            seen_quotes.add(quote_key)
            seen_targets.add(target_key)
            if style_type == "ellipse":
                item_style = AnnotationStyle(type="ellipse", color="#D9480F", opacity=0.90, width=4, padding=6, seed=0)
            elif style_type == "underline":
                item_style = AnnotationStyle(type="underline", color="#D9480F", opacity=0.92, width=4, padding=3, seed=0)
            else:
                item_style = AnnotationStyle(type="highlighter", color="#F6CE46", opacity=0.28, width=5, padding=4, seed=0)
            items.append(
                AnnotationItem(
                    annotation_id="",  # 由调用方分配
                    target=AnnotationTarget(
                        kind="text",
                        layout_revision=None,
                        token_ids=tuple(token_ids),
                        polygons=tuple(tuple((p[0], p[1]) for p in poly) for poly in polygons if len(poly) == 4),
                        quote=screen_quote,
                        granularity=granularity,
                        mask_group_ids=tuple(dict.fromkeys(
                            str(candidate_map[tid].get("mask_group_id") or candidate_map[tid]["group_id"])
                            for tid in token_ids if candidate_map[tid].get("group_id")
                        )),
                    ),
                    anchor=AnnotationAnchor(
                        beat_id=str(beat_id),
                        range_start=start,
                        range_end=end,
                        quote=quote,
                        occurrence=1 + spoken.count(quote, 0, start),
                        context_before="",
                        context_after="",
                    ),
                    style=item_style,
                    timing=AnnotationTiming(
                        trigger_mode="anchor_start", offset_sec=0.0, draw_duration_sec=0.6,
                        hold_mode="slide_end", hold_duration_sec=None, exit_duration_sec=0.0,
                    ),
                    status=AnnotationStatus(
                        content="draft",
                        spatial="needs_review" if review_issues or granularity == "line" else "valid",
                        temporal="awaiting_audio",
                    ),
                    protection=AnnotationProtection(source="ai", modified_fields=(), locked=False),
                    inputs=AnnotationInputs(image_hash=None, narration_hash=None, audio_hash=None),
                    review_issues=tuple(review_issues),
                    recommendation={
                        "category": category,
                        "priority": priority,
                        "reason": reason,
                    },
                )
            )
        items.sort(key=lambda item: item.recommendation["priority"] if item.recommendation else 3)
        if len(items) > max_suggestions:
            # Density is a deliberate presentation choice. The retained highest
            # priority suggestions are valid, so truncation must not turn the
            # page into a review item or block automatic application.
            items = items[:max_suggestions]
        # On dense slides reserve persistent ink for the two highest priorities.
        # This list contains new AI suggestions only, before merging manual edits.
        if len(items) >= 4:
            items[2:] = [
                replace(item, timing=replace(item.timing, hold_mode="beat_end", exit_duration_sec=0.2))
                for item in items[2:]
            ]
        return items
