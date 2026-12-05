from __future__ import annotations

import argparse
import hashlib
import json
import xml.etree.ElementTree as ET
from difflib import SequenceMatcher
from pathlib import Path
from typing import Mapping, Sequence

from scripts.davinci import caption_animation_step_3C as animation_normalizer
from video_cloner.resolve import fcpxml as canonical
from video_cloner.analysis.caption_text_evidence import visual_text_supports_label


REPORT_SCHEMA = "video_cloner.standalone_textplus.v1"


class StandaloneTextplusError(RuntimeError):
    pass


def _read(path: str | Path, label: str) -> tuple[Path, dict]:
    resolved = Path(path).expanduser().resolve()
    try:
        value = json.loads(resolved.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError) as error:
        raise StandaloneTextplusError(f"missing or malformed {label}: {resolved}") from error
    if not isinstance(value, dict):
        raise StandaloneTextplusError(f"{label} must be a JSON object")
    return resolved, value


def _sha256_bytes(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def _source_cue_id(value: object) -> str:
    digits = "".join(character for character in str(value or "") if character.isdigit())
    return f"sub_{int(digits):03d}" if digits and int(digits) > 0 else ""


def _source_evidence(event: Mapping[str, object]) -> dict[str, object] | None:
    raw = event.get("raw") if isinstance(event.get("raw"), Mapping) else event
    observed_values = raw.get("observed_texts")
    if not isinstance(observed_values, list):
        return None
    observed = [canonical.norm_text(value) for value in observed_values if canonical.norm_text(value)]
    semantic = [canonical.normalize_semantic_caption_text(value) for value in observed]
    if len(semantic) < 2 or not semantic[0] or len(set(semantic)) != 1:
        return None
    selected = canonical.norm_text(raw.get("observed_text"))
    if canonical.normalize_semantic_caption_text(selected) != semantic[0]:
        return None
    confidence = raw.get("confidence") if isinstance(raw.get("confidence"), Mapping) else {}
    return {
        "event_id": str(raw.get("event_id") or event.get("id") or ""),
        "cue_id": _source_cue_id(raw.get("cue_id") or event.get("cue_id")),
        "observed_text": selected,
        "observed_texts": observed,
        "start": event.get("start"),
        "end": event.get("end"),
        "confidence": dict(confidence),
    }


def _event_proposal(
    event: Mapping[str, object],
    cues: Sequence[Mapping[str, object]],
    cue_index: int,
) -> dict[str, object] | None:
    evidence = _source_evidence(event)
    if evidence is None:
        return None
    observed = str(evidence["observed_text"])
    observed_semantic = canonical.normalize_semantic_caption_text(observed)
    transcript = canonical.norm_text(cues[cue_index].get("text"))
    transcript_semantic = canonical.normalize_semantic_caption_text(transcript)

    if observed_semantic == transcript_semantic:
        text = observed if observed.casefold() == transcript.casefold() else transcript
        return {
            "start": cue_index,
            "end": cue_index,
            "text": text,
            "decision": "source_exact",
            "evidence": evidence,
        }

    # A source composite is one visible token backed by adjacent semantic cues.
    if not any(character.isspace() for character in observed) or len(evidence["observed_texts"]) >= 4:
        combined = transcript_semantic
        for start in range(cue_index - 1, -1, -1):
            combined = canonical.normalize_semantic_caption_text(cues[start].get("text")) + combined
            if combined == observed_semantic:
                return {
                    "start": start,
                    "end": cue_index,
                    "text": observed,
                    "decision": "source_composite",
                    "evidence": evidence,
                }
            if len(combined) >= len(observed_semantic):
                break

    transcript_words = transcript.split()
    observed_words = observed.split()
    if (
        len(transcript_words) == len(observed_words) == 1
        and transcript_semantic.isalpha()
        and observed_semantic.isalpha()
        and SequenceMatcher(None, transcript_semantic, observed_semantic).ratio() >= 0.70
    ):
        return {
            "start": cue_index,
            "end": cue_index,
            "text": observed,
            "decision": "source_corrected",
            "evidence": evidence,
        }
    return None


def validate_caption_authority(
    cues: Sequence[Mapping[str, object]], source_ids: Sequence[str]
) -> dict[str, object]:
    expected = list(source_ids)
    position = {cue_id: index for index, cue_id in enumerate(expected)}
    if not expected or len(position) != len(expected) or any(not cue_id for cue_id in expected):
        raise StandaloneTextplusError("generic caption source IDs are empty or duplicated")
    flattened: list[str] = []
    authority_ids: list[str] = []
    for cue in cues:
        cue_id = str(cue.get("id") or "")
        coverage = cue.get("source_cue_ids")
        text = canonical.norm_text(cue.get("text"))
        if not cue_id or not text or not isinstance(coverage, list) or not coverage:
            raise StandaloneTextplusError("caption authority cue is malformed")
        covered = [str(value) for value in coverage]
        if any(value not in position for value in covered):
            raise StandaloneTextplusError("caption authority references an unknown source cue")
        reconciliation = cue.get("reconciliation")
        if not isinstance(reconciliation, Mapping):
            raise StandaloneTextplusError("caption authority reconciliation is missing")
        decision = str(reconciliation.get("decision") or "")
        if decision not in {"transcript_fallback", "source_exact", "source_corrected", "source_composite"}:
            raise StandaloneTextplusError("caption authority reconciliation decision is unsupported")
        evidence = reconciliation.get("evidence")
        if decision != "transcript_fallback" and (not isinstance(evidence, list) or not evidence):
            raise StandaloneTextplusError("caption authority semantic correction has no source evidence")
        if decision == "source_composite" and len(covered) < 2:
            raise StandaloneTextplusError("caption authority composite does not cover multiple source cues")
        if decision != "source_composite" and len(covered) != 1:
            raise StandaloneTextplusError("caption authority non-composite covers multiple source cues")
        if decision in {"source_exact", "source_corrected", "source_composite"}:
            observed = [row for row in evidence if isinstance(row, Mapping) and canonical.normalize_semantic_caption_text(row.get("observed_text")) == canonical.normalize_semantic_caption_text(text)]
            if not observed:
                raise StandaloneTextplusError("caption authority text is not supported by its source evidence")
        indexes = [position[value] for value in covered]
        if indexes != list(range(indexes[0], indexes[0] + len(indexes))):
            raise StandaloneTextplusError("caption authority many-to-one coverage is not adjacent")
        authority_ids.append(cue_id)
        flattened.extend(covered)
    if len(set(authority_ids)) != len(authority_ids):
        raise StandaloneTextplusError("caption authority IDs are duplicated")
    if flattened != expected:
        raise StandaloneTextplusError("caption authority source coverage is duplicated, dropped, or reordered")
    return {
        "source_cue_count": len(expected),
        "authority_cue_count": len(cues),
        "source_coverage_count": len(flattened),
        "source_coverage_exact": True,
    }


def derive_caption_authority(
    raw_cues: Sequence[Mapping[str, object]],
    style_data: Mapping[str, object],
    fps: float,
) -> tuple[list[dict[str, object]], dict[str, object]]:
    source_ids = [str(cue.get("id") or "") for cue in raw_cues]
    by_id = {cue_id: index for index, cue_id in enumerate(source_ids)}
    proposals: dict[int, list[dict[str, object]]] = {}
    for event in canonical.extract_caption_style_events(dict(style_data), fps=fps):
        cue_id = _source_cue_id(event.get("cue_id"))
        if cue_id not in by_id:
            continue
        proposal = _event_proposal(event, raw_cues, by_id[cue_id])
        if proposal is not None:
            proposals.setdefault(int(proposal["start"]), []).append(proposal)

    authority: list[dict[str, object]] = []
    cursor = 0
    while cursor < len(raw_cues):
        candidates = proposals.get(cursor, [])
        distinct = {
            (int(row["end"]), str(row["text"]), str(row["decision"]))
            for row in candidates
        }
        selected = candidates[0] if len(distinct) == 1 else None
        end = int(selected["end"]) if selected is not None else cursor
        covered = source_ids[cursor : end + 1]
        first = raw_cues[cursor]
        last = raw_cues[end]
        cue = dict(first)
        cue.update({
            "id": covered[0],
            "index": len(authority) + 1,
            "text": str(selected["text"]) if selected is not None else canonical.norm_text(first.get("text")),
            "start": first.get("start"),
            "end": last.get("end"),
            "start_frame": first.get("start_frame"),
            "end_frame": last.get("end_frame"),
            "source_cue_ids": covered,
            "reconciliation": {
                "decision": str(selected["decision"]) if selected is not None else "transcript_fallback",
                "evidence": [selected["evidence"]] if selected is not None else [],
            },
        })
        raw = dict(first.get("raw") or {})
        raw["timeline_start_frame"] = cue["start_frame"]
        raw["timeline_end_frame"] = cue["end_frame"]
        cue["raw"] = raw
        cue["duration"] = round(float(cue["end"]) - float(cue["start"]), 6)
        cue["duration_frames"] = int(cue["end_frame"]) - int(cue["start_frame"])
        authority.append(cue)
        cursor = end + 1

    summary = validate_caption_authority(authority, source_ids)
    decisions: dict[str, int] = {}
    for cue in authority:
        decision = str((cue.get("reconciliation") or {}).get("decision"))
        decisions[decision] = decisions.get(decision, 0) + 1
    return authority, {
        "schema": "video_cloner.caption_authority.v1",
        "schema_version": 1,
        "summary": {**summary, "decision_counts": dict(sorted(decisions.items()))},
        "cues": authority,
    }


def _overlap_pairs(cues: Sequence[Mapping[str, object]]) -> int:
    ordered = sorted(cues, key=lambda cue: (int(cue["start_frame"]), int(cue["end_frame"])))
    return sum(
        1
        for index, left in enumerate(ordered)
        for right in ordered[index + 1 :]
        if int(right["start_frame"]) < int(left["end_frame"])
    )


def _authority_overlap_pairs(cues: Sequence[Mapping[str, object]], lifecycle: Mapping[str, object]) -> int:
    by_layer = {f"caption_layer_{cue['id']}": cue for cue in cues}
    pairs = lifecycle.get("visual_overlap_pairs")
    if not isinstance(pairs, list) or len({tuple(pair) for pair in pairs if isinstance(pair, list)}) != len(pairs):
        raise StandaloneTextplusError("caption lifecycle overlap authority is missing or duplicated")
    for pair in pairs:
        if not isinstance(pair, list) or len(pair) != 2 or pair[0] not in by_layer or pair[1] not in by_layer:
            raise StandaloneTextplusError("caption lifecycle overlap pair references an unknown cue")
        left, right = by_layer[pair[0]], by_layer[pair[1]]
        if int(left["start_frame"]) >= int(right["end_frame"]) or int(right["start_frame"]) >= int(left["end_frame"]):
            raise StandaloneTextplusError("caption lifecycle overlap pair is not present in emitted timing")
    expected = (lifecycle.get("summary") or {}).get("visual_concurrent_overlap_pair_count")
    if expected != len(pairs):
        raise StandaloneTextplusError("caption lifecycle overlap summary does not match its pair authority")
    return len(pairs)


def validate_caption_cues(cues: Sequence[Mapping[str, object]], expected_ids: Sequence[str]) -> dict[str, object]:
    ids = [str(cue.get("id") or "") for cue in cues]
    if ids != list(expected_ids) or len(set(ids)) != len(ids):
        raise StandaloneTextplusError("caption cue IDs/order/cardinality do not match caption authority")

    lane_intervals: dict[int, list[tuple[int, int]]] = {}
    for cue in cues:
        lane = int(cue.get("lane") or 1)
        lane_intervals.setdefault(lane, []).append((int(cue["start_frame"]), int(cue["end_frame"])))
    same_lane_overlaps = 0
    for intervals in lane_intervals.values():
        intervals.sort()
        same_lane_overlaps += sum(current[0] < previous[1] for previous, current in zip(intervals, intervals[1:]))
    if same_lane_overlaps:
        raise StandaloneTextplusError(f"same-lane caption overlaps: {same_lane_overlaps}")

    return {
        "semantic_cue_count": len(cues),
        "overlap_pair_count": _overlap_pairs(cues),
        "same_lane_overlap_count": same_lane_overlaps,
        "lane_usage": {str(lane): len(lane_intervals[lane]) for lane in sorted(lane_intervals)},
    }


def render_visual_compositions(
    compositions: Sequence[Mapping[str, object]], semantic_ids: Sequence[str], fps: float,
    style_data: Mapping[str, object] | None = None,
) -> tuple[list[dict[str, object]], dict[str, object]]:
    """Adapt canonical visual tokens one-for-one into compiler cues."""
    expected = list(semantic_ids)
    expected_set = set(expected)
    composition_ids: set[str] = set()
    token_ids: set[str] = set()
    cues: list[dict[str, object]] = []
    unresolved: list[str] = []
    omitted_segment_echoes: list[str] = []
    events = {
        str(event.get("event_id")): event
        for event in (style_data or {}).get("caption_style_events", [])
        if isinstance(event, Mapping) and event.get("event_id")
    }
    for composition in compositions:
        composition_id = str(composition.get("composition_id") or "")
        window = composition.get("window")
        authority = composition.get("authority")
        tokens = composition.get("tokens")
        if (
            not composition_id or composition_id in composition_ids
            or not isinstance(window, list) or len(window) != 2 or int(window[1]) <= int(window[0])
            or not isinstance(authority, Mapping) or authority.get("kind") not in {"visual_primary", "transcript_fallback", "unresolved"}
            or not isinstance(tokens, list) or not tokens
        ):
            raise StandaloneTextplusError("visual composition authority is malformed")
        composition_ids.add(composition_id)
        if authority["kind"] == "unresolved":
            unresolved.append(composition_id)
        for token in tokens:
            if not isinstance(token, Mapping):
                raise StandaloneTextplusError("visual composition token is malformed")
            token_id = str(token.get("token_id") or "")
            visual_identity = str(token.get("visual_event_identity") or "")
            token_window = token.get("window")
            token_semantic_ids = token.get("semantic_ids")
            text = canonical.norm_text(token.get("text"))
            if (
                not token_id or token_id in token_ids or not visual_identity or not text
                or not isinstance(token_window, list) or len(token_window) != 2
                or int(token_window[1]) <= int(token_window[0])
                or int(token_window[0]) < int(window[0]) or int(token_window[1]) > int(window[1])
                or not isinstance(token_semantic_ids, list)
            ):
                raise StandaloneTextplusError("visual composition token is malformed")
            token_ids.add(token_id)
            source_ids = [str(value) for value in token_semantic_ids]
            if len(source_ids) != len(set(source_ids)):
                raise StandaloneTextplusError("visual composition semantic references are duplicated")
            if any(value not in expected_set for value in source_ids):
                raise StandaloneTextplusError("visual composition semantic reference is unknown")
            start_frame, end_frame = [int(value) for value in token_window]
            # Some accepted OCR tracklets are actually full transcript SEGMENTS
            # attached to a few frames, not observed word-level captions. They
            # have no word identity, repeat the segment verbatim, and must not
            # become independently visible titles.
            reference = token.get("semantic_reference")
            if not source_ids and isinstance(reference, Mapping):
                event = events.get(str(token.get("style_evidence_id") or ""), {})
                observed = [canonical.norm_text(row.get("text")) for row in event.get("observations") or []
                            if isinstance(row, Mapping)]
                phrase = canonical.norm_text(event.get("observed_text"))
                phrase_words = phrase.casefold().split()
                if (len(phrase_words) >= 2 and len(phrase_words) < len(text.split())
                        and phrase_words == text.casefold().split()[:len(phrase_words)]
                        and sum(value.casefold() == phrase.casefold() for value in observed) >= 3):
                    text = phrase
                reference_text = canonical.norm_text(reference.get("cue_text"))
                try:
                    reference_frames = round(
                        (float(reference["cue_end"]) - float(reference["cue_start"])) * fps
                    )
                except (KeyError, TypeError, ValueError):
                    reference_frames = 0
                if (
                    reference.get("label_source") == "transcript_cue"
                    and len(text.split()) >= 3
                    and text.casefold() == reference_text.casefold()
                    and reference_frames >= 2 * (end_frame - start_frame)
                ):
                    omitted_segment_echoes.append(token_id)
                    continue
            cue = {
                "id": token_id,
                "index": len(cues) + 1,
                "text": text,
                "start_frame": start_frame,
                "end_frame": end_frame,
                "start": start_frame / fps,
                "end": end_frame / fps,
                "duration": (end_frame - start_frame) / fps,
                "duration_frames": end_frame - start_frame,
                "source_cue_ids": source_ids,
                "semantic_reference_ids": source_ids,
                "visual_composition_id": composition_id,
                "timing_authority": authority["kind"],
                "raw": {"timeline_start_frame": start_frame, "timeline_end_frame": end_frame},
            }
            if token.get("style_evidence_id"):
                cue["style_evidence_id"] = str(token["style_evidence_id"])
            if token.get("style_ref"):
                cue["style_ref"] = str(token["style_ref"])
            if token.get("visual_event_identity"):
                cue["visual_event_identity"] = visual_identity
            if token.get("accepted_motion_authority"):
                cue["accepted_motion_authority"] = dict(token["accepted_motion_authority"])
            if token.get("display_text_authority"):
                cue["display_text_authority"] = token["display_text_authority"]
            if token.get("static_style"):
                cue["static_style"] = dict(token["static_style"])
            cues.append(cue)
    if unresolved:
        raise StandaloneTextplusError("unresolved visual composition authority: " + ",".join(unresolved))
    lane_allocation = canonical.allocate_caption_lanes(cues, base_lane=1)
    reference_ids = [
        semantic_id
        for cue in cues
        for semantic_id in cue.get("semantic_reference_ids") or []
    ]
    return cues, {
        "enabled": True,
        "composition_count": len(composition_ids),
        "render_token_count": len(cues),
        "omitted_segment_echo_ids": omitted_segment_echoes,
        "semantic_reference_occurrence_count": sum(len(cue.get("semantic_reference_ids") or []) for cue in cues),
        "semantic_reference_distinct_count": len({value for cue in cues for value in cue.get("semantic_reference_ids") or []}),
        "semantic_coverage_exact": reference_ids == expected,
        "lane_allocation": lane_allocation,
    }


def _restore_observed_display_states(
    cues: list[dict[str, object]], style_data: Mapping[str, object], fps: float,
) -> tuple[list[dict[str, object]], dict[str, object]]:
    """Use direct source reads for display, not the transcript's casing.

    Semantic IDs remain references. Only repeated, complete readings of the
    same words in the cue's own source region can replace its display text.
    Identical adjacent states from that same region are one editable title.
    """
    from collections import Counter
    import re

    def words(value: object) -> tuple[str, ...]:
        return tuple(re.findall(r"\w+(?:['’]\w+)*", str(value or "").casefold().replace("’", "'")))

    events = {str(e.get("event_id")): e for e in style_data.get("caption_style_events") or []
              if isinstance(e, Mapping) and (e.get("match") or {}).get("reason") == "accepted"}
    changed = []
    for cue in cues:
        event = events.get(str(cue.get("style_evidence_id") or ""))
        if (cue.get("timing_authority") != "visual_primary" or not event
                or cue.get("display_text_authority")):
            continue
        target = words(cue["text"])
        if not target:
            continue
        # Count distinct source frames, not aliases or transcript-derived labels.
        samples = {}
        for row in event.get("observations") or []:
            if not isinstance(row, Mapping) or not isinstance(row.get("timestamp"), (float, int)):
                continue
            # Recovery passes read the original source through reversible
            # image transforms. Admit their complete, case-only agreements,
            # not arbitrary refined children or partial OCR hypotheses.
            recovered = (row.get("observation_provenance") == "accepted_refined"
                         and row.get("source_provenance") in {
                             "height_compressed_recovery", "local_contrast_recovery"}
                         and canonical.norm_text(row.get("text")).casefold()
                             == canonical.norm_text(cue["text"]).casefold())
            if row.get("observation_provenance") != "accepted_direct" and not recovered:
                continue
            frame = round(float(row["timestamp"]) * fps)
            if not int(cue["start_frame"]) <= frame < int(cue["end_frame"]):
                continue
            observed = canonical.norm_text(row.get("text"))
            if words(observed) == target:
                samples[row.get("frame_index", row["timestamp"])] = observed
        votes = Counter(samples.values())
        if not votes:
            # OCR may repeatedly see only part of an animated word. Infer
            # its capitalization from consistent direct letter case, but keep
            # the transcript spelling/punctuation explicitly unverified.
            if len(target) == 1 and not cue.get("accepted_motion_authority"):
                reads = {round(float(row["timestamp"])*fps): canonical.norm_text(row.get("text"))
                         for row in event.get("observations") or [] if isinstance(row, Mapping)
                         and row.get("observation_provenance") == "accepted_direct"
                         and isinstance(row.get("timestamp"), (int,float))
                         and int(cue["start_frame"]) <= round(float(row["timestamp"])*fps) < int(cue["end_frame"])}
                support = [text for text in reads.values() if visual_text_supports_label(text,cue["text"])]
                upper_count = sum(text.isupper() for text in support)
                if (len(support) >= 3 and len(support)*2 >= len(reads)
                        and upper_count*3 >= 2*len(support) and cue["text"] != str(cue["text"]).upper()):
                    before = cue["text"]
                    cue["text"] = str(before).upper()
                    changed.append({"id":cue["id"],"before":before,"after":cue["text"],
                                    "source_read_count":upper_count,"basis":"partial_direct_ocr_uppercase",
                                    "spelling_and_punctuation":"unverified_transcript_fallback"})
            continue
        observed, count = votes.most_common(1)[0]
        if count >= 2 and count * 2 > len(samples) and observed != cue["text"]:
            changed.append({"id": cue["id"], "before": cue["text"], "after": observed,
                            "source_read_count": count})
            cue["text"] = observed

    # Never collapse separate OCR regions, even if they show the same words.
    # Co-visible repeated words are legitimate composition elements.
    states = {}
    kept = []
    merged = []
    for cue in sorted(cues, key=lambda c: (int(c["start_frame"]), int(c["end_frame"]), str(c["id"]))):
        identity = cue.get("visual_event_identity")
        evidence = cue.get("style_evidence_id")
        if (cue.get("timing_authority") != "visual_primary" or not identity or not evidence
                or cue.get("accepted_motion_authority") or cue.get("display_text_authority")):
            kept.append(cue)
            continue
        key = (identity, evidence, cue["text"], tuple(cue.get("semantic_reference_ids") or []),
               cue.get("visual_composition_id"))
        previous = states.get(key)
        if (previous is not None and int(cue["start_frame"]) <= int(previous["end_frame"])
                and previous.get("static_style") == cue.get("static_style")):
            end = max(int(previous["end_frame"]), int(cue["end_frame"]))
            previous["end_frame"] = end
            previous["end"] = end / fps
            previous["duration_frames"] = end - int(previous["start_frame"])
            previous["duration"] = previous["duration_frames"] / fps
            previous["raw"] = {**(previous.get("raw") or {}), "timeline_end_frame": end}
            if cue.get("source_observed_phrase_state"):
                previous["source_observed_phrase_state"] = True
            previous["animation_application_skip_reason"] = "source_phrase_state_changed"
            merged.append({"kept": previous["id"], "merged": cue["id"]})
            continue
        states[key] = cue
        kept.append(cue)
    # A continuous, repeatedly read source phrase may outlive the projected
    # transcript word. Extend only through actual matching observations in
    # that very region, never across a different text state or a new tracklet.
    extended = []
    for cue in kept:
        event = events.get(str(cue.get("style_evidence_id") or ""))
        if (cue.get("timing_authority") != "visual_primary" or not event
                or cue.get("accepted_motion_authority") or cue.get("display_text_authority")
                or not cue.get("source_observed_phrase_state")):
            continue
        target = words(cue["text"])
        start, end = int(cue["start_frame"]), int(cue["end_frame"])
        reads = sorted((round(float(row["timestamp"]) * fps), words(row.get("text")))
                       for row in event.get("observations") or []
                       if isinstance(row, Mapping) and row.get("observation_provenance") == "accepted_direct"
                       and isinstance(row.get("timestamp"), (float, int)))
        if not any(start <= frame < end and text == target for frame, text in reads):
            continue
        later = []
        for frame, text in reads:
            if frame < end:
                continue
            if text != target:
                break
            later.append(frame)
        if len(set(later)) < 2:
            continue
        new_end = min(round(float(event["end"]) * fps), max(later) + 1)
        if new_end <= end or any(other is not cue
                and other.get("visual_event_identity") == cue.get("visual_event_identity")
                and int(other["start_frame"]) < new_end and int(other["end_frame"]) > end
                for other in kept):
            continue
        cue.update(end_frame=new_end, end=new_end / fps, duration_frames=new_end - start,
                   duration=(new_end - start) / fps,
                   raw={**(cue.get("raw") or {}), "timeline_end_frame": new_end},
                   animation_application_skip_reason="source_visibility_window_changed")
        extended.append({"id": cue["id"], "before": end, "after": new_end})
    kept.sort(key=lambda c: (int(c["start_frame"]), int(c["end_frame"]), str(c["id"])))
    return kept, {"source_display_text_changes": changed, "merged_identical_visual_states": merged,
                  "source_phrase_windows_extended": extended}


def _prefer_source_visible_phrases(
    cues: list[dict[str, object]], style_data: Mapping[str, object], fps: float,
) -> tuple[list[dict[str, object]], list[str]]:
    """Use an actually observed full-screen phrase over transcript-only words.

    Only a direct OCR phrase with repeated exact source observations can own
    the display. Source-backed independent words/compositions are never
    replaced. A tracklet's OCR text switch is an exit, not persistence.
    """
    import re

    def words(value: object) -> list[str]:
        return re.findall(r"\w+(?:['’]\w+)*", str(value or "").casefold())

    observations: dict[str, list[tuple[float, str]]] = {}
    for group in style_data.get("caption_groups", []):
        if not isinstance(group, Mapping):
            continue
        try:
            timestamp = float(group["timestamp"])
        except (KeyError, ValueError, TypeError):
            continue
        for identity in group.get("tracklet_ids") or []:
            observations.setdefault(str(identity), []).append((timestamp, str(group.get("text") or "")))
    for rows in observations.values():
        rows.sort()

    remaining = list(cues)
    promoted: list[str] = []
    for phrase in list(cues):
        if (phrase.get("timing_authority") != "visual_primary"
                or phrase.get("semantic_reference_ids") or phrase.get("source_cue_ids")
                or not phrase.get("style_evidence_id")):
            continue
        target = words(phrase.get("text"))
        if len(target) < 2:
            continue
        identity = str(phrase.get("visual_event_identity") or "")
        samples = observations.get(identity, [])
        # Require >=3 independent source-frame detections of the COMPLETE
        # phrase. Partial OCR and transcript-cue aliases do not count.
        positive = [(t, text) for t, text in samples if words(text) == target]
        if len(positive) < 3:
            continue
        first, last = positive[0][0], positive[-1][0]
        if last - first < 0.15:
            continue
        # First directly observed replacement text, if any, bounds exit.
        changes = [t for t, text in samples if t > last and words(text) != target]
        observed_end = min(changes) if changes else last + 0.1
        first_frame = max(int(phrase["start_frame"]), int(round(first * fps)))
        last_frame = min(int(phrase["end_frame"]), max(first_frame + 1, int(round(observed_end * fps))))
        if last_frame <= first_frame:
            continue

        # Only consume the exact ordered transcript-only word sequence. If
        # even one word has its own source identity, keep that composition.
        near = sorted((cue for cue in remaining if cue is not phrase
                       and cue.get("timing_authority") == "transcript_fallback"
                       and len(cue.get("semantic_reference_ids") or cue.get("source_cue_ids") or []) == 1
                       and first_frame - 3 <= int(cue["start_frame"]) < last_frame
                       and int(cue["end_frame"]) <= last_frame + 3
                       and len(words(cue.get("text"))) == 1),
                      key=lambda row: (int(row["start_frame"]), int(row["end_frame"])))
        matches: list[dict[str, object]] = []
        for word_cue in near:
            if len(matches) == len(target):
                break
            if words(word_cue.get("text"))[0] == target[len(matches)]:
                if not matches and abs(int(word_cue["start_frame"]) - first_frame) > 4:
                    continue
                matches.append(word_cue)
            elif matches:
                break
        if len(matches) != len(target):
            continue
        ids = [str((cue.get("semantic_reference_ids") or cue.get("source_cue_ids"))[0]) for cue in matches]
        # The matched transcript IDs must not already be owned by independent
        # source-backed objects elsewhere in the same visual composition.
        if any(any(i in (other.get("semantic_reference_ids") or [])
                   for other in remaining if other is not phrase and other not in matches)
               for i in ids):
            continue
        phrase["start_frame"], phrase["end_frame"] = first_frame, last_frame
        phrase["start"], phrase["end"] = first_frame / fps, last_frame / fps
        phrase["duration_frames"] = last_frame - first_frame
        phrase["duration"] = (last_frame - first_frame) / fps
        phrase["raw"] = {"timeline_start_frame": first_frame, "timeline_end_frame": last_frame}
        phrase["semantic_reference_ids"] = ids
        phrase["source_cue_ids"] = list(ids)
        for word_cue in matches:
            remaining.remove(word_cue)
        promoted.append(str(phrase["id"]))
    return remaining, promoted


def _project_observed_phrase_states(
    cues: list[dict[str, object]],
    style_data: Mapping[str, object],
    generic: Mapping[str, object],
    fps: float,
) -> tuple[list[dict[str, object]], list[str]]:
    """Use repeated source OCR text states, not a word's transcript length.

    A tracked visual region can change from 'listen' to 'listen to'. Only
    promote the longer state when independent frames show it and its words
    match consecutive transcript semantics. Keep independently styled visual
    regions separate.
    """
    import re

    def words(value: object) -> list[str]:
        return re.findall(r"\w+(?:['’]\w+)*", str(value or "").casefold())

    transcript = [row for row in generic.get("subtitle_clips", []) if isinstance(row, Mapping)]
    transcript_ids = [str(row.get("subtitle_id") or "") for row in transcript]
    transcript_words = [words(row.get("text")) for row in transcript]
    positions = {value: i for i, value in enumerate(transcript_ids)}
    events = {
        str(row.get("visual_event_identity") or ""): row
        for row in style_data.get("caption_style_events", [])
        if isinstance(row, Mapping) and row.get("visual_event_identity")
    }
    # Reconciliation may keep a short, literal OCR word and discard a
    # simultaneous alias that later becomes a source-visible phrase. Its
    # observations remain valid evidence for the same semantic cue.
    events_by_cue: dict[str, list[Mapping[str, object]]] = {}
    for row in events.values():
        if (row.get("match") or {}).get("reason") == "accepted":
            events_by_cue.setdefault(_source_cue_id(row.get("cue_id")), []).append(row)
    groups: dict[str, list[tuple[float, list[str]]]] = {}
    for group in style_data.get("caption_groups", []):
        if not isinstance(group, Mapping) or group.get("observation_provenance") == ["transcript_only"]:
            continue
        try:
            moment = float(group["timestamp"])
        except (ValueError, TypeError, KeyError):
            continue
        for identity in group.get("tracklet_ids") or []:
            groups.setdefault(str(identity), []).append((moment, words(group.get("text"))))

    output = list(cues)
    promoted: list[str] = []
    for cue in list(cues):
        if (cue.get("timing_authority") != "visual_primary"
                or cue.get("semantic_reference_ids") or not cue.get("style_evidence_id")
                or cue.get("accepted_motion_authority")):
            continue
        identity = str(cue.get("visual_event_identity") or "")
        event = events.get(identity)
        phrase = words(cue.get("text"))
        if (not isinstance(event, Mapping) or (event.get("match") or {}).get("reason") != "accepted"
                or not 2 <= len(phrase) <= 6
                or (event.get("animation") or {}).get("detected")):
            continue
        observations = sorted(float(row["timestamp"]) for row in event.get("observations") or []
                              if isinstance(row, Mapping) and isinstance(row.get("timestamp"), (int, float))
                              and row.get("tracklet_id") == identity and words(row.get("text")) == phrase
                              and (row.get("composition") or {}).get("tracklet_ids") == [identity])
        if len(observations) < 3 or observations[-1] - observations[0] < 0.15:
            continue
        state_start = max(int(cue["start_frame"]), round(observations[0] * fps))
        state_end = min(int(cue["end_frame"]), round(min(float(event["end"]), observations[-1] + 0.1) * fps))
        if state_end - state_start < 2:
            continue
        matches = []
        for start in range(len(transcript) - len(phrase) + 1):
            if transcript_words[start:start + len(phrase)] != [[word] for word in phrase]:
                continue
            rows = transcript[start:start + len(phrase)]
            if (not 0 <= state_start - int(rows[0]["timeline_start_frame"]) <= round(2 * fps)
                    or int(rows[-1]["timeline_start_frame"]) >= state_end):
                continue
            ids = transcript_ids[start:start + len(phrase)]
            owners = [next((other for other in output if other is not cue
                            and value in (other.get("semantic_reference_ids") or other.get("source_cue_ids") or [])
                            and words(other.get("text")) == [word]), None)
                      for value, word in zip(ids, phrase)]
            if all(owners):
                matches.append((abs(state_start - int(rows[0]["timeline_start_frame"])), ids, owners))
        if not matches:
            continue
        _, ids, owners = min(matches, key=lambda row: row[0])
        cue.update(text=canonical.norm_text(event.get("observed_text")), start_frame=state_start,
                   end_frame=state_end, start=state_start / fps, end=state_end / fps,
                   duration_frames=state_end - state_start, duration=(state_end - state_start) / fps,
                   semantic_reference_ids=list(ids), source_cue_ids=list(ids),
                   raw={"timeline_start_frame": state_start, "timeline_end_frame": state_end},
                   animation_application_skip_reason="source_phrase_state_changed",
                   source_observed_phrase_state=True)
        for owner in owners:
            if (owner.get("timing_authority") == "transcript_fallback"
                    and len(owner.get("source_cue_ids") or []) == 1
                    and not owner.get("visual_event_identity") and not owner.get("style_evidence_id")
                    and int(owner["start_frame"]) < state_start
                    and 0 <= state_start - int(owner["end_frame"]) <= 1
                    and not any(
                        other is not event and (other.get("match") or {}).get("reason") == "accepted"
                        and any(isinstance(sample, Mapping)
                                and sample.get("tracklet_id") == other.get("visual_event_identity")
                                and isinstance(sample.get("timestamp"), (int, float))
                                and float(owner["start"]) <= sample["timestamp"] < state_start / fps
                                and words(sample.get("text")) == words(owner.get("text"))
                                for sample in other.get("observations") or [])
                        for other in events.values())):
                output.remove(owner)
                continue
            if int(owner["start_frame"]) >= state_end or int(owner["end_frame"]) <= state_start:
                continue
            if (owner.get("timing_authority") == "transcript_fallback"
                    or (owner.get("timing_authority") == "visual_primary"
                        and int(owner["start_frame"]) < state_start
                        and int(owner["end_frame"]) <= state_start + 2
                        and not owner.get("accepted_motion_authority"))):
                if int(owner["start_frame"]) >= state_start or state_start - int(owner["start_frame"]) < 2:
                    output.remove(owner)
                else:
                    owner["end_frame"] = state_start
                    owner["end"] = state_start / fps
                    owner["duration_frames"] = state_start - int(owner["start_frame"])
                    owner["duration"] = owner["duration_frames"] / fps
                    owner["raw"] = {**(owner.get("raw") or {}), "timeline_end_frame": state_start}
        promoted.append(str(cue["id"]))

    # Some visual tokens inherit several adjacent semantic IDs while displaying
    # only one word. A later source tracklet may repeatedly show the entire
    # phrase. Prefer its direct OCR text and geometry to a split editable title,
    # without merging independent word styles or extending source visibility.
    for cue in list(cues):
        ids = [str(value) for value in cue.get("semantic_reference_ids") or []]
        if (cue.get("timing_authority") != "visual_primary"
                or not 2 <= len(ids) <= 6
                or cue.get("accepted_motion_authority")
                or cue.get("source_observed_phrase_state")):
            continue
        identity = str(cue.get("visual_event_identity") or "")
        event = events.get(identity)
        if not isinstance(event, Mapping) or (event.get("match") or {}).get("reason") != "accepted":
            continue
        positions_for_ids = [positions.get(value) for value in ids]
        if (any(index is None for index in positions_for_ids)
                or positions_for_ids != list(range(positions_for_ids[0], positions_for_ids[0] + len(ids)))):
            continue
        expected_words = [transcript_words[index] for index in positions_for_ids]
        if any(len(value) != 1 for value in expected_words):
            continue
        phrase = [value[0] for value in expected_words]
        if words(cue.get("text")) == phrase:
            continue
        # Reconciliation may have discarded a later alias with the complete
        # phrase. Its source observations remain evidence, but its original
        # token was NOT retained as another editable title.
        alternatives = [event] + [other for other in events_by_cue.get(ids[-1], [])
                                  if other is not event and other.get("visual_event_identity") != identity]
        for source_event in alternatives:
            source_identity = str(source_event.get("visual_event_identity") or "")
            if (not source_identity or words(source_event.get("observed_text")) != phrase
                    or (source_event.get("animation") or {}).get("detected")):
                continue
            observed = sorted(float(row["timestamp"]) for row in source_event.get("observations") or []
                              if isinstance(row, Mapping) and isinstance(row.get("timestamp"), (int, float))
                              and row.get("tracklet_id") == source_identity
                              and words(row.get("text")) == phrase
                              and (row.get("composition") or {}).get("tracklet_ids") == [source_identity])
            if len(observed) < 3 or observed[-1] - observed[0] < 0.15:
                continue
            state_start = max(int(cue["start_frame"]), round(observed[0] * fps))
            state_end = min(int(cue["end_frame"]),
                            round(min(float(source_event["end"]), observed[-1] + 0.1) * fps))
            if state_end - state_start < 2:
                continue
            # A different source-backed visual title occupying this word interval
            # is independent authority, even when it shares the transcript IDs.
            if any(other is not cue and set(other.get("semantic_reference_ids") or []) & set(ids)
                   and int(other["start_frame"]) < state_end
                   and int(other["end_frame"]) > state_start
                   for other in output):
                continue
            cue.update(text=canonical.norm_text(source_event.get("observed_text")),
                       start_frame=state_start, end_frame=state_end,
                       start=state_start / fps, end=state_end / fps,
                       duration_frames=state_end - state_start,
                       duration=(state_end - state_start) / fps,
                       visual_event_identity=source_identity,
                       style_evidence_id=str(source_event.get("event_id")),
                       raw={**(cue.get("raw") or {}), "timeline_start_frame": state_start,
                            "timeline_end_frame": state_end},
                       animation_application_skip_reason="source_phrase_state_changed",
                       source_observed_phrase_state=True)
            promoted.append(str(cue["id"]))
            break

    for cue in list(cues):
        if (cue.get("timing_authority") != "visual_primary"
                or cue.get("accepted_motion_authority")
                or not cue.get("style_evidence_id")
                or len(cue.get("semantic_reference_ids") or []) != 1):
            continue
        identity = str(cue.get("visual_event_identity") or "")
        event = events.get(identity)
        if (not isinstance(event, Mapping)
                or (event.get("match") or {}).get("reason") != "accepted"):
            continue
        # A confirmed scale-pop is a distinct animated object, not a safe
        # static phrase state to replace with another text geometry.
        motion = event.get("animation") if isinstance(event.get("animation"), Mapping) else {}
        if motion.get("detected") and motion.get("type") == "scale_pop":
            continue
        cue_text = words(cue.get("text"))
        if len(cue_text) != 1:
            continue
        own_id = str(cue["semantic_reference_ids"][0])
        if own_id not in positions:
            continue
        # A single source word can visibly persist across two adjacent spoken words.
        if positions[own_id] > 0:
            previous_id = transcript_ids[positions[own_id] - 1]
            previous = next((other for other in output if other is not cue
                             and previous_id in (other.get("semantic_reference_ids") or [])
                             and len(other.get("semantic_reference_ids") or []) == 1), None)
            if previous and previous.get("timing_authority") == "visual_primary":
                joined = (canonical.normalize_semantic_caption_text(previous["text"])
                          + canonical.normalize_semantic_caption_text(cue["text"]))
                previous_event = events.get(str(previous.get("visual_event_identity") or ""))
                for candidate in sorted(set(event.get("observed_texts") or [])):
                    if canonical.normalize_semantic_caption_text(candidate) != joined:
                        continue
                    positives = sorted(float(row["timestamp"]) for row in event.get("observations") or []
                                       if isinstance(row, Mapping) and row.get("text") == candidate
                                       and row.get("tracklet_id") == identity
                                       and isinstance(row.get("timestamp"), (int, float)))
                    if len(positives) < 3 or positives[-1] - positives[0] < 0.15:
                        continue
                    state_start = max(int(cue["start_frame"]), round(positives[0] * fps))
                    state_end = min(int(cue["end_frame"]), round(float(event["end"]) * fps))
                    if (state_end - state_start < 2
                            or not previous_event
                            or not any(isinstance(row, Mapping)
                                       and canonical.normalize_semantic_caption_text(row.get("text")) == joined
                                       and isinstance(row.get("timestamp"), (int, float))
                                       and 0 <= state_start / fps - float(row["timestamp"]) <= 3 / fps
                                       for row in previous_event.get("observations") or [])
                            or not int(previous["start_frame"]) < state_start
                            or int(previous["end_frame"]) > state_start + 1
                            or any(other is not previous and other is not cue
                                   and previous_id in (other.get("semantic_reference_ids") or [])
                                   and int(other["start_frame"]) < state_end
                                   and int(other["end_frame"]) > state_start
                                   for other in output)):
                        continue
                    if int(previous["end_frame"]) > state_start:
                        previous["end_frame"] = state_start
                        previous["end"] = state_start / fps
                        previous["duration_frames"] = state_start - int(previous["start_frame"])
                        previous["duration"] = previous["duration_frames"] / fps
                        previous["raw"] = {**(previous.get("raw") or {}), "timeline_end_frame": state_start}
                    cue.update(text=candidate, start_frame=state_start, end_frame=state_end,
                               start=state_start / fps, end=state_end / fps,
                               duration_frames=state_end - state_start,
                               duration=(state_end - state_start) / fps,
                               semantic_reference_ids=[previous_id, own_id],
                               source_cue_ids=[previous_id, own_id],
                               raw={"timeline_start_frame": state_start, "timeline_end_frame": state_end},
                               animation_application_skip_reason="source_phrase_state_changed",
                               source_observed_phrase_state=True)
                    promoted.append(str(cue["id"]))
                    break
                if str(cue["id"]) in promoted:
                    continue
        choice = None
        # Prefer this tracklet; a discarded OCR alias is eligible only when
        # its own frames prove the longer source state for the same word.
        candidates = [event] + [
            other for other in events_by_cue.get(own_id, [])
            if other is not event
            and float(other.get("start") or -1) < float(cue["end"])
            and float(other.get("end") or -1) > float(cue["start"])
            and not ((other.get("animation") or {}).get("detected")
                     and (other.get("animation") or {}).get("type") == "scale_pop")
        ]
        for source_event in candidates:
            source_identity = str(source_event.get("visual_event_identity") or "")
            for candidate in sorted(
                {str(value) for value in source_event.get("observed_texts") or []},
                key=lambda value: (-len(words(value)), value),
            ):
                phrase = words(candidate)
                if not (2 <= len(phrase) <= 6 and cue_text[0] in phrase):
                    continue
                owner_index = phrase.index(cue_text[0])
                start_index = positions[own_id] - owner_index
                if start_index < 0 or start_index + len(phrase) > len(transcript):
                    continue
                selected = transcript[start_index:start_index + len(phrase)]
                ids = transcript_ids[start_index:start_index + len(phrase)]
                if any(len(entry) != 1 or entry[0] != expected
                       for entry, expected in zip(transcript_words[start_index:start_index + len(phrase)], phrase)):
                    continue
                # No source-backed word in the phrase can already occupy the
                # proposed state; those words may be independently styled.
                observations = sorted(moment for moment, observed in groups.get(source_identity, [])
                                      if observed[:len(phrase)] == phrase)
                if len(observations) < 3 or observations[-1] - observations[0] < 0.15:
                    continue
                state_start = max(int(cue["start_frame"]), round(observations[0] * fps))
                state_end = int(cue["end_frame"])
                if state_end - state_start < 2:
                    continue
                if any(other is not cue
                       and other.get("timing_authority") == "visual_primary"
                       and any(value in (other.get("semantic_reference_ids") or []) for value in ids)
                       and int(other["start_frame"]) < state_end
                       and int(other["end_frame"]) > state_start
                       for other in output):
                    continue
                fallback = [other for other in output if other is not cue
                            and other.get("timing_authority") == "transcript_fallback"
                            and any(value in (other.get("source_cue_ids") or []) for value in ids)]
                if any(len(other.get("source_cue_ids") or []) != 1 for other in fallback):
                    continue
                choice = (candidate, ids, state_start, fallback, source_event)
                break
            if choice is not None:
                break
        if choice is None:
            continue
        candidate, ids, state_start, fallback, source_event = choice
        old_start = int(cue["start_frame"])
        if state_start - old_start >= max(5, round(0.20 * fps)):
            initial = dict(cue)
            initial["id"] = str(cue["id"]) + "_source_lead"
            initial["end_frame"] = state_start
            initial["end"] = state_start / fps
            initial["duration_frames"] = state_start - old_start
            initial["duration"] = (state_start - old_start) / fps
            initial["raw"] = {**(cue.get("raw") or {}), "timeline_end_frame": state_start}
            initial["animation_application_skip_reason"] = "source_phrase_state_changed"
            output.append(initial)
        cue["animation_application_skip_reason"] = "source_phrase_state_changed"
        if source_event is not event:
            # Bind both style and geometry to the observed phrase tracklet;
            # the original word tracklet is not evidence for its full bbox.
            cue["visual_event_identity"] = str(source_event["visual_event_identity"])
            cue["style_evidence_id"] = str(source_event["event_id"])
        cue["text"] = candidate
        cue["start_frame"] = state_start
        cue["start"] = state_start / fps
        cue["duration_frames"] = int(cue["end_frame"]) - state_start
        cue["duration"] = cue["duration_frames"] / fps
        cue["semantic_reference_ids"] = list(ids)
        cue["source_cue_ids"] = list(ids)
        cue["raw"] = {**(cue.get("raw") or {}), "timeline_start_frame": state_start}
        for word_cue in fallback:
            output.remove(word_cue)
        promoted.append(str(cue["id"]))
    output.sort(key=lambda cue: (int(cue["start_frame"]), int(cue["end_frame"]), str(cue["id"])))
    return output, promoted

def _apply_observed_phrase_geometry(
    cues: Sequence[dict[str, object]],
    styles: Mapping[int, dict[str, object]],
    style_data: Mapping[str, object],
    promoted_ids: Sequence[str],
) -> int:
    """Place confirmed phrase states using their own OCR boxes, not word boxes.

    Do not infer geometry from combined composition boxes or from transcript
    timing. Other visual titles and unverified phrase states are unchanged.
    """
    from statistics import median

    identities = {str(value) for value in promoted_ids}
    if not identities:
        return 0
    info = style_data.get("video_info") or {}
    width, height = info.get("width"), info.get("height")
    if not (isinstance(width, (int, float)) and width > 0
            and isinstance(height, (int, float)) and height > 0):
        return 0

    event_by_identity = {
        str(event.get("visual_event_identity")): event
        for event in style_data.get("caption_style_events", [])
        if isinstance(event, Mapping) and event.get("visual_event_identity")
    }
    changed = 0
    for cue in cues:
        if str(cue.get("id")) not in identities:
            continue
        identity = str(cue.get("visual_event_identity") or "")
        event = event_by_identity.get(identity)
        style = styles.get(int(cue["index"]))
        if not isinstance(event, Mapping) or not isinstance(style, dict):
            continue
        phrase = canonical.normalize_semantic_caption_text(cue.get("text"))
        boxes: list[list[float]] = []
        times: list[float] = []
        for observation in event.get("observations") or []:
            if not isinstance(observation, Mapping):
                continue
            if canonical.normalize_semantic_caption_text(observation.get("text")) != phrase:
                continue
            if str(observation.get("tracklet_id") or "") != identity:
                continue
            composition = observation.get("composition") or {}
            if (isinstance(composition, Mapping)
                    and composition.get("tracklet_ids") != [identity]):
                continue  # A merged OCR group is not this phrase's own bbox.
            bbox = observation.get("bbox")
            moment = observation.get("timestamp")
            if (not isinstance(bbox, list) or len(bbox) != 4
                    or not all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in bbox)
                    or not isinstance(moment, (int, float))):
                continue
            x1, y1, x2, y2 = map(float, bbox)
            if not (0 <= x1 < x2 <= width and 0 <= y1 < y2 <= height):
                continue
            if not (float(cue["start"]) - 0.20 <= moment <= float(cue["end"]) + 0.20):
                continue
            boxes.append([x1, y1, x2, y2])
            times.append(float(moment))
        if len(boxes) < 3 or max(times) - min(times) < 0.15:
            continue

        x1, y1, x2, y2 = [median(row[i] for row in boxes) for i in range(4)]
        if x2 <= x1 or y2 <= y1:
            continue
        # Basic Title paragraph alignment does not change the position
        # anchor of its FCPXML adjust-transform. OCR provides a glyph bbox;
        # place the title object at its center regardless of text alignment.
        x = (x1 + x2) / 2
        y = (y1 + y2) / 2
        anchor = {"x": round(x / width, 5), "y": round(y / height, 5)}
        bounded_size = min(int(style["font_size_px"]), max(1, round((y2 - y1) * 1.15)))
        current_anchor = style.get("anchor") or {}
        # Reuse already-good placement: avoid visual drift on accepted phrase
        # states just because OCR median differs by a few pixels.
        if (abs(float(current_anchor.get("x", 0.5)) - anchor["x"]) < 0.025
                and abs(float(current_anchor.get("y", 0.5)) - anchor["y"]) < 0.01
                and bounded_size >= int(style["font_size_px"])):
            continue
        placement = dict(style.get("placement") or {})
        placement["normalized_bbox"] = [round(x1 / width, 5), round(y1 / height, 5),
                                        round(x2 / width, 5), round(y2 / height, 5)]
        placement["anchor"] = {**anchor, "coordinate_space": "normalized_frame"}
        style["placement"] = placement
        style["anchor"] = anchor
        # Bounding-box height is direct source evidence; never enlarge the
        # inherited word font to fill it. No global size adjustment.
        size = bounded_size
        if size < int(style["font_size_px"]):
            style["font_size_px"] = size
            style.pop("textplus_size", None)
            _ensure_textplus_size(style, width)
        cue["position_mode"] = "detected_fcpx"
        changed += 1
    return changed



