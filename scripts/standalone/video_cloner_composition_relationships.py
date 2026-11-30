from __future__ import annotations

from collections import defaultdict
from itertools import combinations
from statistics import median
from typing import Iterable, Mapping, Sequence

import numpy as np


def _box(value: Sequence[int | float]) -> tuple[float, float, float, float]:
    if len(value) != 4:
        raise ValueError("bbox must contain x1, y1, x2, y2")
    x1, y1, x2, y2 = (float(item) for item in value)
    if x2 <= x1 or y2 <= y1:
        raise ValueError("bbox must have positive area")
    return x1, y1, x2, y2


def glyph_bounds(bbox: Sequence[int | float], mask: np.ndarray | None = None) -> tuple[float, float, float, float]:
    """Return source-space visible bounds, or the accepted bbox when no aligned mask exists."""
    x1, y1, x2, y2 = _box(bbox)
    if mask is None:
        return x1, y1, x2, y2
    value = np.asarray(mask, dtype=bool)
    rows, columns = np.where(value)
    if not len(rows):
        raise ValueError("glyph mask is empty")
    scale_x = (x2 - x1) / value.shape[1]
    scale_y = (y2 - y1) / value.shape[0]
    return (
        x1 + float(columns.min()) * scale_x,
        y1 + float(rows.min()) * scale_y,
        x1 + float(columns.max() + 1) * scale_x,
        y1 + float(rows.max() + 1) * scale_y,
    )


def mask_overlap_area(
    a_bbox: Sequence[int | float],
    a_mask: np.ndarray,
    b_bbox: Sequence[int | float],
    b_mask: np.ndarray,
) -> int:
    """Count common source pixels for equally scaled, integer-aligned masks."""
    ax1, ay1, ax2, ay2 = _box(a_bbox)
    bx1, by1, bx2, by2 = _box(b_bbox)
    left, top = int(max(ax1, bx1)), int(max(ay1, by1))
    right, bottom = int(min(ax2, bx2)), int(min(ay2, by2))
    if right <= left or bottom <= top:
        return 0
    a = np.asarray(a_mask, dtype=bool)
    b = np.asarray(b_mask, dtype=bool)
    if a.shape != (int(ay2 - ay1), int(ax2 - ax1)) or b.shape != (int(by2 - by1), int(bx2 - bx1)):
        raise ValueError("mask shape must match integer bbox dimensions")
    return int(np.logical_and(
        a[top - int(ay1):bottom - int(ay1), left - int(ax1):right - int(ax1)],
        b[top - int(by1):bottom - int(by1), left - int(bx1):right - int(bx1)],
    ).sum())


def _measurement(values: Sequence[float], height: float) -> dict[str, float]:
    center = float(median(values))
    return {
        "source_pixels": round(center, 6),
        "normalized_to_median_glyph_height": round(center / max(1.0, height), 6),
        "spread_source_pixels": round(float(max(values) - min(values)), 6),
    }


def _relation(
    a: str,
    b: str,
    kind: str,
    frames: Sequence[int],
    *,
    measurement: dict[str, object] | None,
    authority: str,
    consistency: str,
    unresolved_reason: str | None = None,
) -> dict[str, object]:
    return {
        "source_identity": a,
        "target_identity": b,
        "relationship_type": kind,
        "measurement": measurement,
        "unit": "source_frame_pixels_and_dimensionless_normalization" if measurement else None,
        "observations": len(frames),
        "accepted_observations": len(frames),
        "supporting_frames": sorted(set(int(frame) for frame in frames)),
        "supporting_frame_count": len(set(frames)),
        "consistency": consistency,
        "authority": authority,
        "unresolved_reason": unresolved_reason,
    }


