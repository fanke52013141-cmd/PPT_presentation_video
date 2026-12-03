#!/usr/bin/env python3
"""Validate visual_contract.json grounding and production invariants.

The validator keeps hard production rules separate from style generalization:
- every slide has exactly one title group in the narration-first contract
- the narration-first contract does not permit slide subtitles
- visual groups remain maskable and narration-grounded
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

try:
    from scripts.pipeline_profiles import read_pipeline_profile
    from scripts.visual_group_semantics import visual_group_atomicity_issues
except ModuleNotFoundError:
    from pipeline_profiles import read_pipeline_profile
    from visual_group_semantics import visual_group_atomicity_issues


SUBTITLE_POLICY_WITH_SUBTITLE = "all_slides_have_subtitle"
SUBTITLE_POLICY_NO_SUBTITLE = "no_slides_have_subtitle"
SUBTITLE_POLICY_OPTIONAL = "optional_subtitles"
ALLOWED_SUBTITLE_POLICIES = {SUBTITLE_POLICY_WITH_SUBTITLE, SUBTITLE_POLICY_NO_SUBTITLE, SUBTITLE_POLICY_OPTIONAL}
DEFAULT_MIN_REVEALABLE_GROUPS = 1
DEFAULT_MAX_REVEALABLE_GROUPS = 10


class ContractError(RuntimeError):
    pass


def read_json(path: Path) -> dict[str, Any]:
    if not path.exists():
        raise ContractError(f"Missing JSON file: {path}")
    try:
        value = json.loads(path.read_text(encoding="utf-8-sig"))
    except json.JSONDecodeError as exc:
        raise ContractError(f"Invalid JSON file: {path}: {exc}") from exc
    if not isinstance(value, dict):
        raise ContractError(f"JSON file must contain an object: {path}")
    return value


def require_non_empty(value: Any, message: str) -> str:
    text = str(value or "").strip()
    if not text:
        raise ContractError(message)
    return text


def validate_presentation_policy(contract: dict[str, Any]) -> dict[str, Any]:
    policy = contract.get("presentation_policy")
    if not isinstance(policy, dict):
        raise ContractError("Contract missing presentation_policy")
    subtitle_policy = str(policy.get("subtitle_policy") or "").strip()
    if subtitle_policy not in ALLOWED_SUBTITLE_POLICIES:
        raise ContractError(
            "presentation_policy.subtitle_policy must be "
            f"{SUBTITLE_POLICY_WITH_SUBTITLE}, {SUBTITLE_POLICY_NO_SUBTITLE}, or {SUBTITLE_POLICY_OPTIONAL}"
        )
    return policy


def validate_group_semantics(
    slide_id: str,
    group: dict[str, Any],
    group_id: str,
    role: str,
) -> str:
    content_unit_id = require_non_empty(
        group.get("content_unit_id"),
        f"Visual group {group_id} missing content_unit_id in {slide_id}",
    )
    if role != "decoration":
        require_non_empty(group.get("mask_target"), f"Visual group {group_id} missing mask_target in {slide_id}")
    return content_unit_id


def validate_slide(
    slide: dict[str, Any],
    min_groups: int,
    max_groups: int,
    profile: dict[str, Any],
    presentation_policy: dict[str, Any],
    enforce_reveal_atomicity: bool = True,
) -> None:
    slide_id = str(slide.get("slide_id", "")).strip()
    if not slide_id:
        raise ContractError("Slide missing slide_id")
    require_non_empty(slide.get("main_title"), f"Slide missing main_title: {slide_id}")

    subtitle_policy = str(presentation_policy.get("subtitle_policy") or "").strip()
    strict_one_to_one_mapping = (
        str(presentation_policy.get("visual_narration_mapping") or "").strip()
        == "one_visual_element_to_one_narration_beat_v1"
    )
    if strict_one_to_one_mapping and subtitle_policy != SUBTITLE_POLICY_NO_SUBTITLE:
        raise ContractError("Narration-first visual contracts must use no_slides_have_subtitle")
    subtitle = str(slide.get("subtitle") or "").strip()
    if subtitle_policy == SUBTITLE_POLICY_WITH_SUBTITLE and not subtitle:
        raise ContractError(f"presentation_policy requires subtitle, but subtitle is empty in {slide_id}")
    if subtitle_policy == SUBTITLE_POLICY_NO_SUBTITLE and subtitle:
        raise ContractError(f"presentation_policy forbids subtitle, but subtitle is present in {slide_id}")

    groups = slide.get("visual_groups")
    if not isinstance(groups, list):
        groups = []
    # Manual mode: empty visual_groups means the slide is a full-slide static
    # image with no Mask reveal layers. Skip all group-related checks; beats
    # may carry null/empty group_id and omit content_unit_id/visible_anchor.
    manual_mode = len(groups) == 0
    # The profile range describes revealable visual anchors, not the fixed
    # title/subtitle groups. Counting the static header made a valid page with
    # five body islands look like seven groups and only produced a warning after
    # the contract had already been accepted.
    revealable_groups = [
        group for group in groups
        if isinstance(group, dict)
        and str(group.get("role") or "").strip().lower() not in {"title", "subtitle", "decoration"}
    ]
    if not manual_mode:
        if len(revealable_groups) < min_groups:
            raise ContractError(
                f"Expected at least {min_groups} revealable visual group(s) in {slide_id}, "
                f"got {len(revealable_groups)} ({len(groups)} including static title/subtitle groups)"
            )
        if max_groups > 0 and len(revealable_groups) > max_groups:
            print(
                f"Warning: {slide_id} has {len(revealable_groups)} revealable visual groups; "
                f"this exceeds the configured density guide of {max_groups}. "
                "The contract remains valid when every group is semantically independent, narration-bound, and maskable.",
                file=sys.stderr,
            )
        if enforce_reveal_atomicity:
            atomicity_issues = visual_group_atomicity_issues(slide)
            if atomicity_issues:
                issue = atomicity_issues[0]
                raise ContractError(
                    f"Visual group {issue['group_id']} in {slide_id} describes multiple independent visual islands "
                    f"({', '.join(issue['signals'])}). Split them into separate body groups with separate narration beats, "
                    "or mark the group reveal_mode as together when all islands must appear with one narration beat."
                )

    group_ids: set[str] = set()
    title_group_ids: set[str] = set()
    content_unit_ids: set[str] = set()
    visible_text_by_id: dict[str, str] = {}
    content_unit_by_group_id: dict[str, str] = {}
    for group in groups:
        if not isinstance(group, dict):
            raise ContractError(f"Invalid visual group in {slide_id}")
        group_id = str(group.get("id", "")).strip()
        if not group_id:
            raise ContractError(f"Visual group missing id in {slide_id}")
        if group_id in group_ids:
            raise ContractError(f"Duplicate visual group id in {slide_id}: {group_id}")
        group_ids.add(group_id)
        role = str(group.get("role", "content_body")).strip()
        if strict_one_to_one_mapping and role == "subtitle":
            raise ContractError(f"Narration-first visual contract forbids subtitle group in {slide_id}: {group_id}")
        if role == "title":
            title_group_ids.add(group_id)
        for key in ["visible_text", "visual_anchor", "narration_function"]:
            if not str(group.get(key, "")).strip():
                raise ContractError(f"Visual group {group_id} missing {key} in {slide_id}")
        content_unit_id = validate_group_semantics(slide_id, group, group_id, role)
        if content_unit_id in content_unit_ids:
            raise ContractError(f"Duplicate content_unit_id in {slide_id}: {content_unit_id}")
        content_unit_ids.add(content_unit_id)
        content_unit_by_group_id[group_id] = content_unit_id
        visible_text_by_id[group_id] = str(group.get("visible_text", "")).strip()

    title_policy = str(presentation_policy.get("title_policy") or "required").strip().lower()
    slide_shows_title = slide.get("show_title")
    title_disabled_for_slide = (title_policy == "disabled") or (slide_shows_title is False)
    if not manual_mode and strict_one_to_one_mapping:
        if title_disabled_for_slide:
            if len(title_group_ids) != 0:
                raise ContractError(
                    f"Expected zero title visual groups in titleless slide {slide_id}, got {len(title_group_ids)}"
                )
        elif len(title_group_ids) != 1:
            raise ContractError(f"Expected exactly one title visual group in {slide_id}, got {len(title_group_ids)}")

    beats = slide.get("narration_beats")
    if not isinstance(beats, list) or not beats:
        raise ContractError(f"Slide missing narration_beats[]: {slide_id}")
    beat_ids: set[str] = set()
    spoken_group_ids: set[str] = set()
    spoken_beat_count_by_group: dict[str, int] = {}
    for beat in beats:
        if not isinstance(beat, dict):
            raise ContractError(f"Invalid narration beat in {slide_id}")
        beat_id = str(beat.get("id", "")).strip()
        group_id = str(beat.get("group_id", "")).strip()
        content_unit_id = str(beat.get("content_unit_id", "")).strip()
        if not beat_id:
            raise ContractError(f"Narration beat missing id in {slide_id}")
        if beat_id in beat_ids:
            raise ContractError(f"Duplicate narration beat id in {slide_id}: {beat_id}")
        beat_ids.add(beat_id)
        if manual_mode:
            # In manual mode, beats are not bound to visual groups. Skip the
            # group_id/content_unit_id cross-checks but still require spoken text.
            if not content_unit_id:
                # Auto-fill is allowed; an empty content_unit_id is acceptable
                # because there is no group to bind to. Downstream consumers
                # treat the beat as a standalone narration segment.
                pass
        else:
            if group_id not in group_ids:
                raise ContractError(f"Beat {beat_id} references unknown group_id in {slide_id}: {group_id}")
            expected_content_unit_id = content_unit_by_group_id[group_id]
            if not content_unit_id:
                raise ContractError(f"Beat {beat_id} missing content_unit_id in {slide_id}")
            if content_unit_id != expected_content_unit_id:
                raise ContractError(
                    f"Beat {beat_id} content_unit_id does not match group in {slide_id}: "
                    f"{content_unit_id} != {expected_content_unit_id}"
                )
            for key in ["visible_anchor", "spoken_intent"]:
                if not str(beat.get(key, "")).strip():
                    raise ContractError(f"Beat {beat_id} missing {key} in {slide_id}")
        spoken_text = str(beat.get("spoken_text", "")).strip()
        if not spoken_text:
            raise ContractError(f"Narration beat {beat_id} has empty spoken_text in {slide_id}")
        if spoken_text:
            if group_id:
                spoken_group_ids.add(group_id)
                spoken_beat_count_by_group[group_id] = spoken_beat_count_by_group.get(group_id, 0) + 1
            if not manual_mode:
                visible_anchor = str(beat.get("visible_anchor", "")).strip()
                visible_text = visible_text_by_id.get(group_id, "")
                if visible_anchor not in spoken_text and visible_text not in spoken_text:
                    print(
                        f"Warning: beat {beat_id} in {slide_id} does not literally mention its visible anchor/text.",
                        file=sys.stderr,
                    )

    if manual_mode:
        # No group-binding invariants to check; beats are free-standing.
        return

    revealable_group_ids = {
        str(group.get("id") or "").strip()
        for group in revealable_groups
        if isinstance(group, dict)
    }
    if strict_one_to_one_mapping:
        required_spoken_group_ids = title_group_ids | revealable_group_ids
        for group_id in sorted(required_spoken_group_ids):
            spoken_count = spoken_beat_count_by_group.get(group_id, 0)
            if spoken_count == 1:
                continue
            raise ContractError(
                f"Visual group {group_id} in {slide_id} must have exactly one non-empty narration beat, "
                f"got {spoken_count}"
            )
    elif spoken_group_ids and not (spoken_group_ids & revealable_group_ids):
        raise ContractError(
            f"All spoken narration is bound to static title/subtitle groups in {slide_id}; "
            "at least one spoken beat must be bound to a revealable body group"
        )


def validate_contract(
    contract: dict[str, Any],
    min_groups: int,
    max_groups: int,
    profile: dict[str, Any],
    enforce_reveal_atomicity: bool = True,
) -> int:
    if contract.get("version") != "visual_contract_v1":
        raise ContractError("Contract version must be visual_contract_v1")
    presentation_policy = validate_presentation_policy(contract)
    slides = contract.get("slides")
    if not isinstance(slides, list) or not slides:
        raise ContractError("Contract must contain non-empty slides[]")
    for slide in slides:
        if not isinstance(slide, dict):
            raise ContractError("Each slide must be an object")
        validate_slide(
            slide,
            min_groups=min_groups,
            max_groups=max_groups,
            profile=profile,
            presentation_policy=presentation_policy,
            enforce_reveal_atomicity=enforce_reveal_atomicity,
        )
    return len(slides)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Validate visual narration grounding contract.")
    parser.add_argument("--contract", required=True, type=Path)
    parser.add_argument("--min-groups", type=int, default=DEFAULT_MIN_REVEALABLE_GROUPS)
    parser.add_argument(
        "--max-groups",
        type=int,
        default=DEFAULT_MAX_REVEALABLE_GROUPS,
        help="Advisory visual-density threshold; exceeding it emits a warning instead of rejecting the contract.",
    )
    parser.add_argument("--profile", type=Path)
    parser.add_argument(
        "--allow-combined-visual-groups",
        action="store_true",
        help="Skip Mask/reveal atomicity checks when the project does not run AI Mask.",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    try:
        profile = read_pipeline_profile(args.profile.resolve()) if args.profile else read_pipeline_profile()
        count = validate_contract(
            read_json(args.contract),
            min_groups=args.min_groups,
            max_groups=args.max_groups,
            profile=profile,
            enforce_reveal_atomicity=not args.allow_combined_visual_groups,
        )
    except ContractError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    print(f"Validated visual contract for {count} slide(s)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