def _center_adjacent_observed_phrase_titles(
    cues: Sequence[Mapping[str, object]],
    styles: Mapping[int, dict[str, object]],
    promoted_ids: Sequence[str],
) -> int:
    """Keep source-neighboring phrase glyphs centered on their OCR bbox.

    The OCR horizontal_align classifies the bbox's location in the frame.
    It does NOT describe the text paragraph alignment expected by Basic Title.
    In a simultaneous multi-title composition, treating it as left/right
    paragraph alignment moves glyphs off their observed bbox into neighbors.
    Preserve OCR geometry and typography; correct only this output adapter.
    """
    promoted = set(promoted_ids)
    adjusted = 0
    for cue in cues:
        if cue.get("id") not in promoted or cue.get("timing_authority") != "visual_primary":
            continue
        style = styles.get(int(cue["index"]))
        if not isinstance(style, dict) or style.get("alignment") not in {"left", "right"}:
            continue
        bbox = (style.get("placement") or {}).get("normalized_bbox")
        if not isinstance(bbox, (list, tuple)) or len(bbox) != 4:
            continue
        if not all(isinstance(x, (int, float)) for x in bbox):
            continue
        if not (0 <= bbox[0] < bbox[2] <= 1 and 0 <= bbox[1] < bbox[3] <= 1):
            continue
        if bbox[2] - bbox[0] < .12:
            continue
        midpoint = (bbox[1] + bbox[3]) / 2
        for other in cues:
            if other is cue or other.get("timing_authority") != "visual_primary":
                continue
            if (other.get("visual_event_identity") == cue.get("visual_event_identity")
                    or int(other["start_frame"]) >= int(cue["end_frame"])
                    or int(other["end_frame"]) <= int(cue["start_frame"])):
                continue
            neighbor_style = styles.get(int(other["index"]))
            other_bbox = ((neighbor_style or {}).get("placement") or {}).get("normalized_bbox")
            if not isinstance(other_bbox, (list, tuple)) or len(other_bbox) != 4:
                continue
            if not all(isinstance(x, (int, float)) for x in other_bbox):
                continue
            neighbor_midpoint = (other_bbox[1] + other_bbox[3]) / 2
            vertical_gap = max(0, other_bbox[1] - bbox[3], bbox[1] - other_bbox[3])
            if abs(midpoint - neighbor_midpoint) > .025 and vertical_gap <= .02:
                # Do not rewrite source detection's horizontal_align field.
                # Only Resolve's paragraph layout is corrected.
                style["alignment"] = "center"
                adjusted += 1
                break
    return adjusted