def infer_pair_relationships(
    a: str,
    b: str,
    observations: Iterable[Mapping[str, object]],
    *,
    physical_word: bool = False,
) -> list[dict[str, object]]:
    """Infer editor-neutral pair constraints from co-visible source geometry."""
    rows = sorted(observations, key=lambda row: int(row["frame"]))
    if not rows and not physical_word:
        return []
    frames = [int(row["frame"]) for row in rows]
    result = []
    if rows:
        result.append(_relation(
            a, b, "CO_VISIBLE", frames,
            measurement={"frame_count": len(set(frames))},
            authority="SOURCE_DERIVED", consistency="STATIC_RELATIONSHIP",
        ))
    if physical_word:
        result.append(_relation(
            a, b, "PHYSICAL_WORD_FRAGMENT", frames,
            measurement={"identities_merged": False}, authority="ACCEPTED_SOURCE_PROVEN",
            consistency="STATIC_RELATIONSHIP", unresolved_reason=None if rows else "no_shared_accepted_observation",
        ))
    if not rows:
        return result

    bounds = []
    exact = True
    for row in rows:
        a_mask = row.get("a_mask")
        b_mask = row.get("b_mask")
        exact &= a_mask is not None and b_mask is not None
        bounds.append((
            glyph_bounds(row["a_bbox"], a_mask),
            glyph_bounds(row["b_bbox"], b_mask),
            row,
        ))
    heights = [(abox[3] - abox[1] + bbox[3] - bbox[1]) / 2.0 for abox, bbox, _ in bounds]
    glyph_height = float(median(heights))
    baseline_offsets = [bbox[3] - abox[3] for abox, bbox, _ in bounds]
    baseline = _measurement(baseline_offsets, glyph_height)
    baseline_stable = baseline["spread_source_pixels"] <= max(2.0, glyph_height * 0.20)
    baseline_kind = "SAME_BASELINE" if abs(float(baseline["normalized_to_median_glyph_height"])) <= 0.20 else "BASELINE_OFFSET"
    result.append(_relation(
        a, b, baseline_kind, frames, measurement={
            **baseline,
            "semantics": "visible_glyph_bottom_alignment_proxy",
            "typographic_baseline_exact": False,
        },
        authority="SOURCE_SUPPORTED_VISUAL_BASELINE_PROXY" if exact else "ACCEPTED_BBOX_VISUAL_BASELINE_PROXY",
        consistency="STATIC_RELATIONSHIP" if baseline_stable else "ANIMATED_OR_TIME_VARYING_RELATIONSHIP",
    ))

    dx = [((bbox[0] + bbox[2]) - (abox[0] + abox[2])) / 2.0 for abox, bbox, _ in bounds]
    dy = [((bbox[1] + bbox[3]) - (abox[1] + abox[3])) / 2.0 for abox, bbox, _ in bounds]
    x_gaps = [max(0.0, max(abox[0], bbox[0]) - min(abox[2], bbox[2])) for abox, bbox, _ in bounds]
    y_gaps = [max(0.0, max(abox[1], bbox[1]) - min(abox[3], bbox[3])) for abox, bbox, _ in bounds]
    x_overlap = [
        max(0.0, min(abox[2], bbox[2]) - max(abox[0], bbox[0]))
        / max(1.0, min(abox[2] - abox[0], bbox[2] - bbox[0]))
        for abox, bbox, _ in bounds
    ]
    y_overlap = [
        max(0.0, min(abox[3], bbox[3]) - max(abox[1], bbox[1]))
        / max(1.0, min(abox[3] - abox[1], bbox[3] - bbox[1]))
        for abox, bbox, _ in bounds
    ]
    axis_gap = float(median(x_gaps)) - float(median(y_gaps))
    axis_overlap = float(median(y_overlap)) - float(median(x_overlap))
    horizontal = axis_overlap > 0 or (
        axis_overlap == 0
        and (axis_gap > 0 or (axis_gap == 0 and abs(float(median(dx))) >= abs(float(median(dy)))))
    )
    if horizontal:
        a_before_b = median(dx) >= 0
        gaps = [(bbox[0] - abox[2]) if a_before_b else (abox[0] - bbox[2]) for abox, bbox, _ in bounds]
        gap = _measurement(gaps, glyph_height)
        gap_stable = gap["spread_source_pixels"] <= max(2.0, glyph_height * 0.25)
        consistency = "STATIC_RELATIONSHIP" if gap_stable else "ANIMATED_OR_TIME_VARYING_RELATIONSHIP"
        left, right = (a, b) if a_before_b else (b, a)
        result.append(_relation(left, right, "LEFT_OF", frames, measurement=None, authority="SOURCE_DERIVED", consistency=consistency))
        result.append(_relation(left, right, "HORIZONTAL_GAP", frames, measurement={
            **gap,
            "semantics": "visible_glyph_edge_gap" if exact else "accepted_observation_bbox_edge_gap",
        }, authority="SOURCE_DERIVED_GLYPH_GEOMETRY" if exact else "PROVISIONAL_ACCEPTED_BBOX_PROXY", consistency=consistency))
    else:
        a_above_b = median(dy) >= 0
        gaps = [(bbox[1] - abox[3]) if a_above_b else (abox[1] - bbox[3]) for abox, bbox, _ in bounds]
        gap = _measurement(gaps, glyph_height)
        gap_stable = gap["spread_source_pixels"] <= max(2.0, glyph_height * 0.25)
        consistency = "STATIC_RELATIONSHIP" if gap_stable else "ANIMATED_OR_TIME_VARYING_RELATIONSHIP"
        above, below = (a, b) if a_above_b else (b, a)
        result.append(_relation(above, below, "ABOVE", frames, measurement=None, authority="SOURCE_DERIVED", consistency=consistency))
        result.append(_relation(above, below, "VERTICAL_GAP", frames, measurement={
            **gap,
            "semantics": "visible_glyph_edge_gap" if exact else "accepted_observation_bbox_edge_gap",
        }, authority="SOURCE_DERIVED_GLYPH_GEOMETRY" if exact else "PROVISIONAL_ACCEPTED_BBOX_PROXY", consistency=consistency))

    overlap_areas = []
    overlap_ratios = []
    front = []
    for abox, bbox, row in bounds:
        if row.get("overlap_area_px") is not None:
            area = int(row["overlap_area_px"])
            ratio = float(row.get("overlap_ratio") or 0.0)
        elif row.get("a_mask") is not None and row.get("b_mask") is not None:
            area = mask_overlap_area(row["a_bbox"], row["a_mask"], row["b_bbox"], row["b_mask"])
            smaller = min(int(np.asarray(row["a_mask"], dtype=bool).sum()), int(np.asarray(row["b_mask"], dtype=bool).sum()))
            ratio = area / max(1, smaller)
        else:
            area = 0
            ratio = 0.0
        overlap_areas.append(area)
        overlap_ratios.append(ratio)
        if row.get("front_identity") in (a, b):
            front.append(str(row["front_identity"]))
    positive = [index for index, area in enumerate(overlap_areas) if area > 0]
    if positive:
        persistent = len(positive) == len(rows)
        result.append(_relation(
            a, b, "OVERLAPS", [frames[index] for index in positive],
            measurement={
                "median_overlap_area_source_px": round(float(median(overlap_areas[index] for index in positive)), 6),
                "median_overlap_ratio_of_smaller_glyph": round(float(median(overlap_ratios[index] for index in positive)), 6),
                "persistence": "PERSISTENT" if persistent else "TRANSIENT",
            },
            authority="SOURCE_DERIVED_OWNERSHIP_OR_MASK", consistency="STATIC_RELATIONSHIP" if persistent else "TRANSIENT_RELATIONSHIP",
        ))
        if front and len(front) == len(positive) and len(set(front)) == 1:
            foreground = front[0]
            background = b if foreground == a else a
            result.append(_relation(
                foreground, background, "Z_ORDER", [frames[index] for index in positive],
                measurement={"foreground_identity": foreground, "background_identity": background},
                authority="SOURCE_DERIVED_DIRECTIONAL_OCCLUSION", consistency="STATIC_RELATIONSHIP",
            ))
        else:
            result.append(_relation(
                a, b, "Z_ORDER_UNRESOLVED", [frames[index] for index in positive], measurement=None,
                authority="UNRESOLVED", consistency="UNRESOLVED",
                unresolved_reason="overlap_has_no_consistent_directional_ownership_evidence",
            ))
    return result


def build_composition_graph(
    identities: Sequence[Mapping[str, object]],
    composition_hints: Mapping[str, str],
    physical_word_groups: Sequence[Mapping[str, object]] = (),
    ownership_overlaps: Mapping[tuple[str, str], Sequence[Mapping[str, object]]] | None = None,
) -> dict[str, object]:
    """Build sparse compositions; transcript text is never used for membership."""
    by_id = {str(row["identity"]): row for row in identities}
    accepted = {
        identity: {int(item["source_frame"]): item for item in row.get("observations", []) if item.get("accepted") and item.get("bbox")}
        for identity, row in by_id.items()
    }
    hinted = defaultdict(list)
    for identity, hint in composition_hints.items():
        if identity in by_id and hint:
            hinted[str(hint)].append(identity)
    parent = {identity: identity for identity in by_id}

    def find(value: str) -> str:
        while parent[value] != value:
            parent[value] = parent[parent[value]]
            value = parent[value]
        return value

    def union(left: str, right: str) -> None:
        a, b = find(left), find(right)
        if a != b:
            parent[max(a, b)] = min(a, b)

    overlaps = ownership_overlaps or {}
    physical_pairs = set()
    for group in physical_word_groups:
        if not group.get("joint_evidence_available"):
            continue
        members = [str(value) for value in group.get("member_identities", []) if str(value) in by_id]
        for left, right in combinations(sorted(members), 2):
            physical_pairs.add((left, right))

    pair_relationships = []
    candidate_pairs = set(physical_pairs)
    for members in hinted.values():
        candidate_pairs.update(combinations(sorted(set(members)), 2))
    for left, right in sorted(candidate_pairs):
        shared = sorted(set(accepted[left]) & set(accepted[right]))
        observations = []
        overlap_rows = {int(row["frame"]): row for row in overlaps.get((left, right), overlaps.get((right, left), []))}
        for frame in shared:
            a_bbox = accepted[left][frame]["bbox"]
            b_bbox = accepted[right][frame]["bbox"]
            row = {"frame": frame, "a_bbox": a_bbox, "b_bbox": b_bbox, **overlap_rows.get(frame, {})}
            observations.append(row)
        physical = (left, right) in physical_pairs
        relations = infer_pair_relationships(left, right, observations, physical_word=physical)
        if not relations:
            continue
        if physical or shared:
            union(left, right)
            pair_relationships.extend(relations)

    components = defaultdict(list)
    for identity in sorted(by_id):
        components[find(identity)].append(identity)
    compositions = []
    membership = set()
    for members in sorted((value for value in components.values() if len(value) > 1), key=lambda value: tuple(value)):
        supporting = sorted({frame for identity in members for frame in accepted[identity]})
        composition_id = f"composition_{len(compositions) + 1:04d}"
        compositions.append({
            "composition_id": composition_id,
            "member_identities": members,
            "visible_source_frame_range": [supporting[0], supporting[-1]] if supporting else None,
            "supporting_frames": supporting,
            "authority": "SOURCE_DERIVED_MEMBERSHIP",
        })
        membership.update(members)
    return {
        "coordinate_model": {
            "space": "decoded_source_frame_pixels",
            "bbox_semantics": "accepted observation visible-text extent [x1,y1,x2,y2), used as proxy when aligned glyph masks are unavailable",
            "mask_semantics": "boolean source-visible glyph or frozen ownership evidence when supplied",
            "normalization": "source pixels divided by median visible glyph height",
            "renderer_coordinates_authoritative": False,
        },
        "compositions": compositions,
        "relationships": sorted(pair_relationships, key=lambda row: (
            str(row["source_identity"]), str(row["target_identity"]), str(row["relationship_type"]), tuple(row["supporting_frames"]),
        )),
        "standalone_identities": sorted(set(by_id) - membership),
    }