def _suppress_unanchored_phrase_echoes(
    cues: list[dict[str, object]],
) -> tuple[list[dict[str, object]], list[str], dict[str, dict[str, object]]]:
    """Suppress only unsupported sentence echoes already represented by timed words.

    An unanchored OCR phrase is not an extra title when its constituent words
    already have independent semantic caption authority. Preserve all tokens
    (including legitimate co-visible words) in source analysis; omit only the
    duplicate from the executable caption projection.
    """
    import re

    def words(value: object) -> list[str]:
        return re.findall(r"\w+(?:['’]\w+)*", str(value or "").casefold())

    anchored = sorted(
        (
            cue for cue in cues
            if cue.get("semantic_reference_ids") or cue.get("source_cue_ids")
        ),
        key=lambda cue: (int(cue["start_frame"]), int(cue["end_frame"])),
    )
    omitted: list[str] = []
    style_donors: dict[str, dict[str, object]] = {}
    for cue in cues:
        if cue.get("semantic_reference_ids") or cue.get("source_cue_ids"):
            continue
        phrase = words(cue.get("text"))
        if len(phrase) < 3:
            continue
        begin, end = int(cue["start_frame"]), int(cue["end_frame"])
        matched, cursor = 0, 0
        word_matches: list[dict[str, object]] = []
        for word_cue in anchored:
            if int(word_cue["start_frame"]) >= end + 1:
                break
            if int(word_cue["end_frame"]) < begin:
                continue
            candidate = words(word_cue.get("text"))
            if len(candidate) != 1:
                continue
            try:
                cursor = phrase.index(candidate[0], cursor) + 1
            except ValueError:
                continue
            matched += 1
            word_matches.append(word_cue)
        # A phrase is redundant only when >=80% of its words are already
        # independently executable in source order (at least three matches).
        if matched >= 3 and 5 * matched >= 4 * len(phrase):
            phrase_id = str(cue["id"])
            omitted.append(phrase_id)
            # The deleted phrase may carry real OCR style evidence. Retain it
            # solely as a source of typography for unsupported transcript words;
            # never keep its executable title or change word timings.
            if cue.get("style_evidence_id") and cue.get("visual_event_identity"):
                style_donors[phrase_id] = cue
                for word_cue in word_matches:
                    if (word_cue.get("timing_authority") == "transcript_fallback"
                            and not word_cue.get("style_evidence_id")):
                        word_cue.setdefault("_suppressed_phrase_style_donor", phrase_id)
    removed = set(omitted)
    return [cue for cue in cues if str(cue["id"]) not in removed], omitted, style_donors



def _trim_exclusive_phrase_handoffs(
    cues: list[dict[str, object]], style_data: Mapping[str, object], fps: float,
) -> int:
    """Remove frame-quantization overlap between successive OCR phrase states.

    Require distinct, accepted, overlapping source boxes and *no* source frame
    observing both tracklets together. Genuine simultaneous source captions
    remain unchanged; only an earlier phrase's last frame can be trimmed.
    """
    events = {
        str(row.get("visual_event_identity")): row
        for row in style_data.get("caption_style_events", [])
        if isinstance(row, Mapping) and row.get("visual_event_identity")
        and (row.get("match") or {}).get("reason") == "accepted"
    }
    simultaneous = {
        frozenset(str(i) for i in group.get("tracklet_ids") or [])
        for group in style_data.get("caption_groups", [])
        if isinstance(group, Mapping) and len(group.get("tracklet_ids") or []) > 1
    }
    changed = 0
    for left in cues:
        if (left.get("timing_authority") != "visual_primary"
                or len(str(left.get("text") or "").split()) < 2):
            continue
        left_id = str(left.get("visual_event_identity") or "")
        first = events.get(left_id)
        if not first:
            continue
        box_a = (first.get("placement") or {}).get("normalized_bbox")
        if not isinstance(box_a, list) or len(box_a) != 4:
            continue
        for right in cues:
            if (right is left or right.get("timing_authority") != "visual_primary"
                    or len(str(right.get("text") or "").split()) < 2
                    or not (int(left["start_frame"]) < int(right["start_frame"])
                            < int(left["end_frame"]) <= int(right["start_frame"]) + 1)):
                continue
            right_id = str(right.get("visual_event_identity") or "")
            second = events.get(right_id)
            if (not second or right_id == left_id
                    or any({left_id, right_id}.issubset(group) for group in simultaneous)):
                continue
            box_b = (second.get("placement") or {}).get("normalized_bbox")
            if not isinstance(box_b, list) or len(box_b) != 4:
                continue
            overlap = max(0., min(box_a[2], box_b[2]) - max(box_a[0], box_b[0])) * max(
                0., min(box_a[3], box_b[3]) - max(box_a[1], box_b[1]))
            area_b = max(0., box_b[2] - box_b[0]) * max(0., box_b[3] - box_b[1])
            if not area_b or overlap / area_b < 0.75:
                continue
            left["end_frame"] = int(right["start_frame"])
            left["end"] = left["end_frame"] / fps
            left["duration_frames"] = left["end_frame"] - int(left["start_frame"])
            left["duration"] = left["duration_frames"] / fps
            left["raw"] = {**(left.get("raw") or {}), "timeline_end_frame": left["end_frame"]}
            changed += 1
            break
    return changed


def _group_rapid_transcript_fallbacks(
    cues: list[dict[str, object]], fps: float,
) -> tuple[list[dict[str, object]], int]:
    """Render short, unobserved consecutive speech as a readable static phrase.

    Source-visible captions keep their exact observed windows. Do not invent
    persistence or join across a transcript segment/visual composition.
    """
    min_frames = max(1, round(0.35 * fps))
    target_frames = max(min_frames, round(0.45 * fps))
    max_frames = max(target_frames, round(0.95 * fps))
    visual = [cue for cue in cues if cue.get("timing_authority") == "visual_primary"]

    def transcript_word(cue: Mapping[str, object]) -> tuple[int, int] | None:
        raw = cue.get("raw")
        if (cue.get("timing_authority") != "transcript_fallback"
                or not isinstance(raw, Mapping)
                or not isinstance(raw.get("segment_index"), int)
                or not isinstance(raw.get("word_index"), int)
                or len(cue.get("source_cue_ids") or []) != 1):
            return None
        return int(raw["segment_index"]), int(raw["word_index"])

    def visually_clear(start: int, end: int) -> bool:
        return not any(
            int(cue["start_frame"]) < end and int(cue["end_frame"]) > start
            for cue in visual
        )

    def can_add(group: list[dict[str, object]], next_cue: dict[str, object]) -> bool:
        prior, initial = group[-1], group[0]
        previous_word, next_word = transcript_word(prior), transcript_word(next_cue)
        if (previous_word is None or next_word is None
                or next_word != (previous_word[0], previous_word[1] + 1)
                or int(next_cue["start_frame"]) - int(prior["end_frame"]) not in (0, 1)
                or len(group) >= 4
                or int(next_cue["end_frame"]) - int(initial["start_frame"]) > max_frames
                or len(" ".join(str(c["text"]) for c in [*group, next_cue])) > 28
                or str(prior["text"]).rstrip().endswith((".", "?", "!"))):
            return False
        start, end = int(initial["start_frame"]), int(next_cue["end_frame"])
        return visually_clear(start, end)

    output: list[dict[str, object]] = []
    grouped = 0
    index = 0
    while index < len(cues):
        cue = cues[index]
        duration = int(cue["end_frame"]) - int(cue["start_frame"])
        if transcript_word(cue) is None or duration >= min_frames:
            output.append(cue)
            index += 1
            continue
        group = [cue]
        for next_cue in cues[index + 1:index + 4]:
            if not can_add(group, next_cue):
                break
            group.append(next_cue)
            span = int(group[-1]["end_frame"]) - int(group[0]["start_frame"])
            if span >= target_frames:
                # Keep a short terminal word with its phrase when it fits,
                # instead of leaving another blink immediately afterwards.
                if (index + len(group) < len(cues)
                        and str(cues[index + len(group)]["text"]).rstrip().endswith((".", "?", "!"))
                        and int(cues[index + len(group)]["end_frame"]) - int(cues[index + len(group)]["start_frame"]) < min_frames
                        and can_add(group, cues[index + len(group)])):
                    group.append(cues[index + len(group)])
                break
        if (len(group) < 3 or int(group[-1]["end_frame"]) - int(cue["start_frame"]) < min_frames):
            output.append(cue)
            index += 1
            continue
        # Never change timings of observed visual titles; replace N fallback
        # words by one editable static title spanning their *existing* window.
        merged = dict(group[0])
        merged["text"] = " ".join(str(item["text"]) for item in group)
        merged["end_frame"] = int(group[-1]["end_frame"])
        merged["end"] = merged["end_frame"] / fps
        merged["duration_frames"] = merged["end_frame"] - int(merged["start_frame"])
        merged["duration"] = merged["duration_frames"] / fps
        merged["source_cue_ids"] = [sid for item in group for sid in item["source_cue_ids"]]
        merged["semantic_source_cue_ids"] = list(merged["source_cue_ids"])
        merged["transcript_text"] = merged["text"]
        merged["transcript_window"] = [int(merged["start_frame"]), merged["end_frame"]]
        raw = dict(group[0]["raw"])
        raw["timeline_end_frame"] = merged["end_frame"]
        merged["raw"] = raw
        merged["fallback_phrase_member_ids"] = [str(item["id"]) for item in group]
        donors = {str(item.get("_suppressed_phrase_style_donor") or "") for item in group}
        if len(donors) != 1:
            merged.pop("_suppressed_phrase_style_donor", None)
        output.append(merged)
        grouped += len(group) - 1
        index += len(group)
    return output, grouped


def _source_word_agreement(text: str, observed: str) -> float:
    """How strongly source OCR actually supports this semantic label (not its cue ID)."""
    import re

    target = re.sub(r"[^\w]", "", text.casefold())
    sample = re.sub(r"[^\w]", "", observed.casefold())
    if not target or not sample:
        return 0.0
    if target == sample:
        return 1.0
    if len(target) >= 4 and target in sample:
        return 1.0
    if len(sample) >= 4 and sample in target and len(sample) >= 0.75 * len(target):
        return len(sample) / len(target)
    return SequenceMatcher(None, target, sample).ratio()