def infer_coupled_layouts(members: Sequence[Mapping[str, object]], events: Sequence[Mapping[str, object]],
                          source_size: Sequence[float], source_fps: float, timeline_fps: float) -> list[dict]:
    """Infer local composition states from repeated, simultaneous OCR geometry.

    Input members are the existing visual owners, not arbitrary transcript cues.
    Membership is a hypothesis; observed bboxes are evidence, not full-glyph
    geometry if the read is incomplete. Never extend any member's lifecycle.
    """
    from math import isfinite
    from re import fullmatch

    try:
        width, height = map(float, source_size)
        source_fps, timeline_fps = float(source_fps), float(timeline_fps)
    except (TypeError, ValueError):
        return []
    if not all(isfinite(x) and x > 0 for x in (width, height, source_fps, timeline_fps)):
        return []
    by_event = {str(e.get('event_id')): e for e in events}
    by_id = {}
    by_frame = defaultdict(dict)

    def semantic_indices(member):
        return {int(str(v).split('_')[-1]) for v in member.get('semantic_ids', [])
                if fullmatch(r'sub_\d+', str(v))}

    def compact(value):
        return ''.join(str(value or '').split()).replace('’', "'").casefold()

    for member in members:
        identity = str(member['id'])
        event = by_event.get(str(member.get('event_id')))
        if not event or event.get('role') != 'spoken_caption':
            continue
        start, end = member['window']
        samples = defaultdict(list)
        for obs in event.get('observations') or []:
            if obs.get('observation_provenance') not in {'accepted_direct','accepted_refined'}:
                continue
            try:
                timestamp = float(obs['timestamp'])
                b = _box(obs['bbox'])
            except (KeyError, TypeError, ValueError):
                continue
            if not all(isfinite(x) for x in (*b, timestamp)) or not (0 <= b[0] < b[2] <= width and 0 <= b[1] < b[3] <= height):
                continue
            if not start <= timestamp * timeline_fps < end:
                continue
            frame = round(timestamp * source_fps)
            if not obs.get('text'):
                continue
            samples[frame].append({'bbox': b, 'text': obs['text'], 'timestamp': timestamp,
                'analyzer_frame_index': obs.get('frame_index'),
                'observation_provenance': obs.get('observation_provenance'),
                'raw_group': tuple(sorted((obs.get('composition') or {}).get('tracklet_ids') or [])),
                'full_read': compact(obs['text']) == compact(member['text'])})
        by_id[identity] = {**member, 'semantic_indices': semantic_indices(member)}
        for frame, rows in samples.items():
            # Conflicting same-frame regions are not a unique visual owner.
            if len({r['bbox'] for r in rows}) == 1:
                by_frame[frame][identity] = max(rows, key=lambda r: (r['full_read'], str(r['text'])))

    def context(left, right, a, b):
        ma, mb = by_id[left], by_id[right]
        if ma['event_id'] == mb['event_id']:
            return False, False
        sa, sb = ma['semantic_indices'], mb['semantic_indices']
        if sa & sb:
            return False, False
        same_group = bool(a['raw_group'] and len(a['raw_group']) > 1 and a['raw_group'] == b['raw_group'])
        neighboring = bool(sa and sb and min(abs(x-y) for x in sa for y in sb) <= 2)
        return same_group or neighboring, same_group

    def overlap_fraction(x, y):
        return (max(0, min(x[2],y[2])-max(x[0],y[0])) * max(0, min(x[3],y[3])-max(x[1],y[1]))
                / min((x[2]-x[0])*(x[3]-x[1]),(y[2]-y[0])*(y[3]-y[1])))

    def same_row(left, right, a, b):
        compatible, same_group = context(left,right,a,b)
        if not compatible:
            return False
        x, y = a['bbox'], b['bbox']
        ah, bh = x[3]-x[1], y[3]-y[1]
        h = max(ah,bh)
        ox = min(x[2],y[2])-max(x[0],y[0])
        oy = min(x[3],y[3])-max(x[1],y[1])
        return (overlap_fraction(x,y) <= .12 and oy >= .55*min(ah,bh)
                and abs(x[3]-y[3]) <= .35*h
                and max(0,-ox) <= (3.5 if same_group else 1.25)*h)

    def union_box(boxes):
        return (min(b[0] for b in boxes),min(b[1] for b in boxes),max(b[2] for b in boxes),max(b[3] for b in boxes))

    def incompatible(ids, rows):
        return any(by_id[a]['semantic_indices'] & by_id[b]['semantic_indices']
                   or by_id[a]['event_id'] == by_id[b]['event_id']
                   or overlap_fraction(rows[a]['bbox'],rows[b]['bbox']) > .12
                   for a,b in combinations(ids,2))

    def stacked(left, right, rows):
        # Align the UNION of a row, not each word separately. A short label
        # above a long row need not be centered on either of its words.
        if incompatible(left+right,rows) or not any(context(a,b,rows[a],rows[b])[0] for a in left for b in right):
            return False
        x,y = (union_box([rows[i]['bbox'] for i in line]) for line in (left,right))
        aw,ah,bw,bh = x[2]-x[0],x[3]-x[1],y[2]-y[0],y[3]-y[1]
        h = max(ah,bh)
        ox = min(x[2],y[2])-max(x[0],y[0])
        oy = min(x[3],y[3])-max(x[1],y[1])
        cx = abs((x[0]+x[2]-y[0]-y[2])/2)
        return (ox >= .4*min(aw,bw) and max(0,-oy) <= 1.6*h and oy <= .25*min(ah,bh)
                and (cx <= .40*max(aw,bw) or abs(x[0]-y[0]) <= .75*h or abs(x[2]-y[2]) <= .75*h))

    def components(ids, edges):
        remaining = set(ids)
        while remaining:
            group = {min(remaining)}
            while True:
                expanded = group | {b for a,b in edges if a in group} | {a for a,b in edges if b in group}
                if expanded == group:
                    break
                group = expanded
            remaining -= group
            yield tuple(sorted(group))

    states = defaultdict(list)
    for frame, rows in sorted(by_frame.items()):
        row_edges = {(a,b): 'same_row' for a,b in combinations(sorted(rows),2)
                     if same_row(a,b,rows[a],rows[b])}
        lines = []
        for line in components(rows,row_edges):
            if incompatible(line,rows):
                lines.extend((i,) for i in line)
            else:
                lines.append(line)
        stack_edges = {(a,b) for a,b in combinations(range(len(lines)),2) if stacked(lines[a],lines[b],rows)}
        for group in components(range(len(lines)),stack_edges):
            group_lines = tuple(sorted(lines[j] for j in group))
            ids = tuple(sorted(i for line in group_lines for i in line))
            if len(ids) < 2 or incompatible(ids,rows):
                continue
            # A state requires simultaneous observations of ALL members.
            # Keep different row partitions separately; no transitive merge across time.
            states[(ids,group_lines)].append((frame,{i:rows[i] for i in ids},group_lines))

    result = []
    for (ids, row_partition), samples in sorted(states.items()):
        episodes = []
        for sample in samples:
            if not episodes or sample[0]-episodes[-1][-1][0] > max(1, round(.35*source_fps)):
                episodes.append([])
            episodes[-1].append(sample)
        for episode in episodes:
            if len(episode) < 2 or not any(r['full_read'] for _, observations, _ in episode for r in observations.values()):
                continue
            # Keep genuine repeated layouts; do not promote a single OCR coincidence.
            # Prefer the same-frame snapshot with most complete reads, then the medoid
            # of relative boxes (not absolute pose), so no independent frame mixing.
            def layout(sample):
                boxes = [sample[1][i]['bbox'] for i in ids]
                u = union_box(boxes)
                return u, [(b[j]-u[j%2])/(u[j%2+2]-u[j%2]) for b in boxes for j in range(4)]
            layouts = [layout(s)[1] for s in episode]
            med = [median(v) for v in zip(*layouts)]
            frame, snapshot, row_partition = min(episode, key=lambda s: (-sum(r['full_read'] for r in s[1].values()),
                    sum(abs(a-b) for a,b in zip(layout(s)[1],med)),s[0]))
            u, _ = layout((frame,snapshot,row_partition))
            gw, gh = u[2]-u[0],u[3]-u[1]
            anchor = [(u[0]+u[2])/2,(u[1]+u[3])/2]
            lines = list(row_partition)
            lines.sort(key=lambda line: (median((snapshot[i]['bbox'][1]+snapshot[i]['bbox'][3])/2 for i in line),line))
            lines = [sorted(line,key=lambda i:(snapshot[i]['bbox'][0],i)) for line in lines]
            relations = []
            for a,b in combinations(ids,2):
                relations.extend(infer_pair_relationships(a,b,[{'frame':f,'a_bbox':r[a]['bbox'],'b_bbox':r[b]['bbox']} for f,r,_ in episode]))
            member_rows = []
            for i in [i for line in lines for i in line]:
                m, obs = by_id[i], snapshot[i]
                b = obs['bbox']
                member_rows.append({'id':i,'visual_event_identity':m.get('visual_event_identity'),
                    'event_id':m['event_id'],'text':m['text'],'style_ref':m.get('style_ref'),
                    'window':list(m['window']),'semantic_ids':list(m.get('semantic_ids',[])),
                    'observed_text':obs['text'],'bbox_source_px':list(b),
                    'bbox_normalized_frame':[round(b[j]/(width if j%2==0 else height),7) for j in range(4)],
                    'center_offset_relative_to_group':[round(((b[0]+b[2])/2-anchor[0])/gw,7),round(((b[1]+b[3])/2-anchor[1])/gh,7)],
                    'size_relative_to_group':[round((b[2]-b[0])/gw,7),round((b[3]-b[1])/gh,7)],
                    'geometry_status':'whole_text_bbox_proxy' if obs['full_read'] else 'partial_or_different_read_not_full_glyph_geometry',
                    'observation_provenance':obs['observation_provenance'],
                    'analyzer_frame_index':obs['analyzer_frame_index']})
            result.append({'pattern_id':f'coupling_{episode[0][0]}_'+ '__'.join(ids),
                'kind':'stacked' if len(lines)>1 else 'single_row',
                'authority':'inferred_membership_from_repeated_same_frame_geometry',
                'coordinate_space':'source_frame_top_left',
                'source_frame_size_px':[width,height],'source_fps':source_fps,'timeline_fps':timeline_fps,
                'member_window_semantics':'timeline_frames_start_inclusive_end_exclusive',
                'source_frame_support':[s[0] for s in episode],
                'snapshot_source_frame':frame,'snapshot_seconds':frame/source_fps,
                'group_bbox_source_px':list(u),
                'group_anchor_normalized_frame':[round(anchor[0]/width,7),round(anchor[1]/height,7)],
                'group_size_normalized_frame':[round(gw/width,7),round(gh/height,7)],
                'reading_order_rows':lines,'members':member_rows,'spatial_relationships':relations,
                'geometry_status':('all_member_text_reads_complete_bbox_proxy' if all(r['full_read'] for r in snapshot.values()) else 'partial_member_geometry_unverified'),
                'ownership_authority':'existing_visual_owner_association_not_new_classification',
                'shared_motion':'unknown','z_order':'unknown'})
    return sorted(result,key=lambda r:(r['source_frame_support'][0],r['pattern_id']))