def _visual_ownership_decisions(style_data: Mapping[str, object]) -> dict[str, dict[str, object]]:
    """Resolve competing speech associations using independent visual evidence.

    This is a conservative execution disposition, not a deletion of OCR or a
    claim that every remaining visual object is a spoken caption.
    """
    from collections import Counter
    from statistics import median

    def norm(text):
        return canonical.normalize_semantic_caption_text(text)

    rows = []
    for event in style_data.get("caption_style_events") or []:
        if not isinstance(event, Mapping) or not event.get("event_id"):
            continue
        samples = {}
        for o in event.get("observations") or []:
            if not isinstance(o, Mapping) or o.get("observation_provenance") not in {"accepted_direct", "accepted_refined"}:
                continue
            b, frame = o.get("normalized_bbox"), o.get("frame_index")
            if (not isinstance(frame, int) or not isinstance(b, (list, tuple)) or len(b) != 4
                    or not all(isinstance(v, (int, float)) for v in b)
                    or not (0 <= b[0] < b[2] <= 1 and 0 <= b[1] < b[3] <= 1) or not norm(o.get("text"))):
                continue
            samples[frame] = (norm(o["text"]), b)
        if not samples:
            continue
        word, n = Counter(s[0] for s in samples.values()).most_common(1)[0]
        if n * 2 <= len(samples):
            continue
        boxes = {f: b for f, (t, b) in samples.items() if t == word}
        rows.append(dict(id=str(event["event_id"]), cue=_source_cue_id(event.get("cue_id")),
                         expected=norm((event.get("semantic_reference") or {}).get("cue_text") or event.get("text")),
                         word=word, boxes=boxes, start=float(event.get("start") or 0), end=float(event.get("end") or 0),
                         w=median(b[2]-b[0] for b in boxes.values()), h=median(b[3]-b[1] for b in boxes.values())))

    def similar_size(a, b):
        return all(max(a[k], b[k]) <= 1.8 * min(a[k], b[k]) for k in ("w", "h"))

    def separate(a, b, aligned=False):
        count = 0
        for f in a["boxes"].keys() & b["boxes"].keys():
            x, y = a["boxes"][f], b["boxes"][f]
            ix = max(0, min(x[2], y[2])-max(x[0], y[0]))
            iy = max(0, min(x[3], y[3])-max(x[1], y[1]))
            area = min((x[2]-x[0])*(x[3]-x[1]), (y[2]-y[0])*(y[3]-y[1]))
            if ix * iy / area <= .05 and (not aligned or abs((x[1]+x[3]-y[1]-y[3])/2) <= max(a["h"], b["h"])):
                count += 1
        return count

    decisions = {}
    groups = {}
    for row in rows:
        if row["cue"] and row["expected"]:
            groups.setdefault((row["cue"], row["expected"]), []).append(row)
    for (_, expected), group in groups.items():
        exact = [r for r in group if r["word"] == expected and len(r["boxes"]) >= 2]
        for r in group:
            # Repeated, parallel labels with a DIFFERENT stable visual spelling
            # are not additional owners of a separately observed exact word.
            if r["word"] != expected:
                peers = [p for p in group if p is not r and p["word"] == r["word"] and similar_size(r, p)
                         and separate(r, p, aligned=True) >= 2]
                owners = [p for p in exact if separate(r, p) >= 2
                          and any(min(q["boxes"]) < min(p["boxes"]) and max(q["boxes"]) > max(p["boxes"])
                                  for q in [r, *peers])]
                if peers and owners:
                    decisions[r["id"]] = dict(status="likely_graphic_text", reason="parallel_nonmatching_labels_with_exact_owner",
                                              owner_ids=sorted(p["id"] for p in owners),
                                              evidence_ids=sorted({p["id"] for p in peers + owners}))
            else:
                # Identical text can also be scene text: a much smaller object
                # that recurs well outside the speech association, on both sides,
                # while a separate larger display of the word is visible.
                owners = [p for p in exact if p is not r and p["h"] >= 2*r["h"] and p["w"] >= 2*r["w"]
                          and separate(r, p) >= 2]
                recurring = [p for p in rows if not p["cue"] and p["word"] == r["word"]
                             and len(p["boxes"]) >= 2 and similar_size(r, p)
                             and (p["end"] <= r["start"]-1 or p["start"] >= r["end"]+1)]
                if (owners and len(recurring) >= 3 and any(p["end"] <= r["start"]-1 for p in recurring)
                        and any(p["start"] >= r["end"]+1 for p in recurring)):
                    decisions[r["id"]] = dict(status="likely_scene_text", reason="recurring_small_text_outside_speech_with_separate_display",
                                              owner_ids=sorted(p["id"] for p in owners),
                                              evidence_ids=sorted({p["id"] for p in recurring + owners}))
        # Short OCR fragments of a rejected region must not extend another
        # owner's lifetime. Only propagate within the same cue, spelling,
        # nearby time and comparable geometry; preserve unrelated repeats.
        for r in group:
            if r["id"] in decisions or len(r["boxes"]) > 1:
                continue
            for p in group:
                if (p["id"] not in decisions or r["word"] != p["word"] or not similar_size(r, p)
                        or r["start"] > p["end"]+.25 or p["start"] > r["end"]+.25):
                    continue
                if any(abs((a[0]+a[2]-b[0]-b[2])/2) <= max(r["w"],p["w"])
                       and abs((a[1]+a[3]-b[1]-b[3])/2) <= 2*max(r["h"],p["h"])
                       for a in r["boxes"].values() for b in p["boxes"].values()):
                    decisions[r["id"]] = dict(status=decisions[p["id"]]["status"], reason="nearby_fragment_of_noncaption_region", owner_ids=decisions[p["id"]]["owner_ids"],
                                              evidence_ids=[p["id"]])
                    break
    return decisions


def _reconcile_source_visual_instances(
    cues: list[dict[str, object]], style_data: Mapping[str, object], fps: float
) -> tuple[list[dict[str, object]], dict[str, object]]:
    """Keep OCR aliases from becoming simultaneous copies of one spoken caption.

    This is an execution projection: raw visual identities/observations remain intact
    in the source intelligence and no unrelated co-visible semantic IDs are merged.
    """
    events = {
        str(row.get("event_id") or ""): row
        for row in style_data.get("caption_style_events", [])
        if isinstance(row, Mapping) and row.get("event_id")
    }
    if not events:
        return cues, {"removed_alias_ids": [], "trimmed_windows": []}
    evidence: dict[str, tuple[int, float, list[tuple[float, float]]]] = {}
    for cue in cues:
        event = events.get(str(cue.get("style_evidence_id") or ""))
        if not event:
            continue
        observations = event.get("observations")
        if not isinstance(observations, list):
            continue
        samples = [
            (float(o["timestamp"]), _source_word_agreement(str(cue["text"]), str(o.get("text") or "")))
            for o in observations
            if isinstance(o, Mapping) and isinstance(o.get("timestamp"), (int, float))
        ]
        evidence[str(cue["id"])] = (
            sum(score >= 0.80 for _, score in samples),
            max((score for _, score in samples), default=0.0),
            samples,
        )

    # A semantic word may have many OCR aliases, but each source-backed word
    # should be emitted once at a given instant unless distinct same-word
    # instances are proved by their independent source observations.
    by_semantic: dict[tuple[tuple[str, ...], str], list[dict[str, object]]] = {}
    for cue in cues:
        ids = cue.get("semantic_reference_ids") or []
        if ids and cue.get("style_evidence_id") in events:
            by_semantic.setdefault((tuple(str(x) for x in ids), canonical.normalize_semantic_caption_text(cue["text"])), []).append(cue)

    def separately_observed(left: Mapping[str, object], right: Mapping[str, object], word: str) -> bool:
        """Two same-word titles are allowed only with separate same-frame OCR boxes."""
        def positives(event: Mapping[str, object]) -> dict[int, list[float]]:
            found = {}
            for observation in event.get("observations") or []:
                if not isinstance(observation, Mapping):
                    continue
                if _source_word_agreement(word, str(observation.get("text") or "")) < 0.80:
                    continue
                box = observation.get("bbox")
                frame = observation.get("frame_index")
                if (isinstance(frame, int) and isinstance(box, list) and len(box) == 4
                        and all(isinstance(v, (int, float)) for v in box)):
                    found[frame] = [float(v) for v in box]
            return found

        a, b = positives(left), positives(right)
        separate = 0
        for frame in a.keys() & b.keys():
            ax1, ay1, ax2, ay2 = a[frame]
            bx1, by1, bx2, by2 = b[frame]
            ix = max(0.0, min(ax2, bx2) - max(ax1, bx1))
            iy = max(0.0, min(ay2, by2) - max(ay1, by1))
            area = min(max(1.0, (ax2-ax1)*(ay2-ay1)), max(1.0, (bx2-bx1)*(by2-by1)))
            if ix * iy / area <= 0.05:
                separate += 1
        return separate >= 2

    # Multiple OCR boxes with the same word need not be multiple *spoken*
    # captions. A video may contain unrelated UI text saying that word while
    # the spoken caption is part of a different, adjacent source phrase. Only
    # prefer the phrase that is directly observed with its neighboring spoken
    # words; preserve distinct instances when neither context is established.
    import re

    visual_semantics = {
        str(cue.get("visual_event_identity") or ""): {
            int(match.group(1)) for value in cue.get("semantic_reference_ids") or []
            if (match := re.search(r"(\d+)$", str(value)))
        }
        for cue in cues if cue.get("visual_event_identity")
    }
    supported_peers = {
        str(cue.get("visual_event_identity") or "")
        for cue in cues
        if evidence.get(str(cue.get("id")), (0, 0, []))[0] >= 2
    }
    group_neighbors: dict[str, set[int]] = {}
    for group in style_data.get("caption_groups") or []:
        if not isinstance(group, Mapping) or group.get("observation_provenance") == ["transcript_only"]:
            continue
        identifiers = [str(value) for value in group.get("tracklet_ids") or []]
        timestamp = group.get("timestamp")
        if not isinstance(timestamp, (int, float)) or len(identifiers) < 2:
            continue
        frame = round(float(timestamp) * fps)
        for identity in identifiers:
            own = visual_semantics.get(identity, set())
            if not own:
                continue
            if any(
                any(abs(a - b) == 1 for a in own for b in visual_semantics.get(other, set()))
                for other in identifiers if other != identity and other in supported_peers
            ):
                group_neighbors.setdefault(identity, set()).add(frame)

    omitted: set[str] = set()
    context_omitted: set[str] = set()
    for candidates in by_semantic.values():
        candidates.sort(key=lambda c: (int(c["start_frame"]), int(c["end_frame"])))
        clusters: list[list[dict[str, object]]] = []
        boundary = -1
        for cue in candidates:
            if not clusters or int(cue["start_frame"]) > boundary + 1:
                clusters.append([])
                boundary = -1
            clusters[-1].append(cue)
            boundary = max(boundary, int(cue["end_frame"]))
        for cluster in clusters:
            if len(cluster) == 1:
                continue
            ids = [str(cue["id"]) for cue in cluster]
            if any(identifier not in evidence for identifier in ids):
                continue  # Older data without source OCR evidence must not be guessed away.
            # Several tracklets with no recognizable instance and wholly
            # unrelated OCR text must not masquerade as semantic caption words.
            if all(evidence[identifier][1] < 0.50 for identifier in ids):
                omitted.update(ids)
                continue
            # Source phrase membership wins only when confirmed by repeated
            # frames containing another correctly recognized spoken word.
            strongest_context = max(
                len(group_neighbors.get(str(cue.get("visual_event_identity") or ""), set()))
                for cue in cluster
            )
            contextual = strongest_context >= 3 and any(
                evidence[str(cue["id"])][0] >= 2 for cue in cluster
            )
            winner = max(
                cluster,
                key=lambda cue: (
                    (len(group_neighbors.get(str(cue.get("visual_event_identity") or ""), set())) >= 3)
                     if contextual else False,
                    evidence[str(cue["id"])][0],
                    int(cue["end_frame"]) - int(cue["start_frame"]),
                    evidence[str(cue["id"])][1],
                    -int(cue["start_frame"]),
                ),
            )
            winner_id = str(winner["id"])
            for cue in cluster:
                if str(cue["id"]) == winner_id:
                    continue
                if separately_observed(
                    events[str(winner.get("style_evidence_id"))],
                    events[str(cue.get("style_evidence_id"))],
                    str(winner["text"]),
                ):
                    winner_context = len(group_neighbors.get(str(winner.get("visual_event_identity") or ""), set()))
                    other_context = len(group_neighbors.get(str(cue.get("visual_event_identity") or ""), set()))
                    if winner_context < 3 or other_context:
                        continue  # Independent same-word instances may be real.
                    # The winning word is repeatedly grouped with adjacent
                    # spoken words; this separate OCR box is not. It is a
                    # visible source object, but not another spoken caption.
                    context_omitted.add(str(cue["id"]))
                omitted.add(str(cue["id"]))
            # A full-word detection may be followed by adjacent complementary
            # OCR fragments of that same word. Their observed intervals support
            # continuity, but each fragment is not another full caption.
            if evidence[winner_id][0] > 0:
                fragments = [
                    cue for cue in cluster if str(cue["id"]) in omitted
                    and str(cue["id"]) not in context_omitted
                    and evidence[str(cue["id"])][1] >= 0.55
                ]
                if fragments and all(
                    int(cue["start_frame"]) <= int(winner["end_frame"]) + 1
                    or int(winner["start_frame"]) <= int(cue["end_frame"]) + 1
                    for cue in fragments
                ):
                    winner["end_frame"] = max([int(winner["end_frame"])] + [int(c["end_frame"]) for c in fragments])
                    winner["start_frame"] = min([int(winner["start_frame"])] + [int(c["start_frame"]) for c in fragments])
                    winner["start"] = winner["start_frame"] / fps
                    winner["end"] = winner["end_frame"] / fps
                    winner["duration_frames"] = winner["end_frame"] - winner["start_frame"]
                    winner["duration"] = winner["duration_frames"] / fps

    # A missed OCR read can reappear a few frames after a confirmed word,
    # under the same transcript ID but inside a DIFFERENT source text region.
    # Only discard it if source boxes demonstrate that it belongs to that
    # other caption. Strongly observed repeats and independent compositions
    # must survive even when they share a transcript cue ID.
    for candidates in by_semantic.values():
        anchors = [
            cue for cue in candidates
            if str(cue["id"]) not in omitted
            and evidence.get(str(cue["id"]), (0, 0.0, []))[0] >= 2
        ]
        for cue in candidates:
            cid = str(cue["id"])
            event = events.get(str(cue.get("style_evidence_id") or ""))
            observations = event.get("observations") if event else None
            if (cid in omitted or cid not in evidence or evidence[cid][0] != 0
                    or not isinstance(observations, list) or len(observations) != 1):
                continue
            sample = observations[0]
            if not isinstance(sample, Mapping):
                continue
            box, timestamp = sample.get("bbox"), sample.get("timestamp")
            if (not isinstance(timestamp, (int, float)) or not isinstance(box, list)
                    or len(box) != 4 or not all(isinstance(v, (int, float)) for v in box)):
                continue
            # Use the confirmed caption's own duration to bound a near miss;
            # never merge arbitrarily distant repeats of the same word.
            if not any(
                anchor is not cue
                and 0 <= int(cue["start_frame"]) - int(anchor["end_frame"])
                <= int(anchor["end_frame"]) - int(anchor["start_frame"])
                for anchor in anchors
            ):
                continue
            area = (box[2] - box[0]) * (box[3] - box[1])
            if area <= 0:
                continue
            semantic_ids = set(cue.get("semantic_reference_ids") or [])
            for other in events.values():
                if (other is event or _source_cue_id((other.get("semantic_reference") or {}).get("cue_id")) in semantic_ids
                        or not float(other.get("start") or 0) <= timestamp <= float(other.get("end") or 0)):
                    continue
                for observed in other.get("observations") or []:
                    if not isinstance(observed, Mapping):
                        continue
                    other_box, other_time = observed.get("bbox"), observed.get("timestamp")
                    if (not isinstance(other_time, (int, float))
                            or abs(other_time - timestamp) > 2 / fps
                            or not isinstance(other_box, list) or len(other_box) != 4
                            or not all(isinstance(v, (int, float)) for v in other_box)
                            or _source_word_agreement(str(other.get("text") or ""), str(observed.get("text") or "")) < 0.80):
                        continue
                    ix = max(0.0, min(box[2], other_box[2]) - max(box[0], other_box[0]))
                    iy = max(0.0, min(box[3], other_box[3]) - max(box[1], other_box[1]))
                    if ix * iy / area >= 0.80:
                        omitted.add(cid)
                        break
                if cid in omitted:
                    break

    kept = [cue for cue in cues if str(cue["id"]) not in omitted]
    trimmed: list[dict[str, object]] = []
    for cue in kept:
        cid = str(cue["id"])
        if cid not in evidence:
            continue
        samples = evidence[cid][2]
        positives = sorted(time for time, score in samples if score >= 0.80)
        # A single OCR match cannot establish the duration of a visual word.
        if len(positives) < 2:
            continue
        first, last = positives[0], positives[-1]
        early_other = sorted(time for time, score in samples if time < first and score < 0.45)
        later_other = sorted(time for time, score in samples if time > last and score < 0.45)
        old_start, old_end = int(cue["start_frame"]), int(cue["end_frame"])
        new_start, new_end = old_start, old_end
        # Do not guess a fade. These bounds only follow a tracklet that
        # subsequently (or previously) recognized a *different* source word.
        if len(early_other) >= 2 and early_other[-1] - early_other[0] >= 0.07:
            bound = int((early_other[-1] + first) / 2 * fps)
            if old_start < bound < old_end:
                new_start = bound
        if len(later_other) >= 2 and later_other[-1] - later_other[0] >= 0.07:
            bound = int(round((last + later_other[0]) / 2 * fps)) + 1
            if old_start < bound < old_end:
                new_end = bound
        if new_end <= new_start or (new_start, new_end) == (old_start, old_end):
            continue
        cue.update({
            "start_frame": new_start, "end_frame": new_end,
            "start": new_start / fps, "end": new_end / fps,
            "duration_frames": new_end - new_start,
            "duration": (new_end - new_start) / fps,
            # Keep source animation evidence in intelligence. The compiler must
            # not retarget old keyframes onto this corrected visibility window.
            "animation_application_skip_reason": "source_visibility_window_changed",
        })
        trimmed.append({
            "token_id": cid,
            "previous_start": old_start, "previous_end": old_end,
            "new_start": new_start, "new_end": new_end,
            "animation_disposition": "static_fallback",
        })
    for index, cue in enumerate(kept, 1):
        cue["index"] = index
    return kept, {"removed_alias_ids": sorted(omitted), "trimmed_windows": trimmed}


def _reconcile_visual_lifecycle(
    cues: list[dict[str, object]], style_data: Mapping[str, object],
    generic: Mapping[str, object], fps: float,
) -> tuple[list[dict[str, object]], dict[str, object]]:
    """Keep rendered text states tied to their direct visual evidence, not speech.

    A continuous OCR region may contain successive words. A short OCR dropout
    may also split a persistent word into multiple tracklets. Neither is a new
    editable owner. Keep ambiguous and independently positioned states intact.
    """
    from statistics import median

    events = {str(e.get("event_id")): e for e in style_data.get("caption_style_events") or []
              if isinstance(e, Mapping) and (e.get("match") or {}).get("reason") == "accepted"}
    normalize = canonical.normalize_semantic_caption_text
    def event(cue):
        return events.get(str(cue.get("style_evidence_id") or ""), {})
    def reads(cue, refined=False):
        provenance = {"accepted_direct", "accepted_refined"} if refined else {"accepted_direct"}
        return sorted(((round(float(o["timestamp"]) * fps), canonical.norm_text(o.get("text")), o.get("bbox"))
                      for o in event(cue).get("observations") or []
                      if isinstance(o, Mapping) and o.get("observation_provenance") in provenance
                      and isinstance(o.get("timestamp"), (int, float)) and o.get("text")), key=lambda r:(r[0],r[1]))
    def positive(cue):
        return [r for r in reads(cue) if normalize(r[1]) == normalize(cue["text"])]
    def same_region(a, b):
        if not all(isinstance(box, (tuple, list)) and len(box) == 4
                   and all(isinstance(v, (float, int)) for v in box) for box in (a, b)):
            return False
        overlap = max(0, min(a[2], b[2])-max(a[0], b[0])) * max(0, min(a[3], b[3])-max(a[1], b[1]))
        area = min((a[2]-a[0])*(a[3]-a[1]), (b[2]-b[0])*(b[3]-b[1]))
        return area > 0 and overlap / area >= 0.5
    def window(cue, start, end):
        cue.update(start_frame=start, end_frame=end, start=start/fps, end=end/fps,
                   duration_frames=end-start, duration=(end-start)/fps,
                   raw={**(cue.get("raw") or {}), "timeline_start_frame": start, "timeline_end_frame": end},
                   animation_application_skip_reason="source_visibility_window_changed")
    def mutable(cue):
        return not cue.get("accepted_motion_authority") and not cue.get("display_text_authority")
    def refs(cue):
        return set(cue.get("semantic_reference_ids") or cue.get("source_cue_ids") or [])
    times = sorted({float(row["timestamp"]) for row in style_data.get("frame_results") or []
                    if isinstance(row, Mapping) and isinstance(row.get("timestamp"), (int, float))})
    cadence = max(1, round(median([b-a for a,b in zip(times,times[1:])])*fps)) if len(times)>1 else 1
    cuts = {int(row["timeline_start_frame"]) for row in generic.get("timeline") or []
            if isinstance(row, Mapping) and isinstance(row.get("timeline_start_frame"), int)}
    def crosses_cut(a,b):
        return any(a < cut <= b for cut in cuts)
    changes, removed, merged = [], [], []
    visual = [c for c in cues if c.get("timing_authority") == "visual_primary"]
    # Recover a later transcript word only if a continuous region actually reads
    # that word repeatedly after the original state, inside the fallback window.
    for fallback in cues:
        if fallback.get("timing_authority") != "transcript_fallback" or len(refs(fallback)) != 1:
            continue
        candidates = []
        for donor in visual:
            if not mutable(donor) or not event(donor).get("continuous_visual_identity_id"):
                continue
            if normalize(donor["text"]) == normalize(fallback["text"]):
                continue
            first = positive(donor)
            later = [r for r in reads(donor) if normalize(r[1]) == normalize(fallback["text"])]
            if (len({r[0] for r in first}) < 2 or len({r[0] for r in later}) < 2
                    or first[-1][0] >= later[0][0]
                    or not int(fallback["start_frame"])-cadence <= later[0][0] < int(fallback["end_frame"])+cadence
                    or any(normalize(r[1]) != normalize(fallback["text"]) for r in reads(donor) if r[0] >= later[0][0])
                    or crosses_cut(first[-1][0], later[0][0])):
                continue
            candidates.append((donor, first, later))
        if len(candidates) != 1:
            continue
        donor, first, later = candidates[0]
        start = later[0][0]
        end = min(round(float(event(donor)["end"])*fps), later[-1][0]+2*cadence)
        # A different, repeatedly observed word in the same region terminates
        # the earlier state before the later word. Co-visible separate boxes do not.
        boundary = start
        for other in visual:
            if other is donor or not positive(other):
                continue
            sample = positive(other)
            if (len({r[0] for r in sample}) >= 2 and first[-1][0] < sample[0][0] < start
                    and same_region(first[-1][2], sample[0][2])):
                boundary = min(boundary, sample[0][0])
        if not int(donor["start_frame"]) < boundary < int(donor["end_frame"]) or end <= start:
            continue
        window(donor, int(donor["start_frame"]), boundary)
        fallback.update(text=later[0][1], timing_authority="visual_primary",
                        semantic_reference_ids=sorted(refs(fallback)), source_cue_ids=[],
                        style_evidence_id=donor["style_evidence_id"], visual_event_identity=donor["visual_event_identity"],
                        visual_composition_id=donor.get("visual_composition_id"))
        window(fallback, start, end)
        changes.append({"id": fallback["id"], "source": donor["id"], "window": [start,end], "donor_end_frame": boundary})
    # An accepted tracklet can still carry a wrong transcript label. Remove it
    # only when repeated direct reads contradict that label and its semantic
    # references are covered by a positively observed alternative (or absent).
    visual = [c for c in cues if c.get("timing_authority") == "visual_primary"]
    for cue in visual:
        samples = reads(cue)
        if (not mutable(cue) or event(cue).get("label_source") != "transcript_cue"
                or len({r[0] for r in samples}) < 2
                or any(_source_word_agreement(str(cue["text"]), r[1]) >= 0.45 for r in samples)):
            continue
        covered = set().union(*(refs(other) for other in visual if other is not cue
                                 and len({r[0] for r in positive(other)}) >= 2))
        if refs(cue) <= covered:
            removed.append(str(cue["id"]))
    kept = [c for c in cues if str(c["id"]) not in removed]
    # Join repeated same-word states with a small OCR dropout, including case
    # changes between partial and complete OCR reads. Keep the winning source
    # text unchanged (casefold is only for identity comparison), but only with
    # shared references, corroborating source boxes, no cut, and no distinct
    # positively observed text occupying that region during the gap.
    visual = sorted((c for c in kept if c.get("timing_authority") == "visual_primary"),
                    key=lambda c: (int(c["start_frame"]),int(c["end_frame"])))
    for i, left in enumerate(visual):
        if str(left["id"]) in removed or not mutable(left) or not refs(left):
            continue
        for right in visual[i+1:]:
            if str(right["id"]) in removed or not mutable(right) or refs(left) != refs(right) or str(left["text"]).casefold() != str(right["text"]).casefold():
                continue
            gap = int(right["start_frame"])-int(left["end_frame"])
            if not 0 <= gap <= 2*cadence or crosses_cut(int(left["end_frame"])-1,int(right["start_frame"])):
                continue
            a = [r for r in reads(left, refined=True) if _source_word_agreement(str(left["text"]),r[1]) >= 0.65]
            b = [r for r in reads(right, refined=True) if _source_word_agreement(str(right["text"]),r[1]) >= 0.65]
            if not a or not b or not same_region(a[-1][2],b[0][2]) or not any(
                    _source_word_agreement(str(left["text"]),r[1]) >= 0.8 for r in reads(left)+reads(right)):
                continue
            # A neighbouring line can overlap the OCR rectangle of a large
            # word without replacing it. If that same line is co-observed at
            # both ends of the dropout, separately from the later word box,
            # it is a persistent sibling, not an exclusive replacement.
            def replaces_region(other):
                samples = positive(other)
                if (any(r[0] == a[-1][0] for r in samples)
                        and any(r[0] == b[0][0] and not same_region(b[0][2], r[2]) for r in samples)):
                    return False
                return any(a[-1][0] < r[0] < b[0][0] and same_region(a[-1][2],r[2]) for r in samples)
            if b[0][0]-a[-1][0] > 3*cadence or any(
                normalize(other["text"]) != normalize(left["text"]) and replaces_region(other)
                for other in visual if other is not left and other is not right):
                continue
            # Retain the strongest region as the style/geometry owner, not
            # necessarily the earliest (often partial) OCR fragment.
            winner, loser = sorted((left,right), key=lambda c: (len(positive(c)), len(reads(c)), int(c["end_frame"])-int(c["start_frame"])), reverse=True)
            window(winner,int(left["start_frame"]),max(int(left["end_frame"]),int(right["end_frame"])))
            if loser.get("source_observed_phrase_state"):
                winner["source_observed_phrase_state"] = True
            removed.append(str(loser["id"]))
            merged.append({"kept":winner["id"],"merged":loser["id"],"gap_frames":gap})
            if loser is left:
                break
    # A spoken repetition need not create another on-screen word. Assign its
    # semantic reference to the already visible owner only when the entire
    # fallback interval is covered and that owner has direct source proof.
    # Distinct observed regions are never collapsed by this rule.
    kept = [c for c in cues if str(c["id"]) not in removed]
    visual = [c for c in kept if c.get("timing_authority") == "visual_primary"]
    ownership = []
    for cue in kept:
        if cue.get("timing_authority") != "transcript_fallback" or len(refs(cue)) != 1:
            continue
        start, end = int(cue["start_frame"]), int(cue["end_frame"])
        same = [c for c in visual if normalize(c["text"]) == normalize(cue["text"])
                and int(c["start_frame"]) < end and int(c["end_frame"]) > start]
        if len(same) != 1 or crosses_cut(start, end-1):
            continue
        owner = same[0]
        samples = positive(owner)
        if (not int(owner["start_frame"]) <= start < end <= int(owner["end_frame"])
                or len({r[0] for r in samples}) < 2
                or not any(start <= r[0] < end for r in samples)):
            continue
        owner["semantic_reference_ids"] = list(dict.fromkeys([
            *(owner.get("semantic_reference_ids") or []), *(cue.get("source_cue_ids") or [])]))
        removed.append(str(cue["id"]))
        ownership.append({"removed":cue["id"], "owner":owner["id"],
                          "reason":"covered_transcript_repetition"})

    # A weak transcript-labeled OCR alias can point at another caption's
    # region. Discard only when the same display text has a stronger owner
    # nearby AND a different visual owner explains the conflicting region.
    # A genuinely separate, positively read same-word region is retained.
    for cue in visual:
        samples = reads(cue, refined=True)
        if (str(cue["id"]) in removed or not mutable(cue)
                or event(cue).get("label_source") != "transcript_cue"
                or not refs(cue) or len({r[0] for r in samples}) != 1):
            continue
        if any(_source_word_agreement(str(cue["text"]), r[1]) >= 0.45 for r in samples):
            continue
        start, end = int(cue["start_frame"]), int(cue["end_frame"])
        anchors = []
        for other in visual:
            if (other is cue or str(other["id"]) in removed
                    or normalize(other["text"]) != normalize(cue["text"])):
                continue
            os, oe = int(other["start_frame"]), int(other["end_frame"])
            # Different semantic references require simultaneous coverage;
            # same-reference aliases may also be short near-miss fragments.
            if crosses_cut(start,end-1) or not (os <= start and end <= oe or
                    refs(cue) <= refs(other) and 0 <= start-oe <= 2*cadence
                    and not crosses_cut(oe-1,start)):
                continue
            support = reads(other)
            scores = [(r[0], _source_word_agreement(str(other["text"]),r[1])) for r in support]
            weak = max(_source_word_agreement(str(cue["text"]),r[1]) for r in samples)
            if (len({f for f,score in scores if score > weak}) >= 2
                    and max((score for _,score in scores),default=0) >= 0.60):
                anchors.append(other)
        if len(anchors) != 1:
            continue
        anchor = anchors[0]
        conflict = False
        for other in visual:
            if (other is cue or other is anchor or str(other["id"]) in removed
                    or normalize(other["text"]) == normalize(cue["text"])):
                continue
            direct = [r for r in reads(other) if _source_word_agreement(str(other["text"]),r[1]) >= 0.75]
            if len({r[0] for r in direct}) < 2:
                continue
            for frame, text, box in samples:
                near = [r for r in direct if abs(r[0]-frame) <= 2*cadence
                        and not crosses_cut(min(r[0],frame),max(r[0],frame))
                        and int(other["start_frame"]) <= frame < int(other["end_frame"])
                        and same_region(box,r[2])]
                continuing = (0 <= frame-int(other["end_frame"]) <= 2*cadence
                              and not crosses_cut(int(other["end_frame"])-1,frame)
                              and _source_word_agreement(str(other["text"]),text) >= 0.75
                              and same_region(box,direct[-1][2]))
                if near or continuing:
                    conflict = True
                    break
            if conflict:
                break
        if not conflict:
            continue
        anchor["semantic_reference_ids"] = list(dict.fromkeys([
            *(anchor.get("semantic_reference_ids") or []), *(cue.get("semantic_reference_ids") or [])]))
        removed.append(str(cue["id"]))
        ownership.append({"removed":cue["id"], "owner":anchor["id"],
                          "reason":"contradicted_visual_alias"})
    return sorted((c for c in cues if str(c["id"]) not in removed),
                  key=lambda c:(int(c["start_frame"]),int(c["end_frame"]),str(c["id"]))), {
                      "source_state_handoffs":changes,"contradicted_or_merged_ids":removed,"persistent_state_merges":merged,
                      "visual_ownership_reconciliation":ownership}


def _enforce_visual_text_priority(
    cues: list[dict[str, object]], style_data: Mapping[str, object], fps: float,
) -> tuple[list[dict[str, object]], list[dict[str, object]]]:
    """Do not turn unsupported speech associations into proved visual objects.

    Unresolved semantic references remain in the semantic ledger, not in the
    renderer. Absence of an OCR read alone is not proof of caption absence.
    """
    events = {str(e.get("event_id")): e for e in style_data.get("caption_style_events") or []
              if isinstance(e, Mapping)}
    frames: dict[int, list[Mapping[str, object]]] = {}
    for row in style_data.get("frame_results") or []:
        if not isinstance(row, Mapping) or not isinstance(row.get("timestamp"), (int, float)):
            continue
        frame = round(float(row["timestamp"]) * fps)
        frames.setdefault(frame, []).extend(d for d in row.get("detections") or []
            if isinstance(d, Mapping) and d.get("source_provenance") == "direct")

    def overlap(a, b):
        if not all(isinstance(x, (list, tuple)) and len(x) == 4
                   and all(isinstance(v, (int, float)) for v in x) for x in (a, b)):
            return False
        area = min((a[2]-a[0])*(a[3]-a[1]), (b[2]-b[0])*(b[3]-b[1]))
        intersection = max(0, min(a[2],b[2])-max(a[0],b[0])) * max(0, min(a[3],b[3])-max(a[1],b[1]))
        return area > 0 and intersection / area >= .5

    def bounds(cue):
        return int(cue["start_frame"]), int(cue["end_frame"])

    def samples(cue):
        event = events.get(str(cue.get("style_evidence_id") or ""), {})
        return [o for o in event.get("observations") or [] if isinstance(o, Mapping)
                and o.get("observation_provenance") in {"accepted_direct", "accepted_refined"}
                and isinstance(o.get("timestamp"), (int, float)) and o.get("text")]

    def compatible(cue, rows):
        start, end = bounds(cue)
        for o in rows:
            f = round(float(o["timestamp"]) * fps)
            if visual_text_supports_label(o["text"], cue["text"]):
                return True
            # A whole phrase read in the same region can corroborate a
            # fragmented word track. Never borrow evidence from another box.
            for t in range(max(start, f-2), min(end, f+3)):
                if any(overlap(o.get("bbox"), d.get("bbox")) and
                       visual_text_supports_label(d.get("text"), cue["text"])
                       for d in frames.get(t, [])):
                    return True
        return False

    kept, unresolved = [], []
    def withhold(cue, reason):
        unresolved.append({"id": str(cue["id"]), "text": cue["text"],
                           "window": list(bounds(cue)), "reason": reason,
                           "semantic_ids": list(cue.get("semantic_reference_ids") or cue.get("source_cue_ids") or [])})

    for cue in cues:
        event = events.get(str(cue.get("style_evidence_id") or ""), {})
        rows = samples(cue)
        if (cue.get("timing_authority") == "visual_primary" and rows
                and event.get("label_source") == "transcript_cue"
                and not cue.get("display_text_authority") and not cue.get("accepted_motion_authority")
                and not compatible(cue, rows)):
            withhold(cue, "ocr_does_not_support_transcript_label")
        else:
            if (cue.get("timing_authority") == "visual_primary" and rows
                    and event.get("label_source") == "transcript_cue"
                    and not cue.get("display_text_authority") and not cue.get("accepted_motion_authority")):
                import re
                target = canonical.norm_text(cue["text"]).casefold()
                for o in rows:
                    observed = canonical.norm_text(o["text"])
                    normalized = observed.casefold().replace("’", "'")
                    if not re.fullmatch(r"\w+'\w+", normalized) or normalized.split("'", 1)[0] != target:
                        continue
                    f = round(float(o["timestamp"]) * fps)
                    if any(t != f and overlap(o.get("bbox"), d.get("bbox"))
                           and normalized in re.findall(r"\w+(?:'\w+)*", str(d.get("text") or "").casefold().replace("’", "'"))
                           for t in range(max(bounds(cue)[0], f-2), min(bounds(cue)[1], f+3))
                           for d in frames.get(t, [])):
                        cue["text"] = observed
                        break
            kept.append(cue)

    # Only a simple, source-backed display state can displace an unproved
    # transcript fallback. In a multi-region composition, lack of an OCR
    # match may just mean a small or decorative co-visible word was missed.
    visual = [c for c in kept if c.get("timing_authority") == "visual_primary"]
    result = []
    for cue in kept:
        if cue.get("timing_authority") != "transcript_fallback" or cue.get("display_text_authority"):
            result.append(cue)
            continue
        start, end = bounds(cue)
        # A transcript fallback has no independent visual region. If an
        # observed instance already owns the overlapping word, do not add a
        # second object simply to satisfy speech timing.
        if any(canonical.normalize_semantic_caption_text(v["text"]) == canonical.normalize_semantic_caption_text(cue["text"])
               and bounds(v)[0] < end and bounds(v)[1] > start
               and any(visual_text_supports_label(o["text"], v["text"]) for o in samples(v))
               for v in visual):
            withhold(cue, "overlapping_observed_word_owns_display")
            continue
        if any(visual_text_supports_label(d.get("text"), cue["text"])
               for f, rows in frames.items() if start <= f < end for d in rows):
            result.append(cue)
            continue
        competitors = [v for v in visual if bounds(v)[0] < end and bounds(v)[1] > start]
        proven_frames = set()
        for v in competitors:
            for o in samples(v):
                f = round(float(o["timestamp"]) * fps)
                if start <= f < end and bounds(v)[0] <= f < bounds(v)[1] and visual_text_supports_label(o["text"], v["text"]):
                    proven_frames.add(f)
        simple = all(sum(bounds(v)[0] <= f < bounds(v)[1] for v in competitors) <= 1
                     for f in proven_frames)
        rejected = any(_source_cue_id((e.get("match") or {}).get("rejected_cue_id"))
                       in set(cue.get("source_cue_ids") or [])
                       for e in events.values())
        if (len(proven_frames) >= 2 and simple) or (rejected and proven_frames):
            withhold(cue, "unproved_speech_during_observed_visual_state")
        else:
            result.append(cue)
    return result, unresolved


def _recover_direct_phrase_text(cues, style_data, generic, fps, ownership):
    """Restore a repeatedly read *single OCR region*, not a composition.

    Transcript supplies only word boundaries/semantic references. It cannot
    supply missing characters, case, punctuation, or a new visibility window.
    Keep independent visual owners and existing full-phrase/lead states.
    """
    from collections import Counter
    import re

    def compact(text):
        return re.sub(r"\s+", "", str(text or "")).replace("’", "'")

    def key(text):
        return canonical.normalize_semantic_caption_text(text)

    def refs(cue):
        return set(cue.get("semantic_reference_ids") or cue.get("source_cue_ids") or [])

    rows = generic.get("subtitle_clips") or []
    events = {e["event_id"]: e for e in style_data.get("caption_style_events") or []
              if isinstance(e, Mapping) and e.get("event_id")}
    output, changes = list(cues), []
    for eid, event in events.items():
        reason = (event.get("match") or {}).get("reason")
        if (eid in ownership or event.get("role") != "spoken_caption"
                or reason not in {"accepted", "insufficient_visual_text_agreement"}
                or len(event.get("tracklet_ids") or []) != 1):
            continue
        start, end = round(float(event["start"])*fps), round(float(event["end"])*fps)
        samples = {round(float(o["timestamp"])*fps): canonical.norm_text(o["text"])
                   for o in event.get("observations") or [] if isinstance(o, Mapping)
                   and o.get("observation_provenance") == "accepted_direct"
                   and o.get("text") and isinstance(o.get("timestamp"), (int, float))}
        if not samples:
            continue
        votes = Counter(compact(t) for t in samples.values())
        spelling, count = votes.most_common(1)[0]
        if count < 3 or count*2 <= len(samples):
            continue
        positive = sorted(f for f,t in samples.items() if compact(t) == spelling)
        if positive[-1]-positive[0] < max(2, round(.15*fps)):
            continue
        matches = []
        for i, row in enumerate(rows):
            if abs(int(row["timeline_start_frame"])-start) > round(.8*fps):
                continue
            for n in range(2,5):
                part = rows[i:i+n]
                if (len(part) == n and all(len(str(r["text"]).split()) == 1 for r in part)
                        and all(key(r["text"]) for r in part)
                        and "".join(key(r["text"]) for r in part) == key(spelling)
                        and int(part[-1]["timeline_start_frame"]) < end):
                    matches.append(part)
        if len(matches) != 1:
            continue
        part = matches[0]
        ids = [str(r["subtitle_id"]) for r in part]
        idset = set(ids)
        owners = [c for c in output if refs(c) & idset
                  and int(c["start_frame"]) < end and int(c["end_frame"]) > start]
        direct = [c for c in owners if c.get("style_evidence_id") == eid]
        # An already complete state (including an accepted lead) is not a defect.
        if any(key(c["text"]) == key(spelling) for c in direct):
            continue
        if len(direct) > 1:
            continue
        if any(c.get("accepted_motion_authority") or c.get("display_text_authority")
               or not refs(c) <= idset for c in owners):
            continue
        # A refined/contradicted sub-box of this same line is not a second
        # visual state. Preserve any independently read word or separate box.
        def is_subbox_alias(c, *, recovered_parent=False):
            other = events.get(c.get("style_evidence_id"), {})
            if not other or int(c["start_frame"]) < start-max(2, round(.1*fps)):
                return False
            reads = [o for o in other.get("observations") or []
                     if o.get("observation_provenance") == "accepted_direct"]
            if any(key(o.get("text")) == key(c["text"]) for o in reads):
                return False
            if recovered_parent and (
                other.get("event_id") in ownership
                or _source_cue_id(other.get("cue_id")) != _source_cue_id(event.get("cue_id"))
                or not _source_cue_id(event.get("cue_id"))
            ):
                return False
            contained_frames = set()
            # Compare actual co-visible samples, not global anchors.
            samples_a = [o for o in event.get("observations") or []
                         if o.get("observation_provenance") == "accepted_direct"
                         and compact(o.get("text")) == spelling]
            samples_b = [o for o in other.get("observations") or []
                         if o.get("observation_provenance") in {"accepted_direct", "accepted_refined"}]
            for a in samples_a:
                for b in samples_b:
                    if abs(float(a["timestamp"])-float(b["timestamp"])) > .11:
                        continue
                    x,y = a.get("bbox"), b.get("bbox")
                    if not x or not y or len(x) != 4 or len(y) != 4:
                        continue
                    area = (y[2]-y[0])*(y[3]-y[1])
                    overlap = max(0,min(x[2],y[2])-max(x[0],y[0]))*max(0,min(x[3],y[3])-max(x[1],y[1]))
                    if area > 0 and overlap/area >= .75:
                        if not recovered_parent:
                            return True
                        if b.get("observation_provenance") == "accepted_refined":
                            contained_frames.add(round(float(b["timestamp"])*fps))
            return len(contained_frames) >= 2
        # A refined fragment can survive reconciliation while the repeatedly
        # read parent region is discarded. Restore that accepted parent only
        # with repeated co-visible containment and the same speech association.
        recovered_alias = (not direct and reason == "accepted"
                           and any(c.get("timing_authority") == "visual_primary"
                                   and is_subbox_alias(c, recovered_parent=True) for c in owners))
        if not direct and reason == "accepted" and not recovered_alias:
            continue
        if any(c not in direct and c.get("timing_authority") != "transcript_fallback"
               and not (direct and is_subbox_alias(c))
               and not (recovered_alias and is_subbox_alias(c, recovered_parent=True))
               for c in owners):
            continue
        if not owners:
            continue
        missing_refs = idset - set().union(*(refs(c) for c in owners))
        # A persistent whole region may be read after an earlier word's
        # speech interval has ended. The repeated exact OCR spelling and
        # unique transcript segmentation already prove that word's text.
        # Keep earlier display states; never use this to absorb a co-visible
        # independent owner or to invent a new visual region.
        lead_end = 0
        if missing_refs:
            if not direct or reason != "accepted" or any(
                int(r["timeline_end_frame"]) > start for r in part
                if str(r["subtitle_id"]) in missing_refs
            ):
                continue
            lead_end = max((int(c["end_frame"]) for c in output
                            if refs(c) & missing_refs), default=0)
            if lead_end > start:
                continue
        # Split the exact OCR character stream at known word boundaries. Do
        # not import transcript punctuation or split a hyphenated word.
        if any(not re.fullmatch(r"[\w’']+[^\w\s’']*", str(r["text"])) for r in part):
            continue
        chunks, offset = [], 0
        for row in part[:-1]:
            size = len(key(row["text"]))
            chunk = spelling[offset:offset+size]
            if key(chunk) != key(row["text"]):
                break
            chunks.append(chunk)
            offset += size
        if len(chunks) != len(part)-1 or key(spelling[offset:]) != key(part[-1]["text"]):
            continue
        text = " ".join([*chunks, spelling[offset:]])
        # Preserve a directly tracked lifecycle already recovered by V4. New
        # states use only their own observed interval, never speech duration.
        if direct:
            cue = direct[0]
            start, end = max(int(cue["start_frame"]), lead_end), int(cue["end_frame"])
        else:
            # Rejected speech association is not rejected OCR. Require a
            # unique full phrase, all fallback owners, and valid placement.
            if not isinstance((event.get("placement") or {}).get("anchor"), Mapping):
                continue
            first = rows.index(part[0])
            adjacent = {str(r["subtitle_id"]) for r in rows[max(0,first-1):first] + rows[first+len(part):first+len(part)+1]}
            neighboring_regions = {str(c.get("visual_event_identity")) for c in output
                                   if c.get("timing_authority") == "visual_primary"
                                   and refs(c) & adjacent and int(c["start_frame"]) < end
                                   and int(c["end_frame"]) > start and c.get("style_evidence_id") not in ownership}
            corroborated = {round(float(o["timestamp"])*fps) for o in event.get("observations") or []
                            if o.get("observation_provenance") == "accepted_direct"
                            and compact(o.get("text")) == spelling
                            and neighboring_regions & set((o.get("composition") or {}).get("tracklet_ids") or [])}
            if len(corroborated) < 2 and not recovered_alias:
                continue
            cue = {"id": "visual_token_"+str(event["visual_event_identity"]),
                   "visual_event_identity": event["visual_event_identity"],
                   "style_evidence_id": eid, "style_ref": event.get("style_profile_id"),
                   "timing_authority": "visual_primary"}
        if end <= start:
            continue
        if recovered_alias and any(int(c["start_frame"]) < start-max(2, round(.1*fps))
                                   or int(c["end_frame"]) > end+max(2, round(.1*fps)) for c in owners):
            continue
        removed = [c for c in owners if c is not cue]
        before = [{"text": c["text"], "window": [c["start_frame"],c["end_frame"]]} for c in owners]
        cue.update(text=text, start_frame=start, end_frame=end, start=start/fps, end=end/fps,
                   duration_frames=end-start, duration=(end-start)/fps,
                   source_cue_ids=[], semantic_reference_ids=ids,
                   raw={"timeline_start_frame": start, "timeline_end_frame": end},
                   direct_phrase_text_authority={"event_id": eid, "direct_read_count": count,
                       "observed_spelling": spelling, "match_reason": reason,
                       "word_boundaries": "unique_transcript_segmentation"},
                   animation_application_skip_reason="source_phrase_state_changed")
        output = [c for c in output if c not in removed]
        if not direct:
            output.append(cue)
        changes.append({"id":cue["id"],"event_id":eid,"before":before,"after":text,
                        "window":[start,end],"direct_read_count":count,"match_reason":reason})
    return sorted(output,key=lambda c:(int(c["start_frame"]),int(c["end_frame"]),str(c["id"]))), changes



def _recover_observed_fallback_states(cues, style_data, fps, ownership):
    """Use a unanimous, independently observed region instead of speech-only text.

    This is a narrow positive-evidence recovery: a rejected speech association
    is not a rejected OCR observation. Never synthesize text from fuzzy reads.
    """
    from collections import defaultdict

    normalize = canonical.normalize_semantic_caption_text
    existing = {str(c.get("style_evidence_id") or "") for c in cues}
    candidates = defaultdict(list)
    for event in style_data.get("caption_style_events") or []:
        eid = str(event.get("event_id") or "")
        if (not eid or eid in existing or eid in ownership
                or event.get("role") != "spoken_caption"
                or (event.get("match") or {}).get("reason") != "insufficient_visual_text_agreement"
                or event.get("label_source") != "image_ocr"
                or len(event.get("tracklet_ids") or []) != 1
                or not isinstance((event.get("placement") or {}).get("anchor"), Mapping)):
            continue
        observations = [o for o in event.get("observations") or []
                        if o.get("observation_provenance") == "accepted_direct"
                        and o.get("text") and isinstance(o.get("timestamp"), (int, float))]
        reads = {canonical.norm_text(o["text"]) for o in observations}
        frames = {round(float(o["timestamp"]) * fps) for o in observations}
        if len(reads) != 1 or len(frames) < 2:
            continue
        text = next(iter(reads))
        # A unanimous multiword read can repair a speech tokenization error.
        # Keep a disputed single-word spelling/typographic OCR artifact unknown.
        if len(text.split()) < 2 or any(o.get("candidate_reason") != "transcript_matched_caption" for o in observations):
            continue
        start, end = round(float(event["start"]) * fps), round(float(event["end"]) * fps)
        if end <= start:
            continue
        matches = []
        for cue in cues:
            if (cue.get("timing_authority") != "transcript_fallback"
                    or cue.get("display_text_authority") or cue.get("accepted_motion_authority")
                    or len(cue.get("source_cue_ids") or []) != 1 or len(str(cue["text"]).split()) != 1):
                continue
            a, b = int(cue["start_frame"]), int(cue["end_frame"])
            overlap = max(0, min(b, end) - max(a, start))
            left, right = normalize(text), normalize(cue["text"])
            if (min(len(left), len(right)) < 4 or overlap < .5 * min(b-a, end-start)
                    or not any(a <= f < b for f in frames)
                    or SequenceMatcher(None, left, right, autojunk=False).ratio() < .70):
                continue
            matches.append(cue)
        if len(matches) != 1:
            continue
        # No independent owner may already represent that region or semantic
        # token during the observed state. Do not recover another overlay.
        cue = matches[0]
        refs = set(cue.get("source_cue_ids") or [])
        if any(other is not cue and other.get("timing_authority") == "visual_primary"
               and int(other["start_frame"]) < end and start < int(other["end_frame"])
               and (refs & set(other.get("semantic_reference_ids") or [])
                    or visual_text_supports_label(other["text"], text)) for other in cues):
            continue
        candidates[str(cue["id"])].append((event, text, start, end, len(frames)))

    changes = []
    for cue in cues:
        proposals = candidates.get(str(cue["id"]), [])
        if len(proposals) != 1:
            continue
        event, text, start, end, count = proposals[0]
        before = {"text": cue["text"], "window": [cue["start_frame"], cue["end_frame"]]}
        cue.update(text=text, start_frame=start, end_frame=end, start=start/fps, end=end/fps,
                   duration_frames=end-start, duration=(end-start)/fps,
                   semantic_reference_ids=list(cue.get("source_cue_ids") or []), source_cue_ids=[],
                   timing_authority="visual_primary", style_evidence_id=event["event_id"],
                   visual_event_identity=event["visual_event_identity"], style_ref=event.get("style_profile_id"),
                   raw={"timeline_start_frame": start, "timeline_end_frame": end},
                   direct_phrase_text_authority={"event_id": event["event_id"], "direct_read_count": count,
                       "observed_spelling": text, "match_reason": "insufficient_visual_text_agreement",
                       "word_boundaries": "unanimous_direct_ocr"},
                   animation_application_skip_reason="source_visibility_window_changed")
        changes.append({"id": cue["id"], "event_id": event["event_id"], "before": before,
                        "after": text, "window": [start, end], "direct_read_count": count})
    return changes


def _trim_inferred_cut_tails(cues, style_data, generic, fps):
    """Clip unsupported OCR sample padding, not a proven persistent state.

    A cut alone cannot terminate a caption. Require a short inferred tail,
    actual pre-cut observations and repeated, different post-cut visual text.
    Leave a single-frame ambiguity, explicit motion and observed continuity.
    """
    frames = {}
    for row in style_data.get("frame_results") or []:
        if row.get("error") or not isinstance(row.get("timestamp"), (int, float)):
            continue
        f = round(float(row["timestamp"]) * fps)
        frames.setdefault(f, []).extend(d for d in row.get("detections") or [] if d.get("text"))
    events = {str(e.get("event_id")): e for e in style_data.get("caption_style_events") or []}
    shots = sorted((int(row["timeline_start_frame"]), int(row["timeline_end_frame"]))
                   for row in generic.get("timeline") or [])
    tail = max(2, round(.12 * fps))
    lookahead = max(3, round(.30 * fps))
    changes = []
    for cue in cues:
        if (cue.get("timing_authority") != "visual_primary" or cue.get("accepted_motion_authority")
                or cue.get("display_text_authority")):
            continue
        start, end = int(cue["start_frame"]), int(cue["end_frame"])
        event = events.get(str(cue.get("style_evidence_id") or ""), {})
        if not event:
            continue
        tracklets = set(event.get("tracklet_ids") or [])
        continuity = event.get("continuous_visual_identity_id")
        if continuity:
            tracklets.update(t for e in events.values() if e.get("continuous_visual_identity_id") == continuity
                             for t in e.get("tracklet_ids") or [])
        # Raw frame observations include accepted tails not always present in
        # the reduced style event observations. Include both sources.
        observed = {round(float(o["timestamp"]) * fps) for o in event.get("observations") or []
                    if o.get("observation_provenance") in {"accepted_direct", "accepted_refined"}}
        observed.update(f for f, ds in frames.items() for d in ds
                        if d.get("tracklet_id") in tracklets
                        and d.get("observation_provenance") in {"accepted_direct", "accepted_refined"})
        if len(observed) < 2:
            continue
        for cut, next_cut in shots:
            if not start < cut < end or not 2 <= end-cut <= tail:
                continue
            # No extrapolation across a large unobserved gap, and never clip
            # an identity which was actually seen across the boundary.
            if not 0 < cut-max(observed) <= tail or end-max(observed) > tail+1:
                continue
            after = {f: ds for f, ds in frames.items() if cut <= f < min(next_cut, cut+lookahead)}
            if any(visual_text_supports_label(d["text"], cue["text"]) for ds in after.values() for d in ds):
                continue
            replacement = sorted(f for f, ds in after.items()
                                 if any(d.get("observation_provenance") == "accepted_direct"
                                        and d.get("caption_role") == "spoken_caption" for d in ds))
            if len(replacement) < 2 or replacement[0]-cut > tail:
                continue
            cue.update(end_frame=cut, end=cut/fps, duration_frames=cut-start, duration=(cut-start)/fps,
                       raw={**(cue.get("raw") or {}), "timeline_end_frame": cut},
                       animation_application_skip_reason="source_visibility_window_changed")
            changes.append({"id": cue["id"], "text": cue["text"], "previous_end_frame": end,
                            "end_frame": cut, "last_observed_frame": max(observed),
                            "next_observed_frames": replacement})
            break
    return changes


def resolve_visual_style_authority(
    cues: Sequence[dict[str, object]], style_data: Mapping[str, object], fps: float
) -> tuple[dict[int, dict[str, object]], int]:
    """Resolve canonical visual style pointers without timing/text rematching."""
    events = canonical.extract_caption_style_events(dict(style_data), fps=fps)
    by_id: dict[str, dict[str, object]] = {}
    for event in events:
        event_id = str(event.get("id") or "")
        if not event_id:
            continue
        if event_id in by_id:
            raise StandaloneTextplusError(f"visual style evidence ID is duplicated: {event_id}")
        by_id[event_id] = event
    styles: dict[int, dict[str, object]] = {}
    for cue in cues:
        evidence_id = str(cue.get("style_evidence_id") or "")
        if not evidence_id:
            continue
        event = by_id.get(evidence_id)
        raw = event.get("raw") if isinstance(event, Mapping) and isinstance(event.get("raw"), Mapping) else {}
        match = raw.get("match") if isinstance(raw.get("match"), Mapping) else {}
        anchor = raw.get("placement", {}).get("anchor") if isinstance(raw.get("placement"), Mapping) else None
        source_ids = {
            _source_cue_id(value)
            for value in (cue.get("source_cue_ids") or cue.get("semantic_reference_ids") or [])
        }
        event_raw = event.get("raw") if isinstance(event, Mapping) and isinstance(event.get("raw"), Mapping) else {}
        identity_matches = bool(
            cue.get("visual_event_identity")
            and str(event.get("visual_event_identity") or event_raw.get("visual_event_identity") or "")
            == str(cue.get("visual_event_identity"))
        )
        if (
            not event
            or (match.get("reason") != "accepted"
                and not (match.get("reason") == "insufficient_visual_text_agreement"
                         and (cue.get("direct_phrase_text_authority") or {}).get("event_id") == evidence_id))
            or (_source_cue_id(event.get("cue_id")) not in source_ids and not identity_matches)
            or not isinstance(anchor, Mapping)
            or not isinstance(anchor.get("x"), (int, float))
            or not isinstance(anchor.get("y"), (int, float))
        ):
            raise StandaloneTextplusError(f"visual style evidence is missing or unaccepted: {evidence_id}")
        contract = canonical.build_event_style_contract(dict(style_data), dict(event), overrides={})
        alignment = str((raw.get("placement") or {}).get("horizontal_align") or "").lower()
        contract["alignment"] = alignment if alignment in {"left", "center", "right"} else "center"
        font_family = str((raw.get("typography") or {}).get("font_family") or "").lower()
        unresolved = ["static_scale", "glow", "semantic_emphasis"]
        if font_family in {"", "unknown", "normal_or_unknown", "unknown_or_static_from_sampling"}:
            unresolved.insert(0, "font_family")
            contract["font_family_authority"] = "unresolved"
            contract["renderer_font_fallback"] = contract["font_name"]
        else:
            contract["font_family_authority"] = "visual_observed"
        contract["unresolved_style_properties"] = unresolved
        contract["style_authority"] = "visual_observed"
        contract["style_evidence_id"] = evidence_id
        video_info = style_data.get("video_info") if isinstance(style_data.get("video_info"), Mapping) else {}
        _ensure_textplus_size(contract, video_info.get("width"))
        index = int(cue.get("index") or 0)
        if index <= 0:
            raise StandaloneTextplusError("visual style cue index is invalid")
        cue["position_mode"] = "detected_fcpx"
        styles[index] = contract
    return styles, len(styles)


def _ensure_textplus_size(contract: dict[str, object], frame_width: object) -> None:
    current = contract.get("textplus_size")
    if isinstance(current, (int, float)) and not isinstance(current, bool) and current > 0:
        return
    font_size_px = contract.get("font_size_px")
    if (
        not isinstance(frame_width, (int, float)) or isinstance(frame_width, bool) or frame_width <= 0
        or not isinstance(font_size_px, (int, float)) or isinstance(font_size_px, bool) or font_size_px <= 0
    ):
        raise StandaloneTextplusError("TextPlus Size contract requires positive frame width and font size")
    contract["textplus_size"] = max(0.02, float(font_size_px) / float(frame_width) * 1.5)


def apply_static_style_authority(
    cues: Sequence[dict[str, object]], styles: Mapping[int, dict[str, object]], frame_width: object
) -> int:
    """Apply bounded source-backed static overrides without changing visual identities."""
    applied = 0
    static_lane_base = max((int(cue.get("lane") or 1) for cue in cues), default=1) + 1
    for cue in cues:
        raw = cue.get("static_style")
        if not isinstance(raw, Mapping):
            continue
        style = styles[int(cue["index"])]
        if raw.get("font_name"):
            style["font_name"] = str(raw["font_name"])
            style["font_family_authority"] = str(raw.get("font_authority") or "BEST_AVAILABLE_FONT_MATCH")
        if isinstance(raw.get("bold"), bool):
            style["bold"] = raw["bold"]
        if isinstance(raw.get("font_size_px"), (int, float)) and float(raw["font_size_px"]) > 0:
            style["font_size_px"] = int(round(float(raw["font_size_px"])))
            style.pop("textplus_size", None)
            _ensure_textplus_size(style, frame_width)
        bbox = raw.get("normalized_bbox")
        if isinstance(bbox, list) and len(bbox) == 4 and all(isinstance(v, (int, float)) for v in bbox):
            placement = dict(style.get("placement") or {})
            placement["normalized_bbox"] = [float(v) for v in bbox]
            placement["anchor"] = {
                "x": (float(bbox[0]) + float(bbox[2])) / 2,
                "y": (float(bbox[1]) + float(bbox[3])) / 2,
                "coordinate_space": "normalized_frame",
            }
            style["placement"] = placement
            style["anchor"] = {"x": placement["anchor"]["x"], "y": placement["anchor"]["y"]}
        if raw.get("fill"):
            style["fill"] = str(raw["fill"])
        opacity = float(raw.get("fill_opacity", 1.0))
        style["fill_opacity"] = max(0.0, min(1.0, opacity))
        style["fill_fcpxml"] = canonical.rgb01_to_fcpxml(
            canonical.hex_to_rgb01(style["fill"]), style["fill_opacity"]
        )
        if raw.get("stroke_color"):
            style["outline"] = str(raw["stroke_color"])
        if isinstance(raw.get("stroke_width_px"), (int, float)):
            style["outline_px"] = max(0.0, float(raw["stroke_width_px"]))
        if raw.get("stroke_enabled") is False:
            style["outline_px"] = 0.0
        style["outline_fcpxml"] = canonical.rgb01_to_fcpxml(canonical.hex_to_rgb01(style["outline"]), 1.0)
        style["static_rotation_degrees"] = float(raw.get("static_rotation_degrees", 0.0))
        if isinstance(raw.get("static_z_order"), int) and int(raw["static_z_order"]) >= 0:
            cue["static_z_order"] = int(raw["static_z_order"])
            cue["lane"] = static_lane_base + int(raw["static_z_order"])
        applied += 1
    return applied


def attach_independent_style_evidence_contract(
    cues: Sequence[dict[str, object]], styles: Mapping[int, dict[str, object]]
) -> None:
    """Make per-identity style ownership explicit; physical fragments only share evidence."""
    for cue in cues:
        identity = str(cue.get("visual_event_identity") or cue.get("id") or "")
        style = styles.get(int(cue["index"]))
        if style is None:
            continue
        cue["style_evidence_owner"] = identity
        style["style_evidence_owner"] = identity
        style["style_sharing_authority"] = "independent_by_default"
        fragment_group = (cue.get("static_style") or {}).get("fragment_group")
        if fragment_group:
            cue["physical_word_group_id"] = str(fragment_group)
            style["joint_physical_word_evidence"] = str(fragment_group)


def attach_visual_animation_authority(
    cues: Sequence[dict[str, object]],
    style_data: Mapping[str, object],
    visual_styles: Mapping[int, Mapping[str, object]],
    fps: float,
) -> int:
    """Attach normalized motion only to directly authorized visual tokens."""
    raw_events = style_data.get("caption_style_events")
    raw_id_counts: dict[str, int] = {}
    raw_visual_identity_counts: dict[str, int] = {}
    if isinstance(raw_events, list):
        for raw_event in raw_events:
            if isinstance(raw_event, Mapping):
                event_id = str(raw_event.get("event_id") or "")
                if event_id:
                    raw_id_counts[event_id] = raw_id_counts.get(event_id, 0) + 1
                visual_identity = str(raw_event.get("visual_event_identity") or "")
                if visual_identity:
                    raw_visual_identity_counts[visual_identity] = raw_visual_identity_counts.get(visual_identity, 0) + 1
    events: dict[str, list[dict[str, object]]] = {}
    events_by_visual_identity: dict[str, list[dict[str, object]]] = {}
    for event in canonical.extract_caption_style_events(dict(style_data), fps=fps):
        event_id = str(event.get("id") or "")
        if event_id:
            events.setdefault(event_id, []).append(event)
        raw = event.get("raw") if isinstance(event.get("raw"), Mapping) else {}
        visual_identity = str(raw.get("visual_event_identity") or "")
        if visual_identity:
            events_by_visual_identity.setdefault(visual_identity, []).append(event)

    explicit_only = any(isinstance(cue.get("accepted_motion_authority"), Mapping) for cue in cues)
    attached = 0
    for cue in cues:
        # Visibility authority outranks animation: do not attach the original
        # keyframes to a source-corrected time window.
        if cue.get("animation_application_skip_reason"):
            continue
        accepted = cue.get("accepted_motion_authority")
        if explicit_only and not isinstance(accepted, Mapping):
            continue
        index = int(cue.get("index") or 0)
        style = visual_styles.get(index)
        evidence_id = str(cue.get("style_evidence_id") or "")
        accepted_visual_identity = str(accepted.get("source_visual_event_identity") or "") if isinstance(accepted, Mapping) else ""
        if accepted_visual_identity:
            candidates = events_by_visual_identity.get(accepted_visual_identity, [])
            evidence_count = raw_visual_identity_counts.get(accepted_visual_identity, 0)
        else:
            candidates = events.get(evidence_id, [])
            evidence_count = raw_id_counts.get(evidence_id, 0)
        if (
            (not accepted_visual_identity and not evidence_id)
            or evidence_count != 1
            or not isinstance(style, Mapping)
            or style.get("style_authority") != "visual_observed"
            or len(candidates) != 1
        ):
            if isinstance(accepted, Mapping):
                raise StandaloneTextplusError("accepted motion style evidence is missing or ambiguous")
            continue

        event = candidates[0]
        evidence_id = str(event.get("id") or evidence_id)
        raw = event.get("raw") if isinstance(event.get("raw"), Mapping) else {}
        match = raw.get("match") if isinstance(raw.get("match"), Mapping) else {}
        source_ids = {
            _source_cue_id(value)
            for value in (cue.get("source_cue_ids") or cue.get("semantic_reference_ids") or [])
        }
        if (
            match.get("reason") != "accepted"
            or _source_cue_id(event.get("cue_id")) not in source_ids
        ):
            if isinstance(accepted, Mapping):
                raise StandaloneTextplusError("accepted motion does not match current visual evidence")
            continue

        duration_frames = int(cue.get("duration_frames") or 0)
        base_size = style.get("textplus_size")
        if isinstance(accepted, Mapping):
            keyframes = accepted.get("keyframes")
            if (
                accepted.get("authority") != "visual_observed"
                or (
                    accepted_visual_identity
                    and (
                        str(cue.get("visual_event_identity") or "") != accepted_visual_identity
                        or str(raw.get("visual_event_identity") or "") != accepted_visual_identity
                    )
                )
                or (not accepted_visual_identity and accepted.get("source_evidence_id") != evidence_id)
                or accepted.get("source_type") != "scale"
                or accepted.get("property") != "Size"
                or not isinstance(base_size, (int, float))
                or isinstance(base_size, bool)
                or base_size <= 0
                or not isinstance(keyframes, list)
                or len(keyframes) != 2
                or [int(row.get("frame", -1)) for row in keyframes if isinstance(row, Mapping)]
                != [0, duration_frames - 1]
                or [float(row.get("relative_time", -1)) for row in keyframes if isinstance(row, Mapping)]
                != [0.0, 1.0]
                or any(
                    not isinstance(row.get("value"), (int, float))
                    or isinstance(row.get("value"), bool)
                    or float(row["value"]) <= 0
                    for row in keyframes
                    if isinstance(row, Mapping)
                )
            ):
                raise StandaloneTextplusError("accepted motion authority is invalid")
            cue["animation_authority"] = {
                "authority": "visual_observed",
                "source_evidence_id": evidence_id,
                "source_type": "scale",
                "property": "Size",
                "keyframes": [
                    {
                        "frame": int(keyframe["frame"]),
                        "relative_time": float(keyframe["relative_time"]),
                        "value": float(keyframe["value"]),
                    }
                    for keyframe in keyframes
                ],
            }
            if accepted_visual_identity:
                cue["animation_authority"]["source_visual_event_identity"] = accepted_visual_identity
            attached += 1
            continue

        if not isinstance(raw.get("animation"), Mapping) or raw["animation"].get("detected") is not True:
            continue
        normalized, _failure = animation_normalizer.normalize_animation_event(
            dict(raw), {"duration_frames": duration_frames, "base_size": 1.0}
        )
        if not normalized or normalized.get("animation_type") not in {"slide", "scale"}:
            continue

        property_name = "Center" if normalized["animation_type"] == "slide" else "Size"
        value_name = "center_offset" if property_name == "Center" else "size_multiplier"
        if property_name == "Size" and (
            not isinstance(base_size, (int, float)) or isinstance(base_size, bool) or base_size <= 0
        ):
            continue
        keyframes = [
            {
                "frame": int(keyframe["frame"]),
                "relative_time": float(keyframe["relative_time"]),
                "value": (
                    keyframe[value_name]
                    if property_name == "Center"
                    else float(base_size) * float(keyframe[value_name])
                ),
            }
            for keyframe in normalized.get("keyframes", [])
            if 0 <= int(keyframe.get("frame", -1)) < duration_frames and value_name in keyframe
        ]
        if len(keyframes) != int(normalized.get("target_keyframe_count") or 0):
            continue

        cue["animation_authority"] = {
            "authority": "visual_observed",
            "source_evidence_id": evidence_id,
            "source_type": normalized["animation_type"],
            "property": property_name,
            "keyframes": keyframes,
        }
        attached += 1
    return attached


def _recover_semantic_display_coverage(cues, base_cues, style_data, unrendered, fps):
    """Account for actual display text, not just linked semantic IDs.

    Keep source-backed visual owners, including supported spelling variants.
    Missing speech becomes an explicitly provisional transcript fallback, not
    new source visual evidence. An already visible identical word may satisfy
    an overlapping speech reference without creating a duplicate title.
    """
    import re
    from collections import Counter

    def words(value):
        return re.findall(r"\w+(?:['’]\w+)*", str(value or "").casefold().replace("’", "'"))

    def key(value):
        return "".join(words(value))

    def refs(cue):
        return list(dict.fromkeys(str(i) for i in (cue.get("semantic_reference_ids") or cue.get("source_cue_ids") or [])))

    def window(cue):
        return int(cue["start_frame"]), int(cue["end_frame"])

    def overlaps(a, b):
        return min(window(a)[1], window(b)[1]) > max(window(a)[0], window(b)[0])

    originals = {str(c["id"]): c for c in base_cues}
    events = {e["event_id"]: e for e in style_data.get("caption_style_events") or [] if e.get("event_id")}
    covered, alternatives, edits = set(), [], []
    for cue in cues:
        ids = [i for i in refs(cue) if i in originals]
        if not ids:
            continue
        source = [str(originals[i]["text"]) for i in ids]
        expected = " ".join(source)
        text = str(cue["text"])
        # Repair only a separator disagreement with matching characters and
        # direct evidence for the punctuation-free read. Never strip genuine
        # source punctuation or change a supported abbreviation/correction.
        event = events.get(cue.get("style_evidence_id"), {})
        if (len(ids) > 1 and len(words(expected)) == len(ids)
                and key(text) == key(expected) and not cue.get("accepted_motion_authority")
                and re.search(r"\w[.,:;!?]+\w", text)
                and not re.search(r"\w[.,:;!?]+\w", expected)):
            reads = {round(float(o["timestamp"])*fps) for o in event.get("observations") or []
                     if o.get("observation_provenance") == "accepted_direct"
                     and isinstance(o.get("timestamp"), (int,float))
                     and window(cue)[0] <= round(float(o["timestamp"])*fps) < window(cue)[1]
                     and key(o.get("text")) == key(text)
                     and not re.search(r"\w[.,:;!?]+\w", str(o.get("text") or ""))}
            chars = [c for c in text if c.isalnum() or c in "'’_"]
            if len(reads) >= 2 and len(chars) == sum(len(key(s)) for s in source):
                # Preserve observed case per character, replace only separators.
                # Do not split Unicode casefold expansions at guessed boundaries.
                parts, offset = [], 0
                for word in source:
                    end = offset + len(key(word))
                    parts.append("".join(chars[offset:end]))
                    offset = end
                corrected = " ".join(parts) + (text[-1] if text[-1] in ".,!?:;" else "")
                cue["text"] = corrected
                edits.append({"id": cue["id"], "before": text, "after": corrected,
                              "basis": "transcript_boundaries_and_direct_separator_disagreement"})
                text = corrected
        if key(text) == key(expected):
            covered.update(ids)
            continue
        # A visual phrase can share references across independently displayed
        # members. Match each actual word, not every reference on every member.
        remaining = Counter(words(text))
        for i in sorted(ids, key=lambda i: (not overlaps(cue, originals[i]),
                    abs(window(cue)[0]-window(originals[i])[0]), ids.index(i))):
            tokens = Counter(words(originals[i]["text"]))
            if tokens and all(remaining[t] >= n for t,n in tokens.items()):
                covered.add(i)
                remaining.subtract(tokens)
        # Preserve already accepted visual spelling corrections (e.g. "did it.")
        # and observed contractions. Report these as alternatives, not exact words.
        if len(ids) == 1 and ids[0] not in covered and cue.get("timing_authority") == "visual_primary":
            if (cue.get("direct_phrase_text_authority") or cue.get("display_text_authority")
                    or (key(event.get("observed_text")) == key(text)
                        and any(key(o.get("text")) == key(text) for o in event.get("observations") or []))):
                alternatives.append({"semantic_id": ids[0], "source": source[0], "display": text, "id": cue["id"]})
                covered.add(ids[0])

    # Preserve the accepted duplicate-display policy, but verify the actual word
    # and temporal intersection instead of trusting the old disposition alone.
    duplicate_ids = {str(i) for row in unrendered if row.get("reason") == "overlapping_observed_word_owns_display"
                     for i in row.get("semantic_ids") or []}
    shared = []
    for i in originals:
        if i in covered:
            continue
        source = originals[i]
        owners = [c for c in cues if (i in refs(c) or i in duplicate_ids)
                  and c.get("timing_authority") == "visual_primary"
                  and key(c["text"]) == key(source["text"]) and overlaps(c, source)]
        if owners:
            owner = min(owners, key=lambda c: (abs(window(c)[0]-window(source)[0]), str(c["id"])))
            # Keep visual identity/window; associate the already visible word.
            if i not in refs(owner):
                owner["semantic_reference_ids"] = [*refs(owner), i]
            covered.add(i)
            shared.append({"semantic_id": i, "owner": owner["id"]})

    restored = []
    existing_ids = {str(c["id"]) for c in cues}
    for i, original in originals.items():
        if i in covered:
            continue
        start, end = window(original)
        if end <= start:
            end = start+1
        identifier = i if i not in existing_ids else "semantic_fallback_"+i
        # No visual ownership, inferred motion, or position is inherited.
        fallback = {**original, "id": identifier, "source_cue_ids": [i],
                    "semantic_reference_ids": [i], "timing_authority": "transcript_fallback",
                    "semantic_coverage_fallback": True, "position_mode": "fallback_center",
                    "start_frame": start, "end_frame": end, "start": start/fps, "end": end/fps,
                    "duration_frames": end-start, "duration": (end-start)/fps,
                    "animation_application_skip_reason": "semantic_coverage_provisional_fallback"}
        cues.append(fallback)
        existing_ids.add(identifier)
        restored.append({"semantic_id": i, "id": identifier, "text": fallback["text"], "window": [start,end]})
        covered.add(i)
    cues.sort(key=lambda c:(int(c["start_frame"]),int(c["end_frame"]),str(c["id"])))
    return {"source_count": len(originals), "accounted_count": len(covered),
            "missing_ids": [i for i in originals if i not in covered],
            "provisional_fallbacks": restored, "observed_text_alternatives": alternatives,
            "shared_visible_words": shared, "separator_corrections": edits}


def prepare_textplus_authority(
    generic: Mapping[str, object],
    style_data: Mapping[str, object],
    lifecycle: Mapping[str, object] | None = None,
) -> dict[str, object]:
    if generic.get("success") is not True or generic.get("schema") != "generic_edit_commands":
        raise StandaloneTextplusError("generic command authority is invalid")
    fps = canonical.extract_fps(dict(generic), fallback=24.0)
    raw_cues, source_info = canonical.extract_subtitle_cues(dict(generic), source="subtitle_clips", fps=fps)
    generic_ids = [str(row.get("subtitle_id") or "") for row in generic.get("subtitle_clips", []) if isinstance(row, dict)]
    if len(raw_cues) != len(generic_ids) or not raw_cues:
        raise StandaloneTextplusError("generic captions are missing or malformed")
    base_cues = canonical.enforce_timing_rules(raw_cues, fps=fps, min_duration_frames=1, prevent_overlap=True)
    authority_cues, caption_authority = derive_caption_authority(base_cues, style_data, fps)
    expected_ids = [str(row["id"]) for row in authority_cues]
    cues = canonical.enforce_timing_rules(authority_cues, fps=fps, min_duration_frames=1, prevent_overlap=True)

    lifecycle_info: dict[str, object] = {"enabled": False}
    phrase_style_donors: dict[str, dict[str, object]] = {}
    overlap_pair_count = 0
    if lifecycle is not None:
        try:
            cues, lifecycle_info = canonical.apply_caption_lifecycle_plan(cues, dict(lifecycle), fps=fps, base_lane=1)
        except ValueError as error:
            raise StandaloneTextplusError(str(error)) from error
        overlap_pair_count = _authority_overlap_pairs(cues, lifecycle)
        compositions = lifecycle.get("visual_compositions")
        if compositions is not None:
            if not isinstance(compositions, list):
                raise StandaloneTextplusError("visual composition authority must be a list")
            semantic_cues = list(cues)
            visual_cues, visual_info = render_visual_compositions(compositions, generic_ids, fps, style_data)
            # OCR sometimes joins adjacent spoken words into one persistent
            # visual region (e.g. a word immediately followed by a number).
            # Use that region only when repeated exact source reads support the
            # combined text and the competing next-word title is a one-frame
            # OCR misread, not an independently observed styled caption.
            import re

            transcript = [row for row in generic.get("subtitle_clips") or [] if isinstance(row, Mapping)]
            word_positions = {str(row.get("subtitle_id")): i for i, row in enumerate(transcript)}
            events_by_visual = {
                str(row.get("visual_event_identity")): row
                for row in style_data.get("caption_style_events") or []
                if isinstance(row, Mapping) and row.get("visual_event_identity")
            }
            def compact(value: object) -> str:
                return re.sub(r"[^\w]", "", str(value or "").casefold())

            compact_phrase_ids: list[str] = []
            remove_weak_visual_ids: set[str] = set()
            for visual in visual_cues:
                ids = visual.get("semantic_reference_ids") or []
                if (visual.get("timing_authority") != "visual_primary"
                        or len(ids) != 1 or visual.get("accepted_motion_authority")):
                    continue
                position = word_positions.get(str(ids[0]))
                event = events_by_visual.get(str(visual.get("visual_event_identity") or ""))
                if (position is None or not isinstance(event, Mapping)
                        or (event.get("match") or {}).get("reason") != "accepted"
                        or (event.get("animation") or {}).get("detected")):
                    continue
                samples = [row for row in event.get("observations") or []
                           if isinstance(row, Mapping) and isinstance(row.get("timestamp"), (float, int))]
                if len(samples) < 3 or max(row["timestamp"] for row in samples) - min(row["timestamp"] for row in samples) < 0.15:
                    continue
                observed = compact(event.get("observed_text"))
                if not observed or sum(compact(row.get("text")) == observed for row in samples) < 3:
                    continue
                if compact(visual["text"]) == observed:
                    continue
                for length in (2, 3):
                    section = transcript[position:position + length]
                    if len(section) != length or compact("".join(str(row.get("text") or "") for row in section)) != observed:
                        continue
                    extension = [str(row.get("subtitle_id")) for row in section[1:]]
                    weak: list[dict[str, object]] = []
                    for identifier in extension:
                        owners = [row for row in visual_cues
                                  if row is not visual and (row.get("semantic_reference_ids") or []) == [identifier]]
                        if len(owners) != 1:
                            break
                        owner = owners[0]
                        source = events_by_visual.get(str(owner.get("visual_event_identity") or ""))
                        observations = source.get("observations") if isinstance(source, Mapping) else None
                        if (owner.get("accepted_motion_authority") or not isinstance(observations, list)
                                or len(observations) != 1 or not isinstance(observations[0], Mapping)
                                or _source_word_agreement(str(owner["text"]), str(observations[0].get("text") or "")) >= 0.80):
                            break
                        weak.append(owner)
                    if len(weak) != len(extension):
                        continue
                    # Restore word boundaries visible in the source's continuous
                    # OCR box, without adding transcript punctuation not observed.
                    visible_words = [re.sub(r"[^\w'’]+$", "", str(row.get("text") or "")) for row in section]
                    source_text = str(event.get("observed_text") or "")
                    if source_text and source_text[-1] in ".,!?":
                        visible_words[-1] += source_text[-1]
                    visual["text"] = " ".join(visible_words)
                    visual["semantic_reference_ids"] = [str(row["subtitle_id"]) for row in section]
                    visual["source_cue_ids"] = list(visual["semantic_reference_ids"])
                    visual["source_observed_phrase_state"] = True
                    visual["animation_application_skip_reason"] = "source_phrase_state_changed"
                    compact_phrase_ids.append(str(visual["id"]))
                    remove_weak_visual_ids.update(str(row["id"]) for row in weak)
                    break
            if remove_weak_visual_ids:
                visual_cues = [row for row in visual_cues if str(row["id"]) not in remove_weak_visual_ids]
            visual_info["source_compact_phrase_promoted_ids"] = compact_phrase_ids
            ownership = _visual_ownership_decisions(style_data)
            # Only remove a candidate when another source-backed token covers
            # its semantic reference. Otherwise leave its disposition unknown.
            ownership_removed = [row for row in visual_cues
                                 if row.get("style_evidence_id") in ownership
                                 and row.get("semantic_reference_ids")
                                 and any(other.get("style_evidence_id") in ownership[row["style_evidence_id"]]["owner_ids"]
                                         and other.get("style_evidence_id") not in ownership
                                         and other.get("semantic_reference_ids") == row.get("semantic_reference_ids")
                                         for other in visual_cues)]
            removed_ids = {row["id"] for row in ownership_removed}
            visual_cues = [row for row in visual_cues if row["id"] not in removed_ids]
            visual_info["visual_ownership_dispositions"] = [
                {"id": row["id"], "event_id": row["style_evidence_id"],
                 "text": row["text"], "semantic_ids": row["semantic_reference_ids"],
                 **ownership[row["style_evidence_id"]]} for row in ownership_removed
            ]
            visual_cues, source_reconciliation = _reconcile_source_visual_instances(visual_cues, style_data, fps)
            # A direct OCR region may contain several consecutive spoken words,
            # even when the lifecycle planner assigned only its first word.
            # Recover that source state only when the other word owners are
            # absent or demonstrably unrelated OCR reads, not separate styles.
            expanded_source_phrases: list[str] = []
            unrelated_visual_ids: set[str] = set()
            early_visual_states: list[dict[str, object]] = []
            for visual in list(visual_cues):
                semantic_ids = visual.get("semantic_reference_ids") or []
                if (visual.get("timing_authority") != "visual_primary" or len(semantic_ids) != 1
                        or visual.get("source_observed_phrase_state")
                        or visual.get("accepted_motion_authority")):
                    continue
                index = word_positions.get(str(semantic_ids[0]))
                event = events_by_visual.get(str(visual.get("visual_event_identity") or ""))
                if (index is None or not isinstance(event, Mapping)
                        or (event.get("match") or {}).get("reason") != "accepted"
                        or (event.get("animation") or {}).get("detected")):
                    continue
                source_text = str(event.get("observed_text") or "")
                source_words = re.findall(r"\w+(?:['’]\w+)*", source_text.casefold())
                if not 2 <= len(source_words) <= 5:
                    continue
                section = transcript[index:index + len(source_words)]
                if (len(section) != len(source_words)
                        or [re.findall(r"\w+(?:['’]\w+)*", str(row.get("text") or "").casefold())
                            for row in section] != [[word] for word in source_words]
                        or compact(visual["text"]) != compact(section[0].get("text"))):
                    continue
                direct = sorted(float(row["timestamp"]) for row in event.get("observations") or []
                                if isinstance(row, Mapping)
                                and isinstance(row.get("timestamp"), (float, int))
                                and row.get("tracklet_id") == event.get("visual_event_identity")
                                and compact(row.get("text")) == compact(source_text)
                                and (row.get("composition") or {}).get("tracklet_ids")
                                == [event.get("visual_event_identity")])
                if len(direct) < 3 or direct[-1] - direct[0] < 0.15:
                    continue
                state_start = max(int(visual["start_frame"]), round(direct[0] * fps))
                state_end = min(int(visual["end_frame"]),
                                round(min(float(event["end"]), direct[-1] + 0.1) * fps))
                if state_end - state_start < 2:
                    continue
                extension = [str(row.get("subtitle_id")) for row in section[1:]]
                incompatible: list[dict[str, object]] = []
                for word_id in extension:
                    owners = [cue for cue in visual_cues if cue is not visual
                              and word_id in (cue.get("semantic_reference_ids") or [])]
                    if len(owners) > 1:
                        break
                    if not owners:
                        continue  # Transcript fallback is built later.
                    owner = owners[0]
                    other = events_by_visual.get(str(owner.get("visual_event_identity") or ""))
                    samples = other.get("observations") if isinstance(other, Mapping) else None
                    if (owner.get("accepted_motion_authority") or not isinstance(samples, list)
                            or not samples or any(_source_word_agreement(str(owner["text"]),
                                           str(sample.get("text") or "")) >= 0.50
                                           for sample in samples if isinstance(sample, Mapping))):
                        break  # An independently observed word stays separate.
                    incompatible.append(owner)
                else:
                    if state_start > int(visual["start_frame"]):
                        # Preserve the earlier spoken single-word state. Use
                        # its own earlier observed visual identity if available.
                        first_id = str(semantic_ids[0])
                        earlier = [row for row in style_data.get("caption_style_events") or []
                                   if isinstance(row, Mapping)
                                   and _source_cue_id((row.get("semantic_reference") or {}).get("cue_id")) == first_id
                                   and float(row.get("start") or 0) < direct[0]
                                   and any(compact(sample.get("text")) == compact(visual["text"])
                                           for sample in row.get("observations") or []
                                           if isinstance(sample, Mapping))]
                        if not earlier:
                            continue  # Never invent the geometry of a lead-in.
                        donor = max(earlier, key=lambda row: float(row.get("start") or 0))
                        lead = dict(visual)
                        lead["id"] = str(visual["id"]) + "_source_lead"
                        lead["end_frame"] = state_start
                        lead["end"] = state_start / fps
                        lead["duration_frames"] = state_start - int(lead["start_frame"])
                        lead["duration"] = lead["duration_frames"] / fps
                        lead["visual_event_identity"] = str(donor["visual_event_identity"])
                        lead["style_evidence_id"] = str(donor["event_id"])
                        lead["raw"] = {**(lead.get("raw") or {}), "timeline_end_frame": state_start}
                        lead["animation_application_skip_reason"] = "source_phrase_state_changed"
                        early_visual_states.append(lead)
                    visual.update(text=" ".join(re.sub(r"[^\w'’]+$", "", str(row.get("text") or ""))
                                                 for row in section),
                                  semantic_reference_ids=[str(row["subtitle_id"]) for row in section],
                                  source_cue_ids=[str(row["subtitle_id"]) for row in section],
                                  start_frame=state_start, end_frame=state_end,
                                  start=state_start / fps, end=state_end / fps,
                                  duration_frames=state_end - state_start,
                                  duration=(state_end - state_start) / fps,
                                  raw={**(visual.get("raw") or {}), "timeline_start_frame": state_start,
                                       "timeline_end_frame": state_end},
                                  source_observed_phrase_state=True,
                                  animation_application_skip_reason="source_phrase_state_changed")
                    expanded_source_phrases.append(str(visual["id"]))
                    unrelated_visual_ids.update(str(owner["id"]) for owner in incompatible)
            if unrelated_visual_ids or early_visual_states:
                visual_cues = ([row for row in visual_cues
                                if str(row["id"]) not in unrelated_visual_ids]
                               + early_visual_states)
            visual_info["exact_multitoken_source_promotions"] = expanded_source_phrases
            visual_info["unrelated_visual_owners_suppressed"] = sorted(unrelated_visual_ids)
            visual_info["source_reconciliation"] = source_reconciliation
            visual_info["render_token_count"] = len(visual_cues)
            visual_info["semantic_reference_occurrence_count"] = sum(
                len(cue.get("semantic_reference_ids") or []) for cue in visual_cues
            )
            visual_info["semantic_reference_distinct_count"] = len({
                semantic_id for cue in visual_cues
                for semantic_id in cue.get("semantic_reference_ids") or []
            })
            referenced = {
                semantic_id
                for cue in visual_cues
                for semantic_id in cue.get("semantic_reference_ids") or []
            }
            absent_ids: list[str] = []
            fallback_cues: list[dict[str, object]] = []
            for semantic_cue in semantic_cues:
                source_ids = [str(value) for value in semantic_cue.get("source_cue_ids") or []]
                timing_authority = str(semantic_cue.get("timing_authority") or "")
                absent_source_ids = [semantic_id for semantic_id in source_ids if semantic_id not in referenced]
                for semantic_id in source_ids:
                    if semantic_id in referenced:
                        continue
                    absent_ids.append(semantic_id)
                    if timing_authority != "transcript_fallback":
                        raise StandaloneTextplusError(
                            "semantic fallback disposition is unresolved: " + semantic_id
                        )
                if absent_source_ids:
                    if len(absent_source_ids) != len(source_ids):
                        raise StandaloneTextplusError("semantic cue is only partially represented visually")
                    fallback_cues.append(dict(semantic_cue))
            for cue in visual_cues:
                cue["source_cue_ids"] = []
            cues = sorted(
                [*visual_cues, *fallback_cues],
                key=lambda cue: (
                    int(cue.get("start_frame") or 0),
                    int(cue.get("end_frame") or 0),
                    str(cue.get("id") or ""),
                ),
            )
            # Direct source observations take priority over a transcript-only
            # word sequence when the whole phrase was visibly persistent.
            cues, visual_phrase_ids = _prefer_source_visible_phrases(cues, style_data, fps)
            visual_info["source_visual_phrase_promoted_ids"] = visual_phrase_ids
            cues, expanded_states = _project_observed_phrase_states(cues, style_data, generic, fps)
            visual_info["source_observed_phrase_state_ids"] = expanded_states
            # Otherwise suppress unanchored OCR segment echoes.
            cues, phrase_echo_ids, phrase_style_donors = _suppress_unanchored_phrase_echoes(cues)
            visual_info["omitted_segment_echo_ids"].extend(phrase_echo_ids)
            cues, grouped_fallback_words = _group_rapid_transcript_fallbacks(cues, fps)
            visual_info["grouped_rapid_fallback_word_count"] = grouped_fallback_words
            visual_info["exclusive_phrase_handoffs_trimmed"] = _trim_exclusive_phrase_handoffs(
                cues, style_data, fps
            )
            cues, display_state_info = _restore_observed_display_states(cues, style_data, fps)
            visual_info.update(display_state_info)
            cues, lifecycle_reconciliation = _reconcile_visual_lifecycle(cues, style_data, generic, fps)
            visual_info["visual_lifecycle_reconciliation"] = lifecycle_reconciliation
            cues, unrendered = _enforce_visual_text_priority(cues, style_data, fps)
            cues, phrase_text_recovery = _recover_direct_phrase_text(cues, style_data, generic, fps, ownership)
            visual_info["direct_phrase_text_recovery"] = phrase_text_recovery
            visual_info["observed_fallback_state_recovery"] = _recover_observed_fallback_states(
                cues, style_data, fps, ownership)
            visual_info["inferred_cut_tail_trims"] = _trim_inferred_cut_tails(cues, style_data, generic, fps)
            cues.sort(key=lambda c: (int(c["start_frame"]), int(c["end_frame"]), str(c["id"])))
            for row in list(cues):
                if row.get("style_evidence_id") not in ownership:
                    continue
                if not any(other is not row and other.get("style_evidence_id") in ownership[row["style_evidence_id"]]["owner_ids"]
                           and other.get("style_evidence_id") not in ownership
                           and row.get("semantic_reference_ids")
                           and other.get("semantic_reference_ids") == row.get("semantic_reference_ids") for other in cues):
                    continue
                cues.remove(row)
                unrendered.append({"id": row["id"], "text": row["text"],
                                   "window": [row["start_frame"], row["end_frame"]],
                                   "semantic_ids": row["semantic_reference_ids"],
                                   "reason": ownership[row["style_evidence_id"]]["reason"]})

            # The competing larger display can itself be a logo/title. Speech
            # correspondence alone does not establish spoken-caption ownership.
            unresolved_owners = {event_id for decision in ownership.values()
                                 if decision["status"] == "likely_scene_text"
                                 for event_id in decision["owner_ids"]}
            visual_info["visual_ownership_unresolved"] = [
                {"id": row["id"], "event_id": row.get("style_evidence_id"),
                 "text": row["text"], "status": "unknown",
                 "reason": "speech_related_display_not_proven_spoken_caption" if row.get("style_evidence_id") in unresolved_owners
                 else "no_independent_confirmed_replacement_owner"}
                for row in cues if row.get("style_evidence_id") in unresolved_owners
                or row.get("style_evidence_id") in ownership
            ]
            visual_info["unresolved_visual_text"] = unrendered
            visual_info["semantic_display_coverage"] = _recover_semantic_display_coverage(
                cues, base_cues, style_data, unrendered, fps)
            # If a generated lead and its promoted phrase merged, retain the
            # phrase's geometry authority under the surviving executable ID.
            promoted = set(expanded_states)
            for merge in [*display_state_info["merged_identical_visual_states"], *lifecycle_reconciliation["persistent_state_merges"]]:
                if merge["merged"] in promoted:
                    promoted.remove(merge["merged"])
                    promoted.add(merge["kept"])
            visual_info["source_observed_phrase_state_ids"] = sorted(promoted & {str(c["id"]) for c in cues})
            visual_info["render_token_count"] = sum(
                cue.get("timing_authority") == "visual_primary" for cue in cues
            )
            visual_info["semantic_reference_occurrence_count"] = sum(
                len(cue.get("semantic_reference_ids") or []) for cue in cues
                if cue.get("timing_authority") == "visual_primary"
            )
            visual_info["semantic_reference_distinct_count"] = len({
                semantic_id for cue in cues if cue.get("timing_authority") == "visual_primary"
                for semantic_id in cue.get("semantic_reference_ids") or []
            })
            referenced = {
                semantic_id for cue in cues if cue.get("timing_authority") == "visual_primary"
                for semantic_id in cue.get("semantic_reference_ids") or []
            }
            absent_ids = [
                str(semantic_id) for cue in cues if cue.get("timing_authority") == "transcript_fallback"
                for semantic_id in cue.get("source_cue_ids") or []
            ]
            # Visual and transcript fallback cues originally carry *different*
            # index namespaces; they must be unique before style/placement lookup.
            for index, cue in enumerate(cues, 1):
                cue["index"] = index
            unrendered_ids = {str(i) for row in unrendered for i in row["semantic_ids"]} - referenced - set(absent_ids)
            semantic_execution_ids = [
                semantic_id for semantic_id in generic_ids
                if semantic_id in referenced or semantic_id in absent_ids or semantic_id in unrendered_ids
            ]
            if semantic_execution_ids != generic_ids:
                raise StandaloneTextplusError("semantic ledger order/cardinality changed")
            visual_info["semantic_coverage_exact"] = not unrendered_ids
            canonical.allocate_caption_lanes(cues, base_lane=1)
            lifecycle_info = {
                **lifecycle_info,
                "visual_compositions": visual_info,
                "semantic_ledger": {
                    "ids": list(generic_ids),
                    "count": len(generic_ids),
                    "exactly_once": True,
                    "visual_reference_occurrence_count": visual_info["semantic_reference_occurrence_count"],
                    "visual_reference_distinct_count": visual_info["semantic_reference_distinct_count"],
                    "fallback_count": len(absent_ids),
                    "fallback_ids": absent_ids,
                    "unrendered_ids": [i for i in generic_ids if i in unrendered_ids],
                },
            }
            expected_ids = [str(cue["id"]) for cue in cues]

    metrics = validate_caption_cues(cues, expected_ids)
    metrics["all_interval_overlap_pair_count"] = metrics.pop("overlap_pair_count")
    metrics["overlap_pair_count"] = overlap_pair_count
    if lifecycle_info.get("visual_compositions"):
        metrics.update(lifecycle_info["visual_compositions"])
    if lifecycle_info.get("semantic_ledger"):
        metrics.update({
            "semantic_ledger_count": lifecycle_info["semantic_ledger"]["count"],
            "semantic_ledger_exactly_once": lifecycle_info["semantic_ledger"]["exactly_once"],
            "semantic_fallback_count": lifecycle_info["semantic_ledger"]["fallback_count"],
        })
    source_text = {str(cue.get("id")): canonical.norm_text(cue.get("text")) for cue in raw_cues}
    casing_differences = [
        {"cue_id": coverage[0], "generic": source_text[coverage[0]], "output": output}
        for cue in cues
        for coverage in [list(cue.get("source_cue_ids") or [])]
        for output in [canonical.norm_text(cue.get("text"))]
        if (
            len(coverage) == 1
            and source_text[coverage[0]] != output
            and canonical.normalize_semantic_caption_text(source_text[coverage[0]])
            == canonical.normalize_semantic_caption_text(output)
        )
    ]
    metrics.update({
        "dropped_semantic_words": 0,
        "added_semantic_words": 0,
        "casing_difference_count": len(casing_differences),
        "casing_differences": casing_differences,
        "lifecycle_timing_change_count": int(lifecycle_info.get("lifecycle_differs_from_transcript_count", 0)),
    })

    effective_style_data = dict(style_data)
    recovery_events = lifecycle.get("source_visible_recovery_events") if lifecycle else None
    if recovery_events:
        if not isinstance(recovery_events, list) or not all(isinstance(row, Mapping) for row in recovery_events):
            raise StandaloneTextplusError("source-visible recovery style evidence is malformed")
        effective_style_data["caption_style_events"] = [
            *(style_data.get("caption_style_events") or []),
            *recovery_events,
        ]
    style = canonical.extract_style_contract(effective_style_data, profile_id="primary", overrides={})
    direct_styles, direct_style_count = resolve_visual_style_authority(cues, effective_style_data, fps)
    animation_authority_count = attach_visual_animation_authority(cues, effective_style_data, direct_styles, fps)
    heuristic_styles, style_info = canonical.assign_style_events_to_cues(
        [cue for cue in cues if int(cue.get("index") or 0) not in direct_styles],
        effective_style_data, style, {}, fps, enabled=True, match_window_sec=1.25, min_match_score=0.12
    )
    cue_styles = {**heuristic_styles, **direct_styles}
    # Grouped transcript-only phrases have no source-backed bounding box.
    # The source profile describes *individual* words, so avoid reusing its
    # enormous single-word font size for a multiword fallback composition.
    video_info = style_data.get("video_info") if isinstance(style_data.get("video_info"), Mapping) else {}
    frame_width = video_info.get("width")
    if isinstance(frame_width, (int, float)) and frame_width > 0:
        for cue in cues:
            if not (cue.get("fallback_phrase_member_ids") or cue.get("semantic_coverage_fallback")):
                continue
            idx = int(cue["index"])
            contract = dict(cue_styles.get(idx, style))
            text_chars = len(str(cue["text"]))
            safe_px = min(round(frame_width * 0.09), round(0.82 * frame_width / (0.58 * max(1, text_chars))))
            if cue.get("semantic_coverage_fallback"):
                # New provisional words must not become dominant source accents.
                frame_height = video_info.get("height")
                if isinstance(frame_height, (int, float)) and frame_height > 0:
                    safe_px = min(safe_px, round(frame_height * .065))
                contract["anchor"] = {"x": .5, "y": .5}
                contract.pop("placement", None)
            contract["font_size_px"] = min(int(contract["font_size_px"]), max(1, safe_px))
            contract.pop("textplus_size", None)
            contract["style_authority"] = ("semantic_coverage_provisional_fallback"
                                           if cue.get("semantic_coverage_fallback")
                                           else "safe_transcript_fallback_phrase")
            cue_styles[idx] = contract
            cue["position_mode"] = "fallback_center"
    # When a redundant source OCR phrase is suppressed, its *accepted* style
    # can still inform transcript words it represented. This is generic for
    # any Reel: no text, timestamps, identities or source video are altered.
    if phrase_style_donors:
        donor_styles: dict[str, dict[str, object]] = {}
        for donor_id, donor_cue in phrase_style_donors.items():
            # A donor is unanchored: resolve by its unique visual-event identity.
            probe = {**donor_cue, "index": 1}
            try:
                recovered, _ = resolve_visual_style_authority([probe], effective_style_data, fps)
            except StandaloneTextplusError:
                continue  # Unverified OCR style is not grounds for guessing.
            if 1 in recovered:
                donor_styles[donor_id] = recovered[1]
        for cue in cues:
            donor_id = str(cue.pop("_suppressed_phrase_style_donor", ""))
            idx = int(cue.get("index") or 0)
            if (donor_id in donor_styles and idx not in direct_styles
                    and cue.get("timing_authority") == "transcript_fallback"
                    and not cue.get("fallback_phrase_member_ids")):
                contract = dict(donor_styles[donor_id])
                contract["style_authority"] = "accepted_source_phrase_fallback"
                cue_styles[idx] = contract
                cue["position_mode"] = "detected_fcpx"
    metrics["accepted_source_phrase_fallback_style_count"] = sum(
        style.get("style_authority") == "accepted_source_phrase_fallback"
        for style in cue_styles.values()
    )
    video_info = style_data.get("video_info") if isinstance(style_data.get("video_info"), Mapping) else {}
    phrase_geometry_count = _apply_observed_phrase_geometry(
        cues, cue_styles, effective_style_data,
        (lifecycle_info.get("visual_compositions") or {}).get("source_observed_phrase_state_ids") or [],
    )
    metrics["source_observed_phrase_geometry_count"] = phrase_geometry_count
    static_style_count = apply_static_style_authority(cues, cue_styles, video_info.get("width"))
    metrics["adjacent_observed_phrase_alignment_count"] = _center_adjacent_observed_phrase_titles(
        cues, cue_styles,
        (lifecycle_info.get("visual_compositions") or {}).get("source_observed_phrase_state_ids") or [],
    )
    attach_independent_style_evidence_contract(cues, cue_styles)
    for contract in [style, *cue_styles.values()]:
        _ensure_textplus_size(contract, video_info.get("width"))
    # Resolve layout only after ownership, text recovery and lifecycle reconciliation.
    # The legacy visual_composition_id is an interval cluster, not a spatial group.
    # Multiple observed layout states can reference the same editable cue.
    from scripts.standalone.video_cloner_composition_relationships import infer_coupled_layouts
    unresolved = {str(row["id"]) for row in (lifecycle_info.get("visual_compositions") or {}).get("visual_ownership_unresolved", [])}
    layout_members = [
        {"id": str(cue["id"]), "event_id": cue.get("style_evidence_id"),
         "visual_event_identity": cue.get("visual_event_identity"),
         "text": cue["text"], "style_ref": cue.get("style_ref"),
         "window": [cue["start_frame"], cue["end_frame"]],
         "semantic_ids": cue.get("semantic_reference_ids") or cue.get("source_cue_ids") or []}
        for cue in cues if cue.get("timing_authority") == "visual_primary"
        and cue.get("style_evidence_id") and str(cue["id"]) not in unresolved
    ]
    coupled_layouts = infer_coupled_layouts(
        layout_members, effective_style_data.get("caption_style_events") or [],
        [video_info.get("width"), video_info.get("height")], video_info.get("fps"), fps,
    )
    return {
        "fps": fps,
        "cues": cues,
        "coupled_layouts": coupled_layouts,
        "style": style,
        "cue_styles": cue_styles,
        "caption_source": source_info,
        "caption_authority": caption_authority,
        "caption_lifecycle": lifecycle_info,
        "visual_compositions": lifecycle.get("visual_compositions") if lifecycle else None,
        "caption_metrics": metrics,
        "style_event_matches": int(style_info.get("matched_cue_count", 0)) + direct_style_count,
        "animation_authority_count": animation_authority_count,
        "static_style_authority_count": static_style_count,
    }


def compile_textplus(
    generic_path: str | Path,
    caption_style_path: str | Path,
    output_fcpxml: str | Path,
    report_path: str | Path,
    lifecycle_path: str | Path | None = None,
    timeline_name: str | None = None,
) -> dict[str, object]:
    generic_file, generic = _read(generic_path, "generic commands")
    style_file, style_data = _read(caption_style_path, "caption style")
    lifecycle_file: Path | None = None
    lifecycle: dict | None = None
    if lifecycle_path is not None:
        lifecycle_file, lifecycle = _read(lifecycle_path, "caption lifecycle authority")
    prepared = prepare_textplus_authority(generic, style_data, lifecycle)
    fps = float(prepared["fps"])
    cues = prepared["cues"]
    style = prepared["style"]
    cue_styles = prepared["cue_styles"]
    name = timeline_name or f"{generic.get('video_id', generic_file.stem)}_standalone_textplus"
    xml = canonical.build_caption_only_fcpxml(
        cues, style, cue_styles, fps, 1080, 1920, name, "VC Caption", "1.10",
        canonical.DEFAULT_BASIC_TITLE_UID, 1, "reset", 0.0, 0.0,
    )
    xml_bytes = xml.encode("utf-8")
    root = ET.fromstring(xml_bytes)
    titles = root.findall(".//title")
    if len(titles) != len(cues):
        raise StandaloneTextplusError("canonical Text+ output dropped captions")

    output = Path(output_fcpxml).expanduser().resolve()
    report_file = Path(report_path).expanduser().resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_bytes(xml_bytes)
    report: dict[str, object] = {
        "schema": REPORT_SCHEMA,
        "success": True,
        "video_id": generic.get("video_id"),
        "inputs": {
            "generic": str(generic_file),
            "generic_sha256": _sha256_bytes(generic_file.read_bytes()),
            "caption_style": str(style_file),
            "caption_style_sha256": _sha256_bytes(style_file.read_bytes()),
            "caption_lifecycle": str(lifecycle_file) if lifecycle_file else None,
            "caption_lifecycle_sha256": _sha256_bytes(lifecycle_file.read_bytes()) if lifecycle_file else None,
        },
        "caption_source": prepared["caption_source"],
        "caption_authority": prepared["caption_authority"],
        "caption_lifecycle": prepared["caption_lifecycle"],
        "visual_compositions": prepared["visual_compositions"],
        "coupled_layouts": prepared["coupled_layouts"],
        "caption_metrics": prepared["caption_metrics"],
        "style_event_matches": prepared["style_event_matches"],
        "animation_authority_count": prepared["animation_authority_count"],
        "output": {"fcpxml": str(output), "sha256": _sha256_bytes(xml_bytes), "title_count": len(titles)},
        "canonical_textplus_compiler": str(Path(canonical.__file__).resolve()),
        "edit_operations_compiled": False,
        "resolve_invoked": False,
        "timeline_mutated": False,
        "save_project_invoked": False,
    }
    report_file.parent.mkdir(parents=True, exist_ok=True)
    report_file.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return report


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Compile standalone editable Text+ captions without edit operations or Resolve.")
    parser.add_argument("--generic", required=True)
    parser.add_argument("--caption-style", required=True)
    parser.add_argument("--caption-lifecycle-plan")
    parser.add_argument("--output-fcpxml", required=True)
    parser.add_argument("--report", required=True)
    parser.add_argument("--timeline-name")
    args = parser.parse_args(argv)
    try:
        report = compile_textplus(
            args.generic, args.caption_style, args.output_fcpxml, args.report,
            args.caption_lifecycle_plan, args.timeline_name,
        )
    except StandaloneTextplusError as error:
        print(json.dumps({"success": False, "error": str(error)}))
        return 1
    print(json.dumps(report, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
