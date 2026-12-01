"""Apply editor-selected F09 static + native Fusion animation to a NEW Resolve timeline.

One existing VC_Agent_Bridge task. Original timeline and Editing DNA are never edited.
No source-motion similarity or renderer fidelity is claimed.
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import re
import traceback
from collections import Counter
from fractions import Fraction
from math import hypot, log, sin, pi, sqrt, isfinite
from statistics import median
from pathlib import Path
from typing import Any
import xml.etree.ElementTree as ET

TASK = "VC_F09_SELECTED_RECIPE_APPLY_V1"
MODE = "vc_f09_selected_recipe_apply"
MODULE_DIR = Path(__file__).resolve().parent


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _json(path: Path) -> dict:
    result = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(result, dict):
        raise ValueError(f"JSON object required: {path}")
    return result


def _inside(root: Path, relative: str, must_exist: bool = True) -> Path:
    path = (root / relative).resolve()
    if not path.is_relative_to(root):
        raise ValueError(f"path_outside_repository:{relative}")
    if must_exist and not path.is_file():
        raise FileNotFoundError(path)
    return path


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise ImportError(path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _time(s: str) -> float:
    return float(Fraction(s[:-1] if s.endswith("s") else s))


def _norm(text: str) -> str:
    return "".join(c for c in text.casefold() if c.isalnum())



def _oss002_native_style(title: ET.Element, width: int, center: list[float], ordinal: int) -> dict:
    """Reuse OSS002 FCPXML -> Text+ geometry and individual fill conversions."""
    style = title.find("./text-style-def/text-style")
    if style is None or width <= 0:
        raise ValueError(f'fcpxml_caption_style_missing:{ordinal}')
    font_size = float(style.get('fontSize') or 0)
    stroke = float(style.get('strokeWidth') or 0)
    shadow_offset = float(style.get('shadowOffset') or 0)
    if font_size <= 0 or stroke < 0 or shadow_offset < 0:
        raise ValueError(f'fcpxml_caption_geometry_invalid:{ordinal}')

    def color(key: str) -> list[float]:
        values = [float(x) for x in str(style.get(key) or '').split()]
        if len(values) != 4 or any(not 0.0 <= x <= 1.0 for x in values):
            raise ValueError(f'fcpxml_caption_color_invalid:{ordinal}:{key}')
        return values

    fill, outline, shadow = color('fontColor'), color('strokeColor'), color('shadowColor')
    if len(center) != 2 or not all(0.0 <= coordinate <= 1.0 for coordinate in center):
        raise ValueError(f'fcpxml_caption_center_outside_frame:{ordinal}')
    alignment = str(style.get('alignment') or 'center').lower()
    if alignment not in {'left', 'center', 'right'}:
        raise ValueError(f'fcpxml_caption_alignment_invalid:{ordinal}:{alignment}')
    return {
        'Font': str(style.get('font') or 'Arial'),
        'Style': 'Bold' if style.get('bold') == '1' else 'Regular',
        'Size': max(0.02, font_size / width * 1.5),
        'Center': [float(center[0]), float(center[1])],
        'HorizontalJustificationNew': 3,
        'HorizontalLeftCenterRight': {'left': -1.0, 'center': 0.0, 'right': 1.0}[alignment],
        'Enabled1': 1.0,
        'Red1': fill[0], 'Green1': fill[1], 'Blue1': fill[2], 'Alpha1': fill[3],
        'Enabled2': 1.0, 'ElementShape2': 1.0,
        'Red2': outline[0], 'Green2': outline[1], 'Blue2': outline[2], 'Alpha2': outline[3],
        'Thickness2': stroke / font_size, 'OutsideOnly2': 1.0,
        'Enabled3': 1.0, 'ElementShape3': 0.0,
        'Red3': shadow[0], 'Green3': shadow[1], 'Blue3': shadow[2], 'Alpha3': shadow[3],
        'Offset3': [shadow_offset / width, shadow_offset / width],
    }


def _static_writes(row: dict, pair: dict) -> dict:
    """One property authority: individual geometry/fill, selected group typography/effects.

    The existing OSS002 mapping is retained for geometry. Effect widths remain
    approximate until the actual Resolve render is reviewed.
    """
    candidate = pair['static']['candidate']
    chosen = candidate['selected_recipe_px']
    writes = {'StyledText': row['text'], 'UseFrameFormatSettings': 1}
    writes.update(row['native_style'])
    writes.update({'Font': chosen.get('font_family') or '', 'Style': chosen.get('font_face') or '',
                   'Alpha1': float(chosen['fill_opacity_trial'])})
    fill = row.get('source_fill', {}).get('rgb')
    if fill is not None:
        writes.update({key: float(v)/255 for key,v in zip(('Red1','Green1','Blue1'),fill)})
    # Disabled effects must really be disabled, not inherited from FCPXML.
    # A trial recipe is not evidence of a source outline. Require both the
    # existing F09 source-edge gate and an associated per-caption observation.
    outline_gate = candidate.get('effect_presence_gate', {}).get('outline', {})
    outline = float(chosen['outline_width_px_trial']) if (
        outline_gate.get('enabled') is True
        and outline_gate.get('source_status') == 'possible_symmetric_dark_fringe'
        and row.get('source_outline_detected') is True
    ) else 0.0
    shadow_alpha = float(chosen['shadow_opacity_trial'])
    for key in list(writes):
        if key.endswith(('2', '3')):
            del writes[key]
    writes['Enabled2'] = float(outline > 0)
    if outline > 0:
        # No selected RGB recorded: use the black preview-trial default.
        # This is a rendering fallback, not a measured source color.
        rgb = chosen.get('outline_rgb_trial', [0, 0, 0])
        writes.update({'ElementShape2': 1.0, 'Thickness2': outline / row['source_fcp_font_size'],
                       'OutsideOnly2': 1.0, 'Alpha2': 1.0})
        writes.update({key: float(v) / 255 for key, v in zip(('Red2', 'Green2', 'Blue2'), rgb)})
    writes['Enabled3'] = float(shadow_alpha > 0)
    if shadow_alpha > 0:
        rgb = chosen.get('shadow_rgb_trial', [0, 0, 0])
        dx, dy = chosen['shadow_offset_xy_px_trial']
        writes.update({'ElementShape3': 0.0, 'Alpha3': shadow_alpha,
                       'Offset3': [float(dx) / row['frame_width'], -float(dy) / row['frame_width']]})
        writes.update({key: float(v) / 255 for key, v in zip(('Red3', 'Green3', 'Blue3'), rgb)})
    return writes


def _suggest_style(row: dict, events: list[dict], matched: list[dict], groups: dict, fps: float) -> str:
    """Suggest only. Never treat an uncertain assignment as measured or approved."""
    start = row['start_frame'] / fps
    end = start + row['duration'] / fps
    words = {_norm(word) for word in row['text'].split()} - {''}
    candidates = []
    for event in events:
        style_id = event.get('style_profile_id')
        if style_id not in groups:
            continue
        other = {_norm(word) for word in (event.get('text') or '').split()} - {''}
        a, b = float(event['start']), float(event['end'])
        gap = max(0., a-end, start-b)
        anchor = event.get('placement', {}).get('anchor', {})
        if gap > .20 or not (words & other) or not {'x', 'y'} <= anchor.keys():
            continue
        distance = hypot(row['center'][0]-float(anchor['x']), row['center'][1]-(1-float(anchor['y'])))
        candidates.append((gap, distance, abs((a+b-start-end)/2), style_id))
    if candidates:
        return min(candidates)[-1]
    # No observed text match: reuse the closest already mapped caption with
    # the same existing Basic Title font if available, otherwise closest title.
    same_font = [m for m in matched if m['native_style']['Font'] == row['native_style']['Font']]
    pool = same_font or matched
    if pool:
        return min(pool, key=lambda m: (abs(m['start_frame']-row['start_frame']),
                                      hypot(m['center'][0]-row['center'][0], m['center'][1]-row['center'][1]),
                                      abs(log(m['source_fcp_font_size']/row['source_fcp_font_size'])),
                                      m['ordinal']))['style_id']
    # An entirely unmatched reel still needs human choice. Do not guess.
    return "unresolved"


def _direct_phrase_samples(event: dict, text: str, start: float, end: float) -> list[dict]:
    """Use repeated whole-region reads when OCR omitted inter-word spaces.

    This is only an alternative to the existing exact-label lookup, never a
    partial/fuzzy word match. Case and punctuation must still agree.
    """
    if (len(text.split()) < 2 or event.get('role') != 'spoken_caption'
            or len(event.get('tracklet_ids') or []) != 1):
        return []
    def compact(value):
        return ''.join(str(value or '').split()).replace('’', "'")
    direct = [o for o in event.get('observations', [])
              if o.get('observation_provenance') == 'accepted_direct']
    times = {float(o['timestamp']) for o in direct}
    matches = [o for o in direct if compact(o.get('text')) == compact(text)]
    positive = {float(o['timestamp']) for o in matches}
    if len(positive) < 3 or len(positive)*2 <= len(times):
        return []
    return [o for o in matches if start <= float(o['timestamp']) < end]


def _review_style_events(style: dict, static_doc: dict | None, style_path: Path, fcpxml: Path) -> list[dict]:
    """Use exactly the grouping reviewed in the static Top 3 report."""
    events = style['caption_style_events']
    grouping = (static_doc or {}).get('f09_style_grouping') or {}
    if not grouping:
        return events
    if (grouping.get('caption_style_sha256') != _sha(style_path)
            or grouping.get('fcpxml_sha256') != _sha(fcpxml)):
        raise ValueError('F09 style grouping inputs changed; regenerate Top 3')
    assignments = grouping['event_to_group']
    return [{**event, 'style_profile_id': assignments.get(event.get('event_id'))}
            for event in events]


def plan_titles(root: Path, selections: dict, fcpxml: Path, approvals: dict | None = None,
                static_doc: dict | None = None) -> tuple[list[dict], dict]:
    """Preserve exact matches; propose uncertain groups for explicit owner choice."""
    reel = selections["reel_id"]
    style_path = root / "data" / reel / "analysis" / f"{reel}_caption_style.json"
    style = _json(style_path)
    events = _review_style_events(style, static_doc, style_path, fcpxml)
    tree = ET.parse(fcpxml).getroot()
    format_rows = tree.findall("./resources/format")
    titles = tree.findall("./library/event/project/sequence/spine/title")
    if len(format_rows) != 1 or not titles:
        raise ValueError("fcpxml_format_or_titles")
    width, height = int(format_rows[0].get("width") or 0), int(format_rows[0].get("height") or 0)
    if width <= 0 or height <= 0:
        raise ValueError("bad_frame_size")
    rows, reason = [], Counter()
    for ordinal, node in enumerate(titles, 1):
        text = next((v.text or "" for v in node.iter("text-style")), "")
        start = _time(node.get("offset") or "0s")
        end = start + _time(node.get("duration") or "0s")
        lane = int(node.get("lane") or 0)
        frame_rate = 1.0 / _time(format_rows[0].get("frameDuration") or "1/24s")
        frame_start = round(start * frame_rate)
        frame_duration = round((end - start) * frame_rate)
        transform = node.find("./adjust-transform")
        coords = str(transform.get("position") if transform is not None else "0 0").split()
        if not text or lane <= 0 or frame_duration <= 0 or len(coords) != 2:
            raise ValueError(f"bad_xml_title:{ordinal}")
        # FCPXML percentage positions are normalized to frame HEIGHT (including X).
        center = [0.5 + float(coords[0]) * height / (100.0 * width), 0.5 + float(coords[1]) / 100.0]
        matches, phrase_matches = [], []
        for event in events:
            if event.get("style_profile_id") not in selections["groups"]:
                continue
            label_matches = _norm(event.get("text") or "") == _norm(text)
            if not label_matches and not _direct_phrase_samples(event, text, start, end):
                continue
            a, b = float(event["start"]), float(event["end"])
            gap = max(0.0, a - end, start - b)
            if gap > 0.20:  # don't attach unrelated words from another part of the Reel
                continue
            centre_gap = abs((start + end) / 2.0 - (a + b) / 2.0)
            overlap = max(0.0, min(end, b) - max(start, a))
            (matches if label_matches else phrase_matches).append((gap, centre_gap, -overlap, event["style_profile_id"]))
        if not matches:
            matches = phrase_matches
        matches.sort()
        status = "matched"
        selected = None
        if not matches:
            status = "no_source_event"
        else:
            best = matches[0]
            # A different style with almost identical timing is not an exact assignment.
            conflicting = any(m[3] != best[3] and m[0] - best[0] < 0.04 and m[1] - best[1] < 0.10 for m in matches[1:])
            if conflicting:
                status = "ambiguous_style"
            else:
                selected = best[3]
        if selected:
            pair = selections["groups"][selected]
            if pair["static"]["decision"] != "candidate":
                status = "editor_skip_or_none"
                selected = None
        reason[status] += 1
        rows.append({"ordinal": ordinal, "text": text, "start_frame": frame_start, "duration": frame_duration, "lane": lane,
                     "center": center, "style_id": selected, "status": status,
                     "native_style": _oss002_native_style(node, width, center, ordinal),
                     "frame_width": width,
                     "source_fcp_font_size": float(node.find("./text-style-def/text-style").get("fontSize")),
                     "alignment": str(node.find("./text-style-def/text-style").get("alignment") or "center")})
    matched = [row for row in rows if row['style_id']]
    for row in rows:
        if row['style_id'] or row['status'] == 'editor_skip_or_none':
            continue
        proposal = _suggest_style(row, events, matched, selections['groups'], frame_rate)
        row['proposed_style_id'] = proposal
        confirmed = (approvals or {}).get(proposal)
        if confirmed is not None:
            if confirmed not in selections['groups'] or selections['groups'][confirmed]['static']['decision'] != 'candidate':
                raise ValueError(f'invalid_confirmed_style:{confirmed}')
            row['style_id'] = confirmed
            row['status'] = 'owner_confirmed_fallback'
    for row in rows:
        # No legacy FCPXML stroke or guessed style assignment authorizes an outline.
        start = row['start_frame'] / frame_rate
        end = (row['start_frame'] + row['duration']) / frame_rate
        observed = [event for event in events
                    if row['status'] == 'matched'
                    and event.get('style_profile_id') == row['style_id']
                    and _norm(event.get('text') or '') == _norm(row['text'])
                    and any((obs.get('text') or '').strip() == row['text'].strip()
                            and start <= float(obs['timestamp']) < end
                            for obs in event.get('observations', []))]
        row['source_outline_detected'] = bool(observed) and all(
            event.get('stroke', {}).get('enabled') is True
            and float(event.get('stroke', {}).get('width_px_estimate') or 0) > 0
            for event in observed)
    if (static_doc or {}).get('f09_style_grouping'):
        # Font review groups do not own source geometry. Retain the previous
        # source-event association (including its explicit fallback proposal)
        # independently of the editor's newly selected font group.
        original_groups = {p['style_id']: {'static': {'decision': 'candidate'}}
                           for p in (style.get('caption_style_profiles') or style.get('style_profiles') or [])}
        original_rows, _ = plan_titles(root, {'reel_id': reel, 'groups': original_groups}, fcpxml)
        for row, original in zip(rows, original_rows):
            row['source_geometry_style_id'] = original['style_id'] or original.get('proposed_style_id')
            row['source_outline_detected'] = original['source_outline_detected']
    applied = sum(bool(row['style_id']) for row in rows)
    return rows, {"total": len(rows), "matched": reason["matched"],
                  "owner_confirmed": applied - reason['matched'], "ready": applied,
                  "skipped": len(rows) - applied, "reasons": dict(reason),
                  "width": width, "height": height}




def _source_geometry_mapping(video_info: dict, width: int, height: int,
                             tree: ET.Element) -> dict:
    """The production FCPXML uses a full-frame, same-aspect video proxy.

    Do not infer a crop, letterbox offset or stretch from dimensions alone.
    Explicit media geometry outside this path remains unverified.
    """
    source_width, source_height = video_info.get('width'), video_info.get('height')
    mapping = {'source_frame_size_px': [source_width, source_height],
               'timeline_frame_size_px': [width, height], 'basis': 'unverified'}
    if not all(isinstance(v, (int, float)) and not isinstance(v, bool)
               and isfinite(v) and v > 0 and int(v) == v
               for v in (source_width, source_height)):
        mapping['reason'] = 'missing_or_invalid_source_frame_dimensions'
        return mapping
    if source_width * height != source_height * width:
        mapping['reason'] = 'source_timeline_aspect_ratio_differs'
        return mapping
    video_refs = {asset.get('id') for asset in tree.findall('./resources/asset')
                  if asset.get('hasVideo') == '1'}
    for clip in tree.findall('.//sequence/spine//asset-clip'):
        if clip.get('ref') in video_refs and any(
                child.tag in {'adjust-transform', 'adjust-crop', 'adjust-conform', 'adjust-orientation'}
                for child in clip):
            mapping['reason'] = 'explicit_media_geometry_mapping_unverified'
            return mapping
    mapping.update(basis='same_aspect_full_frame',
                   scale_xy=[width / source_width, height / source_height])
    return mapping


def _attach_source_size_targets(rows: list[dict], events: list[dict], fps: float,
                                width: int, height: int, mapping: dict) -> None:
    """Select existing OCR observations in source pixels; map once to timeline pixels.

    OCR bounds are approximate visual evidence, not nominal font size or a glyph mask.
    Never borrow geometry from a different occurrence of the same word.
    """
    if mapping['basis'] != 'same_aspect_full_frame':
        for row in rows:
            row['position_fallback_reason'] = mapping['reason']
            row['size_fallback_reason'] = mapping['reason']
        return
    source_width, source_height = mapping['source_frame_size_px']
    sx, sy = mapping['scale_xy']
    for row in rows:
        start = row['start_frame'] / fps
        end = start + row['duration'] / fps
        candidates = []
        for event in events:
            if event.get('style_profile_id') != row.get('source_geometry_style_id', row['style_id']) or _norm(event.get('text') or '') != _norm(row['text']):
                continue
            for obs in event.get('observations', []):
                if (obs.get('text') or '').strip() != row['text'].strip():
                    continue
                t = float(obs['timestamp'])
                b = obs.get('bbox')
                if not (start <= t < end and b and len(b) == 4):
                    continue
                x1, y1, x2, y2 = map(float, b)
                if not (0 <= x1 < x2 <= source_width and 0 <= y1 < y2 <= source_height):
                    continue
                candidates.append((obs, event.get('event_id'), [x1*sx, y1*sy, x2*sx, y2*sy]))
        phrase_geometry = False
        if not candidates:
            # Whole-phrase OCR recovery does not change the coordinate map.
            # Require a unique source region before borrowing its full bbox.
            phrase_events = [(e, _direct_phrase_samples(e, row['text'], start, end))
                             for e in events if e.get('style_profile_id') == row.get('source_geometry_style_id', row['style_id'])]
            phrase_events = [(e, obs) for e, obs in phrase_events if obs]
            if len(phrase_events) > 1:
                # Across a cut the same persistent title can have two OCR
                # tracks. Use the one that dominates its visible interval;
                # simultaneous or similarly long competing regions stay unknown.
                durations = [max(0., min(end,float(e['end']))-max(start,float(e['start'])))
                             for e, _ in phrase_events]
                dominant = [i for i,d in enumerate(durations)
                            if d > (end-start)/2 and d > sum(durations)-d]
                if len(dominant) == 1:
                    phrase_events = [phrase_events[dominant[0]]]
            if len(phrase_events) == 1:
                event, samples = phrase_events[0]
                for obs in samples:
                    b = obs.get('bbox')
                    if not b or len(b) != 4:
                        continue
                    x1,y1,x2,y2 = map(float,b)
                    if 0 <= x1 < x2 <= source_width and 0 <= y1 < y2 <= source_height:
                        candidates.append((obs,event.get('event_id'),[x1*sx,y1*sy,x2*sx,y2*sy]))
                        phrase_geometry = True
        if candidates:
            # Same selection principle as the successful native measurement probe.
            obs, event_id, bbox = max(candidates, key=lambda c: (
                c[0].get('caption_score', 0), -abs(float(c[0]['timestamp'])-(start+end)/2)))
            x1, y1, x2, y2 = bbox
            row['source_size_target'] = {'width_px': x2-x1, 'height_px': y2-y1,
                'source_bbox_xyxy_px': list(map(float, obs['bbox'])),
                'coordinate_space': 'timeline_pixels_top_left',
                'source_event_id': event_id, 'frame_index': obs.get('frame_index'),
                'timestamp': obs['timestamp'], 'observation_count': len(candidates),
                'basis': ('repeated_direct_whole_phrase_ocr_bbox' if phrase_geometry else 'exact_text_same_style_in_interval_ocr_bbox')}
            row['source_position_target'] = {
                'bbox_xyxy_px': bbox,
                'source_bbox_xyxy_px': list(map(float, obs['bbox'])),
                'coordinate_space': 'timeline_pixels_top_left',
                'source_event_id': event_id, 'timestamp': obs['timestamp'],
                'basis': ('same_direct_whole_phrase_observation_as_native_size_target' if phrase_geometry else 'same_exact_text_observation_as_native_size_target'),
            }
    # Do not assign one visual identity to two overlapping editable titles of
    # the same text. Retain only the position claim nearest the existing
    # placement; the losing caption remains unverified, not deleted or moved.
    claims = [r for r in rows if r.get('source_position_target')]
    def distance(r):
        x1, y1, x2, y2 = r['source_position_target']['bbox_xyxy_px']
        return hypot((x1+x2)/2-r['center'][0]*width,
                     height-(y1+y2)/2-r['center'][1]*height)
    accepted = []
    for row in sorted(claims, key=lambda r: (distance(r), r['ordinal'])):
        target = row['source_position_target']
        event_id = target['source_event_id']
        conflict = any(event_id is not None and
                       event_id == other['source_position_target']['source_event_id'] and
                       _norm(row['text']) == _norm(other['text']) and
                       row['start_frame'] < other['start_frame']+other['duration'] and
                       other['start_frame'] < row['start_frame']+row['duration']
                       for other in accepted)
        if conflict:
            row['position_fallback_reason'] = 'shared_source_event_with_overlapping_editable_caption'
            del row['source_position_target']
        else:
            accepted.append(row)


def _compiler_layout_authority(path: Path, fcpxml_sha: str, style_sha: str, reel: str) -> dict:
    """Consume final compiler ownership/layout, never the pre-reconciliation pilot groups."""
    report = _json(path)
    if (report.get('success') is not True or report.get('video_id') != reel
            or (report.get('output') or {}).get('sha256') != fcpxml_sha
            or (report.get('inputs') or {}).get('caption_style_sha256') != style_sha):
        raise ValueError('compiler_report_does_not_match_current_fcpxml_and_caption_style')
    return report.get('caption_authority') or {}


def _attach_coupled_layout_targets(rows: list[dict], authority: dict, events: list[dict],
                                   fps: float, mapping: dict) -> dict:
    """Use one observed composition pose, rather than independently sampled word poses.

    Keep distinct titles, styles, timing and lanes. A persistent member keeps its
    first static pose, but a compatible later state may place new members relative
    to that already established pose.
    Partial prefix boxes may supply a left edge and visible-bottom proxy, never size.
    """
    layouts = authority.get('coupled_layouts') or []
    result = {'basis': 'compiler_same_frame_layout' if layouts else 'no_compiler_layout_evidence',
              'states': [], 'z_order_policy': 'existing_track_allocation_no_inferred_source_z_order',
              'lifecycle_policy': 'unchanged_compiler_member_windows'}
    if mapping['basis'] != 'same_aspect_full_frame':
        result['basis'] = mapping['reason']
        return result
    sw, sh = mapping['source_frame_size_px']; sx, sy = mapping['scale_xy']
    def row_key(row):
        return row['text'], row['start_frame'], row['start_frame']+row['duration'], row['lane']
    by_key = {}
    for row in rows:
        by_key.setdefault(row_key(row), []).append(row)
    by_id = {}
    for cue in authority.get('execution') or []:
        matches = by_key.get((cue['text'], cue['start_frame'], cue['end_frame'], cue['lane']), [])
        if len(matches) == 1:
            by_id[cue['id']] = matches[0]
    event_by_id = {e.get('event_id'): e for e in events}
    claimed = set()
    # Prefer the largest simultaneously observed set of complete text areas;
    # then fewer partial reads and repeated support, not transcript order.
    def rank(g):
        members = g['members']
        return (-sum(m['geometry_status'] == 'whole_text_bbox_proxy' for m in members),
                sum(m['geometry_status'] != 'whole_text_bbox_proxy' for m in members),
                -len(g['source_frame_support']), g['snapshot_source_frame'], g['pattern_id'])
    for group in sorted(layouts, key=rank):
        members = group['members']; ids = {m['id'] for m in members}
        decision = {'pattern_id': group['pattern_id'], 'snapshot_source_frame': group['snapshot_source_frame'],
                    'snapshot_seconds': group['snapshot_seconds'], 'reading_order_rows': group['reading_order_rows'],
                    'group_anchor_normalized_frame': group['group_anchor_normalized_frame'],
                    'group_bbox_source_px': group['group_bbox_source_px'],
                    'members': [], 'z_order': group['z_order'], 'shared_motion': group['shared_motion']}
        result['states'].append(decision)
        shared = claimed & ids
        if ids <= claimed:
            decision['status'] = 'alternate_state_of_persistent_member'
            continue
        if (group['coordinate_space'] != 'source_frame_top_left'
                or list(group['source_frame_size_px']) != [sw, sh]
                or group['timeline_fps'] != fps
                or len(set(group['source_frame_support'])) < 2
                or group['snapshot_source_frame'] not in group['source_frame_support']):
            decision['status'] = 'incompatible_geometry_or_snapshot'
            continue
        timestamp = group['snapshot_seconds']
        pairs = [(m, by_id.get(m['id'])) for m in members]
        if any(r is None or not r.get('style_id') or r['text'] != m['text']
               or m['window'] != [r['start_frame'], r['start_frame']+r['duration']]
               or not m['window'][0] <= timestamp*fps < m['window'][1]
               for m,r in pairs):
            decision['status'] = 'member_identity_or_co_visibility_unverified'
            continue
        plans = []
        for member,row in pairs:
            x1,y1,x2,y2 = map(float,member['bbox_source_px'])
            if not (0 <= x1 < x2 <= sw and 0 <= y1 < y2 <= sh):
                continue
            bbox = [x1*sx,y1*sy,x2*sx,y2*sy]
            # Never revive an ambiguous independent claim held by another
            # overlapping title outside the final compiler membership.
            if any(other is not row and other['ordinal'] not in {r['ordinal'] for _,r in pairs}
                   and (other.get('source_position_target') or {}).get('source_event_id') == member['event_id']
                   and row['start_frame'] < other['start_frame']+other['duration']
                   and other['start_frame'] < row['start_frame']+row['duration'] for other in rows):
                continue
            target = {'bbox_xyxy_px': bbox, 'source_bbox_xyxy_px': [x1,y1,x2,y2],
                      'source_event_id': member['event_id'], 'timestamp': timestamp,
                      'coordinate_space': 'timeline_pixels_top_left',
                      'composition_pattern_id': group['pattern_id'],
                      'composition_member_id': member['id'], 'basis': 'same_frame_compiler_composition_bbox'}
            if member['geometry_status'] == 'whole_text_bbox_proxy':
                plans.append((member,row,target,'full_bbox'))
                continue
            # A partial prefix can establish the left edge, not its full width
            # or center. Only use it on a repeatedly aligned same-row partner,
            # without replacing an already measured complete-text target.
            prefix, full = _norm(member['observed_text']), _norm(member['text'])
            if (row.get('source_position_target') or len(prefix) < 3 or len(prefix)*2 < len(full)
                    or not full.startswith(prefix) or prefix == full):
                continue
            peers = {i for line in group['reading_order_rows'] if member['id'] in line for i in line if i != member['id']}
            complete_peers = {m['id'] for m in members if m['geometry_status'] == 'whole_text_bbox_proxy'} & peers
            baseline_peers = {next(iter({rel['source_identity'],rel['target_identity']}-{member['id']}))
                              for rel in group['spatial_relationships']
                              if rel['relationship_type'] == 'SAME_BASELINE'
                              and rel['consistency'] == 'STATIC_RELATIONSHIP'
                              and member['id'] in (rel['source_identity'],rel['target_identity'])
                              and rel['source_identity'] != rel['target_identity']
                              and rel['supporting_frame_count'] >= 2} & complete_peers
            event = event_by_id.get(member['event_id']) or {}
            support = set(group['source_frame_support'])
            prefix_frames = {round(float(o['timestamp'])*group['source_fps']) for o in event.get('observations', [])
                             if len(_norm(o.get('text') or '')) >= 3
                             and full.startswith(_norm(o.get('text') or ''))
                             and _norm(o.get('text') or '') != full} & support
            if baseline_peers and len(prefix_frames) >= 2:
                target.update(basis='same_row_partial_prefix_left_and_bottom_proxy',
                              baseline_peer_ids=sorted(baseline_peers), prefix_support_frames=sorted(prefix_frames))
                plans.append((member,row,target,'partial_left_bottom'))
        # A composition needs at least two complete regions; don't turn an
        # isolated observation into a group override. Partial members stay explicit.
        full_planned_ids = {m['id'] for m,_,_,kind in plans if kind == 'full_bbox'}
        plans = [p for p in plans if p[3] == 'full_bbox'
                 or full_planned_ids.intersection(p[2]['baseline_peer_ids'])]
        if len(full_planned_ids) < 2:
            decision['status'] = 'insufficient_complete_member_geometry'
            continue
        # Do not throw away new members just because an earlier/later pose
        # contains a persistent title. Reuse its measured target as the static
        # anchor, but only when the observed pose is compatible (small drift,
        # comparable glyph extent, and agreement between all full anchors).
        if shared:
            anchors = []
            for m,row,target,kind in plans:
                if m['id'] not in shared or kind != 'full_bbox':
                    continue
                prior = row.get('source_position_target') or {}
                if not prior.get('composition_pattern_id'):
                    anchors = []
                    break
                a,b,c,d = prior['bbox_xyxy_px']; x,y,z,w = target['bbox_xyxy_px']
                extent = min(d-b,w-y)
                dx,dy = (a+c-x-z)/2, (b+d-y-w)/2
                if prior.get('position_anchor_mode') == 'center_x_visible_bottom_y':
                    dy = d-w
                if (extent <= 0 or hypot(dx,dy) > .5*extent
                        or abs(log((c-a)/(z-x))) > .15
                        or abs(log((d-b)/(w-y))) > .15):
                    anchors = []
                    break
                anchors.append((dx,dy,extent))
            if not anchors:
                decision['status'] = 'incompatible_persistent_anchor'
                continue
            dx,dy = median(a[0] for a in anchors), median(a[1] for a in anchors)
            if any(hypot(a-dx,b-dy) > .15*h for a,b,h in anchors):
                decision['status'] = 'incompatible_persistent_anchor'
                continue
            # Complete new members only; partial reads cannot establish a new
            # pose from an alternate state without their own full geometry.
            plans = [p for p in plans if p[0]['id'] not in shared and p[3] == 'full_bbox']
            if not plans:
                decision['status'] = 'alternate_state_no_new_complete_member'
                continue
            for _,_,target,_ in plans:
                x,y,z,w = target['bbox_xyxy_px']
                target.update(bbox_xyxy_px=[x+dx,y+dy,z+dx,w+dy],
                              basis='same_frame_relative_to_persistent_anchor',
                              persistent_anchor_offset_px=[dx,dy])
            if any(not (0 <= t['bbox_xyxy_px'][0] < t['bbox_xyxy_px'][2] <= sw*sx
                        and 0 <= t['bbox_xyxy_px'][1] < t['bbox_xyxy_px'][3] <= sh*sy)
                   for _,_,t,_ in plans):
                decision['status'] = 'persistent_anchor_target_outside_frame'
                continue
            decision['persistent_anchor_ids'] = sorted(shared)
            decision['status'] = 'selected_compatible_persistent_state'
        else:
            decision['status'] = 'selected_static_pose'
        planned_ids = {m['id'] for m,_,_,_ in plans}
        baseline_ids = set()
        for rel in group['spatial_relationships']:
            pair = {rel['source_identity'], rel['target_identity']}
            if (rel['relationship_type'] == 'SAME_BASELINE'
                    and rel['consistency'] == 'STATIC_RELATIONSHIP'
                    and rel['supporting_frame_count'] >= 2
                    and pair <= (planned_ids | shared)
                    and any(pair <= set(line) for line in group['reading_order_rows'])):
                if all((by_id[i].get('source_position_target') or {}).get('position_anchor_mode') == 'center_x_visible_bottom_y'
                       for i in pair & shared):
                    baseline_ids.update(pair & planned_ids)
        claimed.update(planned_ids)
        for member,row,target,kind in plans:
            prior = row.get('source_position_target')
            if kind == 'full_bbox':
                if member['id'] in baseline_ids:
                    target['position_anchor_mode'] = 'center_x_visible_bottom_y'
                row['source_position_target'] = target
                # Preserve the individual calibration reference for unrelated
                # unmeasured captions; a group snapshot is a placement authority.
                row['composition_previous_size_target'] = row.get('source_size_target')
                row['source_size_target'] = {**target, 'width_px': target['bbox_xyxy_px'][2]-target['bbox_xyxy_px'][0],
                    'height_px': target['bbox_xyxy_px'][3]-target['bbox_xyxy_px'][1],
                    'frame_index': member['analyzer_frame_index'], 'observation_count': len(group['source_frame_support'])}
                row.pop('position_fallback_reason', None)
                row.pop('size_fallback_reason', None)
            else:
                row['composition_partial_anchor'] = target
            decision['members'].append({'ordinal': row['ordinal'], 'id': member['id'], 'text': row['text'],
                                       'mode': kind, 'window': member['window'], 'target': target,
                                       'previous_position_target': prior})
        for member,row in pairs:
            if not any(m['id'] == member['id'] for m in decision['members']):
                decision['members'].append({'ordinal': row['ordinal'], 'id': member['id'], 'text': row['text'],
                                           'mode': 'preserve_existing_geometry', 'window': member['window']})
    return result


def _measure_source_fills(root: Path, reel: str, rows: list[dict], groups: dict, fps: float) -> dict:
    """Refine per-caption solid fill from existing OCR regions, without another OCR pass.

    Reuse F09 glyph rendering/mask comparison; a dark, light or chromatic pixel
    cluster competes on shape, never on brightness or saturation preference.
    A failed/ambiguous match leaves the legacy estimate explicitly unverified.
    Runs in the existing configured OCR Python, not Resolve's Python.
    """
    from difflib import SequenceMatcher
    import cv2
    import numpy as np
    detector = _load('vc_f09_existing_glyph_detector', root / 'scripts/analysis/detect_caption_font_candidates.py')
    analysis = _json(root / 'data' / reel / 'analysis' / f'{reel}_caption_style.json')
    events = analysis['caption_style_events']
    source = root / 'input' / f'{reel}.mp4'
    cap = cv2.VideoCapture(str(source))
    cv2.setNumThreads(1)
    source_fps = cap.get(cv2.CAP_PROP_FPS)
    width, height = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH)), int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
    if not cap.isOpened() or not isfinite(source_fps) or source_fps <= 0 or min(width, height) <= 0:
        cap.release()
        raise ValueError('source_video_unavailable_for_fill_measurement')
    if (width, height) != (analysis['video_info']['width'], analysis['video_info']['height']):
        cap.release()
        raise ValueError('source_video_geometry_differs_from_caption_analysis')

    def palette(crop, hint):
        # Quantized observed RGB clusters, deterministic; no preferred color family.
        pixels = cv2.cvtColor(crop, cv2.COLOR_BGR2RGB).reshape(-1, 3)
        q = pixels.astype(np.int32) // 24
        keys = q[:, 0]*121 + q[:, 1]*11 + q[:, 2]
        counts = np.bincount(keys, minlength=1331)
        colors = []
        for k in np.argsort(-counts, kind='stable')[:16]:
            if counts[k] == 0:
                break
            c = np.median(pixels[keys == k], axis=0).astype(int)
            if all(np.linalg.norm(c - other) >= 35 for other in colors):
                colors.append(c)
        if hint is not None and all(np.linalg.norm(np.asarray(hint)-c) >= 20 for c in colors):
            colors.append(np.asarray(hint))
        return colors

    def observations(row):
        start, end = row['start_frame']/fps, (row['start_frame']+row['duration'])/fps
        token = _norm(row['text'])
        candidates = []
        for event in events:
            # Only the same observed event text in the current caption interval.
            # OCR spelling variation can be admitted, but partial-word fragments cannot.
            observations = event.get('observations', [])
            if _norm(event.get('text') or '') != token:
                # The event label can be a transcript fragment even after a
                # complete visual phrase was recovered by the compiler. Reuse
                # its proven position identity and repeated direct OCR reads;
                # never borrow color evidence from a merely similar phrase.
                target = row.get('source_position_target') or {}
                if not target.get('source_event_id') or target['source_event_id'] != event.get('event_id'):
                    continue
                observations = _direct_phrase_samples(event, row['text'], start, end)
            for obs in observations:
                t = float(obs['timestamp'])
                observed = _norm(obs.get('text') or '')
                if not token or not start <= t < end or SequenceMatcher(None, observed, token).ratio() < .72 or len(observed) < .75*len(token):
                    continue
                b = detector.valid_bbox(obs.get('bbox'), width, height)
                if not b:
                    continue
                x1,y1,x2,y2 = b
                distance = hypot(row['center'][0]-(x1+x2)/(2*width), row['center'][1]-(1-(y1+y2)/(2*height)))
                candidates.append((obs,event,b,distance))
        if not candidates:
            return []
        nearest = min(v[3] for v in candidates)
        candidates = [v for v in candidates if v[3] <= nearest + .05]
        candidates.sort(key=lambda v: (-float(v[0].get('caption_score', 0)), v[3], float(v[0]['timestamp'])))
        selected, seen = [], set()
        for obs,event,b,distance in candidates:
            frame_index = round(float(obs['timestamp'])*source_fps)
            if frame_index in seen or not 0 <= frame_index < int(cap.get(cv2.CAP_PROP_FRAME_COUNT)):
                continue
            seen.add(frame_index)
            selected.append((frame_index,obs,event,b))
        if len(selected) > 3:
            # Quality first, then sample other parts of the visible interval.
            ordered = sorted(selected, key=lambda v:v[0])
            selected = list({v[0]:v for v in [selected[0],ordered[0],ordered[-1]]}.values())
            if len(selected) < 3:
                selected.extend(v for v in ordered if v[0] not in {x[0] for x in selected} and len(selected)<3)
        return selected

    # Decode the source once in frame order. Keep only small OCR crops, not
    # whole frames, and avoid expensive repeated seeks through the same GOP.
    targets = {str(row['ordinal']):observations(row) for row in rows}
    requests = {}
    for ordinal, items in targets.items():
        for index,obs,event,b in items:
            requests.setdefault(index,[]).append((ordinal,b))
    crops = {}
    for index in range(max(requests,default=-1)+1):
        if not cap.grab():
            break
        if index not in requests:
            continue
        ok,frame = cap.retrieve()
        if not ok or frame is None:
            continue
        for ordinal,b in requests[index]:
            x1,y1,x2,y2 = b
            crop = frame[y1:y2,x1:x2]
            h,w = crop.shape[:2]
            factor = min(1., 80/h, 360/w)
            if factor < 1:
                crop = cv2.resize(crop,(max(3,round(w*factor)),max(3,round(h*factor))),interpolation=cv2.INTER_AREA)
            crops[(ordinal,index)] = crop.copy()

    def measure(row):
        chosen = groups[row['style_id']]['static']['candidate']['selected_recipe_px']
        face = {'path': chosen.get('font_file') or '', 'index': chosen.get('font_index', 0),
                'reference_variable_weight': chosen.get('font_variable_weight'),
                'variable_axes': groups[row['style_id']]['static']['candidate'].get('font_source', {}).get('variable_axes', [])}
        fallback = {'basis': 'legacy_fcpxml_fill_unverified', 'source_observation_count': 0}
        samples, seen = [], set()
        for frame_index,obs,event,b in targets[str(row['ordinal'])]:
            crop = crops.get((str(row['ordinal']),frame_index))
            if crop is None:
                continue
            seen.add(frame_index)
            h,w = crop.shape[:2]
            rendered = detector.render_mask(face, row['text'], (w,h), round(h*.88), (0,0,w,h), 0)
            if rendered is None:
                continue
            rgb = cv2.cvtColor(crop, cv2.COLOR_BGR2RGB)
            hint = detector.parse_hex_color((event.get('colors') or {}).get('fill'))
            ranked = []
            for color in palette(crop, hint):
                mask = detector.largest_reasonable_components(detector.color_distance_mask(crop, [color.tolist()], 38))
                if not detector.source_mask_usable(mask, (0,0,w,h)):
                    continue
                metric = detector.mask_score(mask, rendered)
                pixels = rgb[mask>0]
                if len(pixels) < 12:
                    continue
                fill = np.median(pixels,axis=0).astype(int).tolist()
                ranked.append((metric['score'], metric.get('iou',0), fill))
            ranked.sort(reverse=True)
            if ranked:
                score,iou,fill = ranked[0]
                other = next((v[0] for v in ranked[1:] if hypot(*[a-b for a,b in zip(fill,v[2])]) > 50), 0.)
                margin = score-other
                if score >= .58 and iou >= .25 and margin >= .035:
                    samples.append({'rgb':fill, 'shape_score':score, 'iou':iou, 'color_margin':round(margin,6),
                                    'source_event_id':event.get('event_id'), 'source_frame':frame_index,
                                    'timestamp':obs['timestamp']})
        fallback['source_observation_count'] = len(seen)
        fallback['qualified_samples'] = len(samples)
        if not samples:
            return fallback
        # Consensus among real pixel measurements. If the color changes during
        # animation or competing candidates remain, don't fabricate one exact color.
        clusters = [[b for b in samples if hypot(*[x-y for x,y in zip(a['rgb'],b['rgb'])]) <= 50] for a in samples]
        best = max(clusters,key=lambda c:(len(c),sum(v['shape_score'] for v in c)))
        if len(best) <= len(samples)/2 or (len(best)<2 and not (best[0]['shape_score']>=.70 and best[0]['color_margin']>=.08)):
            return fallback
        return {'basis':'source_pixel_glyph_shape_fill_estimate', 'rgb':np.median([v['rgb'] for v in best],axis=0).astype(int).tolist(),
                'source_observation_count':len(seen), 'qualified_samples':len(samples), 'support':best}
    try:
        return {str(row['ordinal']):measure(row) for row in rows}
    finally:
        cap.release()


def _source_fills_from_ocr_python(root: Path, reel: str, rows: list[dict], groups: dict, fps: float) -> dict:
    """Use the same local interpreter as the existing F09 matcher."""
    import subprocess
    import sys
    if str(root) not in sys.path:
        sys.path.insert(0, str(root))
    from video_cloner.config import RuntimeConfig
    config = RuntimeConfig.load(root)
    request = {'root':str(root), 'reel':reel, 'rows':rows, 'groups':groups, 'fps':fps}
    proc = subprocess.run([str(config.python_ocr), str(Path(__file__).resolve()), '--measure-source-fills'],
                          input=json.dumps(request), capture_output=True, text=True, encoding='utf-8', cwd=str(root))
    if proc.returncode != 0:
        raise RuntimeError(f'source_fill_measurement_failed:{proc.stderr[-1500:]}')
    result = json.loads(proc.stdout)
    if set(result) != {str(r['ordinal']) for r in rows}:
        raise RuntimeError('source_fill_measurement_incomplete')
    return result


def _native_text_rect(text: Any, frame: int, width: int, height: int) -> tuple[float, float, float, float]:
    out = text.FindMainOutput(1)
    if out is None:
        raise ValueError('missing_text_output')
    bounds = out.GetDoD(frame)
    if isinstance(bounds, dict):
        bounds = [bounds[k] for k in (1, 2, 3, 4)]
    if not isinstance(bounds, (list, tuple)) or len(bounds) != 4:
        raise ValueError('unexpected_native_bounds')
    l, b, r, t = map(float, bounds)
    w, h = r-l, t-b
    if not (all(isfinite(v) for v in (l,b,r,t)) and 0 < w < width and 0 < h < height):
        raise ValueError('empty_full_frame_or_invalid_native_bounds')
    return l, b, r, t


def _native_text_bounds(text: Any, frame: int, width: int, height: int) -> tuple[float, float]:
    l,b,r,t = _native_text_rect(text, frame, width, height)
    return r-l, t-b


def _font_options(style_id: str, groups: dict, profiles: dict) -> list[dict]:
    """Only editor-approved fonts first; native-probed emergency font last."""
    pair = groups[style_id]['static']
    options = []
    def add(candidate, source, group):
        recipe = candidate.get('selected_recipe_px') or {}
        family, face = recipe.get('font_family'), recipe.get('font_face')
        if not isinstance(family, str) or not isinstance(face, str):
            return
        family, face = family.strip(), face.strip()
        if not family or not face or family == '--' or face == '--':
            return
        if not any((o['font'], o['face']) == (family, face) for o in options):
            options.append({'font': family, 'face': face, 'source': source, 'group': group})
    add(pair['candidate'], 'editor_primary', style_id)
    rank = pair.get('fallback_rank')
    if rank is not None:
        candidates = profiles.get(style_id, {}).get('top_three_combinations') or []
        if type(rank) is not int or not 1 <= rank <= len(candidates):
            raise ValueError(f'invalid_editor_font_fallback_rank:{style_id}')
        backup = candidates[rank-1]
        if backup.get('integrated_status') != 'rendered_provisional_complete_candidate' or not backup.get('selected_recipe_px'):
            raise ValueError(f'unrendered_editor_font_fallback:{style_id}')
        add(backup, 'editor_approved_top3_backup', style_id)
    for other in sorted(groups):
        if other != style_id:
            add(groups[other]['static']['candidate'], 'editor_selected_other_group', other)
    add({'selected_recipe_px': {'font_family': 'Arial', 'font_face': 'Regular'}},
        'emergency_readable_font_not_editor_selected', None)
    return options


def _resolve_native_font(text: Any, comp: Any, row: dict, writes: dict,
                         style_writer: Any, options: list[dict]) -> dict:
    """A file/SetInput readback is not proof that Fusion can render a font.

    Probe the real caption after Unlock at a safe centered size to isolate font
    availability from placement. Restore the original geometry before fitting.
    """
    frame = int((comp.GetAttrs() or {}).get('COMPN_RenderStart', 0)) + row['duration']//2
    probe_size = min(0.02, 0.8 / max(1, len(row['text'])))
    style_writer(text, {'Size': probe_size, 'Center': [0.5, 0.5]})
    attempts = []
    for option in options:
        try:
            style_writer(text, {'Font': option['font'], 'Style': option['face']})
            bounds = _native_text_rect(text, frame, row['frame_width'], row['frame_height'])
        except Exception as exc:
            attempts.append({**option, 'error': f'{type(exc).__name__}: {exc}'})
            continue
        style_writer(text, {'Size': writes['Size'], 'Center': writes['Center']})
        return {'requested_font': writes['Font'], 'requested_face': writes['Style'],
                'effective_font': option['font'], 'effective_face': option['face'],
                'basis': option['source'], 'source_group': option['group'],
                'probe_bounds_lbrt': list(bounds), 'rejected': attempts}
    # Do not mark an empty replacement applied or disable its original Basic Title.
    raise RuntimeError(f'no_native_renderable_font:{row["ordinal"]}:{attempts!r}')


def _fit_static_size(flash: Any, text: Any, comp: Any, row: dict, seed: float,
                     group_scales: dict) -> dict:
    """Measure the selected font in Fusion, then adjust size with aspect ratio intact."""
    target = row.get('source_size_target')
    group = row.get('font_calibration_key', row['style_id'])
    result = {'seed_fusion_size': seed, 'final_fusion_size': seed, 'source_target': target}
    if target is None and row.get('size_fallback_reason'):
        result['reason'] = row['size_fallback_reason']
    if target is not None:
        frame = int((comp.GetAttrs() or {}).get('COMPN_RenderStart', 0)) + row['duration']//2
        try:
            w, h = _native_text_bounds(text, frame, row['frame_width'], row['frame_height'])
        except Exception as exc:
            result['measurement_error'] = f'{type(exc).__name__}: {exc}'
        else:
            # Equal relative weight to width and height: minimizes squared log errors
            # without independently stretching either axis or guessing renderer units.
            ratio = sqrt((target['width_px']/w) * (target['height_px']/h))
            size = seed * ratio
            _write(flash, text, 'Size', size, row['ordinal'])
            result.update(basis='native_dod_fit_to_source_ocr_bounds', final_fusion_size=size,
                          native_before_px=[w,h], measured_scale=ratio)
            try:
                after = _native_text_bounds(text, frame, row['frame_width'], row['frame_height'])
                result['native_after_px'] = list(after)
                result['width_ratio_after'] = after[0]/target['width_px']
                result['height_ratio_after'] = after[1]/target['height_px']
                # Only use actual observed size response as evidence for fallback.
                if abs(log(after[0]/w)-log(ratio)) < .25 and abs(log(after[1]/h)-log(ratio)) < .25:
                    calibration = row.get('composition_previous_size_target', target)
                    if calibration is not None:
                        calibration_ratio = sqrt((calibration['width_px']/w) * (calibration['height_px']/h))
                        group_scales.setdefault(group, []).append(calibration_ratio)
            except Exception as exc:
                result['post_measurement_error'] = f'{type(exc).__name__}: {exc}'
            return result
    # No trustworthy matching observation: preserve the individual old size
    # proportions, using only calibration learned in this same run. Not measured.
    factors = group_scales.get(group, [])
    if factors:
        basis = 'estimated_from_same_style_native_calibration'
    else:
        factors = [v for values in group_scales.values() for v in values]
        basis = 'estimated_from_all_styles_native_calibration' if factors else 'unmeasured_legacy_seed'
    if factors:
        size = seed * median(factors)
        _write(flash, text, 'Size', size, row['ordinal'])
        result['final_fusion_size'] = size
    result['basis'] = basis
    return result


def _fit_static_position(text: Any, comp: Any, row: dict, center: list[float],
                         style_writer: Any) -> dict:
    """Translate native glyph bounds to the source center or proven row-edge proxy.

    Source boxes are top-left XYXY; Fusion DoD is bottom-left LBRT. This is
    static placement only, not a reconstruction of source position animation.
    """
    partial = row.get('composition_partial_anchor') if not row.get('source_position_target') else None
    target = row.get('source_position_target') or partial
    result = {'basis': 'legacy_fcpxml_position_unverified', 'source_target': target,
              'seed_center': list(center), 'final_center': list(center)}
    if target is None:
        result['reason'] = row.get('position_fallback_reason', 'no_exact_in_interval_source_observation')
        return result
    width, height = row['frame_width'], row['frame_height']
    frame = int((comp.GetAttrs() or {}).get('COMPN_RenderStart', 0)) + row['duration']//2
    x1,y1,x2,y2 = target['bbox_xyxy_px']
    tx,ty = (x1+x2)/2, height-(y1+y2)/2
    bottom_aligned = bool(partial or target.get('position_anchor_mode') == 'center_x_visible_bottom_y')
    success_basis = ('native_dod_partial_prefix_anchor' if partial else
                     'native_dod_coupled_row_bottom_proxy' if bottom_aligned else None)
    if partial:
        tx,ty = x1,height-y2
        result['target_left_bottom_px'] = [tx,ty]
    elif bottom_aligned:
        ty = height-y2
        result['target_center_x_bottom_y_px'] = [tx,ty]
    else:
        result['target_center_px_bottom_left'] = [tx,ty]
    try:
        l,b,r,t = _native_text_rect(text, frame, width, height)
    except Exception as exc:
        result['reason'] = f'native_measurement_failed:{type(exc).__name__}:{exc}'
        return result
    cx,cy = (l if partial else (l+r)/2), (b if bottom_aligned else (b+t)/2)
    dx,dy = tx-cx,ty-cy
    error = hypot(dx,dy)
    result.update(native_before_lbrt=[l,b,r,t], error_before_px=error)
    if error <= 1:
        result.update(basis=success_basis or 'native_dod_already_at_source_center', native_after_lbrt=[l,b,r,t], error_after_px=error)
        return result
    proposed = [center[0]+dx/width, center[1]+dy/height]
    if not all(0 <= v <= 1 for v in proposed):
        result['reason'] = 'corrected_anchor_outside_normalized_frame'
        return result
    # Use the same proven point-input setter, with the composition unlocked.
    try:
        style_writer(text, {'Center': proposed})
        al,ab,ar,at = _native_text_rect(text, frame, width, height)
        acx,acy = (al if partial else (al+ar)/2), (ab if bottom_aligned else (ab+at)/2)
        after_error = hypot(tx-acx, ty-acy)
        # A pure translation must not resize text or increase position error.
        # Allow raster rounding at the native bounds, not arbitrary offsets.
        if after_error >= error or abs((ar-al)-(r-l)) > 2 or abs((at-ab)-(t-b)) > 2:
            if target.get('composition_pattern_id'):
                result['rejected_translation'] = {'center': proposed, 'bounds_lbrt': [al,ab,ar,at],
                                                  'error_px': after_error}
            raise ValueError('native_translation_did_not_preserve_geometry_or_improve_position')
    except Exception as exc:
        # Restore the seed before trying a bounded, measured translation in
        # two smaller steps for a composition member. Do not relax the native
        # extent check or turn an unverified legacy placement into a pass.
        style_writer(text, {'Center': list(center)})
        result['reason'] = f'position_correction_reverted:{type(exc).__name__}:{exc}'
        if not target.get('composition_pattern_id'):
            return result
        best = list(center)
        best_error = error
        best_bounds = (l,b,r,t)
        attempts = []
        for fraction in (.5, 1.):
            bl,bb,br,bt = best_bounds
            bx,by = (bl if partial else (bl+br)/2), (bb if bottom_aligned else (bb+bt)/2)
            candidate = [best[0]+fraction*(tx-bx)/width, best[1]+fraction*(ty-by)/height]
            if not all(0 <= v <= 1 for v in candidate):
                break
            try:
                style_writer(text, {'Center': candidate})
                bounds = _native_text_rect(text, frame, width, height)
                cl,cb,cr,ct = bounds
                measured = hypot(tx-(cl if partial else (cl+cr)/2), ty-(cb if bottom_aligned else (cb+ct)/2))
                attempts.append({'center': candidate, 'bounds_lbrt': list(bounds), 'error_px': measured})
                if measured < best_error and abs((cr-cl)-(r-l)) <= 2 and abs((ct-cb)-(t-b)) <= 2:
                    best,best_error,best_bounds = candidate,measured,bounds
                else:
                    style_writer(text, {'Center': best})
            except Exception as retry_exc:
                attempts.append({'error': f'{type(retry_exc).__name__}:{retry_exc}'})
                style_writer(text, {'Center': best})
        result['composition_translation_retry'] = attempts
        if best_error >= error:
            return result
        try:
            al,ab,ar,at = _native_text_rect(text, frame, width, height)
            after_error = hypot(tx-(al if partial else (al+ar)/2), ty-(ab if bottom_aligned else (ab+at)/2))
            if after_error >= error or abs((ar-al)-(r-l)) > 2 or abs((at-ab)-(t-b)) > 2:
                raise ValueError('retry_geometry_not_verified')
        except Exception as retry_exc:
            style_writer(text, {'Center': list(center)})
            result['reason'] = f'composition_retry_reverted:{type(retry_exc).__name__}:{retry_exc}'
            return result
        proposed = best
        result.pop('reason', None)
    # A partial improvement is useful, but a residual cannot be reported as
    # a verified composition target, whether the first write or retry helped.
    if target.get('composition_pattern_id') and after_error > 1:
        result.update(final_center=proposed, native_after_lbrt=[al,ab,ar,at],
                      error_after_px=after_error, basis='native_dod_composition_partial_translation',
                      reason='composition_target_residual_unresolved')
        return result
    result.update(basis=success_basis or 'native_dod_translated_to_source_ocr_center', final_center=proposed,
                  native_after_lbrt=[al,ab,ar,at], error_after_px=after_error)
    return result


def _name(obj: Any) -> str:
    try:
        return str(obj.GetName() or "") if obj is not None else ""
    except Exception:
        return ""


def _identity(obj: Any) -> str:
    try:
        return str(obj.GetUniqueId() or "") if obj is not None else ""
    except Exception:
        return ""


def _native_pop_contract(text: str) -> None:
    """Accept only the specific Bold Pop visible animation from the selected asset.

    The selected static recipes disable native shadow, so the visible chain is
    Canvas(alpha 0) -> Merge(Cap TextPlus) with Bold Pop's native Blend/Size.
    The native hidden shadow branch is intentionally omitted.
    """
    if text.count('Caption_Bold_Pop = MacroOperator') != 1 or text.count('Over2 = Merge {') != 1:
        raise ValueError('unsupported_native_bold_pop_graph')
    block = text.split('Over2 = Merge {', 1)[1]
    blend = re.search(r'Blend = Input\s*\{\s*Value = 1,\s*Expression = "([^"]+)"', block)
    size = re.search(r'Size = Input\s*\{\s*Value = 1,\s*Expression = "([^"]+)"', block)
    expected_blend = '(1-(1-min(max((time-comp.RenderStart)/Anim.NumberIn1,0),1))^3)*(1-(1-min(max((comp.RenderEnd-time)/Anim.NumberIn2,0),1))^3)'
    expected_size = '(1+0.22*sin(min(max((time-comp.RenderStart)/Anim.NumberIn1,0),1)*3.14159265)*(1-min(max((time-comp.RenderStart)/Anim.NumberIn1,0),1)))*(1-(1-min(max((time-comp.RenderStart)/Anim.NumberIn1,0),1))^3)'
    if not blend or blend.group(1) != expected_blend or not size or size.group(1) != expected_size:
        raise ValueError('selected_native_animation_expressions_changed')


def _pop_frame_values(duration: int) -> list[tuple[float, float]]:
    """Adapt selected Bold Pop motion without hiding short-lived caption text.

    Native fade/scale both start at zero. For 2-5 frame words this can hide
    most of the text even though the Fusion graph and clip exist. Keep a
    readable scale/alpha at every displayed frame, preserving a small pop for
    short words and the native curves (clamped) for longer captions.
    """
    if duration <= 0:
        raise ValueError('bad_caption_frame_count')
    if duration == 1:
        return [(1.0, 1.0)]
    if duration <= 5:
        # At 2-5 frames there is no room for both a fade-in and fade-out.
        # One small size pop keeps the editor's choice without blank frames.
        return [(1.0, 0.96 if frame == 0 else
                 (1.04 if frame == 1 and duration >= 3 else 1.0))
                for frame in range(duration)]

    if duration < 10:
        enter = max(1, min(6, round((duration - 1) * .6)))
        leave = max(1, min(4, (duration - 1) - enter))
    else:
        enter, leave = 6, 4
    end = duration - 1
    values = []
    for frame in range(duration):
        u = min(1.0, max(0.0, frame / enter))
        v = min(1.0, max(0.0, (end - frame) / leave))
        ease_in = 1.0 - (1.0 - u) ** 3
        ease_out = 1.0 - (1.0 - v) ** 3
        native_blend = ease_in * ease_out
        native_size = (1.0 + .22 * sin(u * 3.14159265) * (1.0 - u)) * ease_in
        if duration < 10:
            # Keep every frame fully opaque; retain the visible pop movement.
            blend = 1.0
            size = max(0.95, native_size)
        else:
            # Original cubic easing remains, but neither end of a word vanishes.
            blend = max(0.90, native_blend)
            size = max(0.93, native_size)
        values.append((blend, size))
    return values


def _write(flash: Any, tool: Any, key: str, value: Any, ordinal: int) -> None:
    result = flash.set_input(tool, key, value)
    if result.get('ok') is not True:
        raise RuntimeError(f'fusion_static_input_failed:{ordinal}:{key}')


def _configure_caption(flash: Any, item: Any, row: dict, recipe: dict,
                       oss002_style_writer: Any, static_only: bool = False,
                       group_scales: dict | None = None,
                       font_options: list[dict] | None = None) -> dict:
    ordinal = row['ordinal']
    comp, ci = flash.get_or_create_comp(item)
    if comp is None:
        raise RuntimeError(f'caption_fusion_comp_missing:{ordinal}:{ci!r}')
    locked = False
    try:
        if callable(getattr(comp, 'Lock', None)):
            comp.Lock(); locked = True
        output = flash.find_tool(comp, 'MediaOut')
        if output is None:
            raise RuntimeError(f'caption_media_out_missing:{ordinal}')
        canvas = flash.safe_call(comp, 'AddTool', 'Background', -32768, -32768, default=None)
        text = flash.safe_call(comp, 'AddTool', 'TextPlus', -32768, -32768, default=None)
        merge = flash.safe_call(comp, 'AddTool', 'Merge', -32768, -32768, default=None)
        if canvas is None or text is None or merge is None:
            raise RuntimeError(f'caption_native_tools_missing:{ordinal}')
        def connect_graph():
            for src, dest, inp in ((canvas, merge, 'Background'), (text, merge, 'Foreground'), (merge, output, 'Input')):
                connected = flash.connect_tool(src, dest, inp)
                if connected.get('ok') is not True:
                    raise RuntimeError(f'caption_native_connection_failed:{ordinal}:{inp}:{connected!r}')

        if static_only:
            # Finish structural edits first. SetInput under Lock can read back
            # correctly while the Resolve timeline still renders stale values.
            connect_graph()
            if locked:
                comp.Unlock()
                locked = False

        for key, value in {'UseFrameFormatSettings': 1, 'TopLeftAlpha': 0.0}.items():
            _write(flash, canvas, key, value, ordinal)

        writes = _static_writes(row, recipe)
        family, face = writes['Font'], writes['Style']
        # Reuse the already-proven OSS002 full static style setter/readback.
        # Its input semantics include Text+ shading elements 1/2/3 and point inputs.
        font_fit = None
        if static_only:
            # Write non-font inputs first, then test the requested family/face
            # and editor-approved fallbacks in the actual unlocked Text+ node.
            oss002_style_writer(text, {k: v for k, v in writes.items() if k not in ('Font', 'Style')})
            font_fit = _resolve_native_font(text, comp, row, writes, oss002_style_writer, font_options or [])
            family, face = font_fit['effective_font'], font_fit['effective_face']
            row['font_calibration_key'] = (row['style_id'], family, face)
        else:
            if not family or not face:
                raise ValueError('selected_font_missing')
            oss002_style_writer(text, writes)

        size_fit = None
        if static_only and group_scales is not None:
            size_fit = _fit_static_size(flash, text, comp, row, writes['Size'], group_scales)
        position_fit = None
        if static_only:
            position_fit = _fit_static_position(text, comp, row, writes['Center'], oss002_style_writer)
        if not static_only:
            connect_graph()
        if static_only:
            _write(flash, merge, 'Blend', 1.0, ordinal)
            _write(flash, merge, 'Size', 1.0, ordinal)
            frame = int((comp.GetAttrs() or {}).get('COMPN_RenderStart', 0)) + row['duration']//2
            # Verify the final native glyph bounds before disabling the Basic Title.
            font_fit['final_bounds_lbrt'] = list(_native_text_rect(text, frame, row['frame_width'], row['frame_height']))
        else:
            frames = _pop_frame_values(int(row['duration']))
            for channel, pos in (('Blend', 0), ('Size', 1)):
                attach = flash.ensure_bezier_modifier(comp, merge, channel)
                if attach.get('ok') is not True:
                    raise RuntimeError(f'caption_native_modifier_failed:{ordinal}:{channel}:{attach!r}')
                for frame, sample in enumerate(frames):
                    written = flash.write_animated_scalar(merge, channel, frame, sample[pos])
                    if written.get('ok') is not True:
                        raise RuntimeError(f'caption_pop_keyframe_failed:{ordinal}:{channel}:{frame}')
                for frame in sorted({0, len(frames) // 2, len(frames) - 1}):
                    result = flash.read_input(merge, channel, frame)
                    if result.get('ok') is not True or not flash.numeric_close(result.get('value'), frames[frame][pos], .001):
                        raise RuntimeError(f'caption_pop_keyframe_readback_failed:{ordinal}:{channel}:{frame}')
        return {'ordinal': ordinal, 'style_id': row['style_id'], 'duration': row['duration'],
                'font': family, 'face': face, 'text': row['text'], 'font_fit': font_fit,
                'native_preset': None if static_only else 'Bold Pop', 'native_frame_sampled': not static_only and row['duration'] > 5,
                'animation_visibility_policy': ('static_full_hold' if static_only else 'short_pop_no_fade' if row['duration'] <= 5 else
                                                'native_size_with_full_opacity' if row['duration'] < 10 else
                                                'native_curves_clamped_to_readable_minima'),
                'source_fcpxml_size': row['source_fcp_font_size'],
                'fusion_size_from_oss002': round(writes['Size'], 6),
                'size_fit': size_fit,
                'position_fit': position_fit,
                'per_caption_color': True,
                'source_fill': row.get('source_fill'),
                'applied_fill_rgb': [round(writes[k]*255) for k in ('Red1','Green1','Blue1')],
                'group_outline_enabled': bool(writes['Enabled2']),
                'group_shadow_enabled': bool(writes['Enabled3']),
                'shadow_blur_applied': False,
                'fill_opacity_trial': writes['Alpha1'],
                'source_alignment': row['alignment'],
                'style_readback': 'oss002_verified'}
    finally:
        if locked:
            try: comp.Unlock()
            except Exception: pass


def run(resolve: Any, context: dict) -> dict:
    """One derivative, one imported RGBA media item, no GUI/page switching."""
    result = {'ok': False, 'task_id': TASK, 'applied': 0, 'skipped': 0,
              'original_timeline_untouched': None, 'visual_fidelity_verified': False,
              'source_motion_similarity_verified': False, 'failures': [],
              'application_mechanism': 'shared_transparent_rgba_carrier_direct_Fusion_nodes'}
    derivative = None
    try:
        payload = context['command']['payload']
        command = context['command']
        static_only = payload.get('static_only') is True
        if command.get('task') != TASK or command.get('mode') != MODE or payload.get('canary_one_caption') is True:
            raise ValueError('full_rollout_command_identity')
        root = Path(payload['repository_root']).resolve()
        if not (root / 'AGENTS.md').is_file():
            raise ValueError('repository_identity')
        paths = {key: _inside(root, payload[name]) for key, name in (
            ('selection', 'selection_path'), ('static', 'static_path'),
            ('animation', 'animation_path'), ('fcpxml', 'fcpxml_path'))}
        for key, hash_name in (('selection','selection_sha256'),('static','static_sha256'),
                               ('animation','animation_sha256'),('fcpxml','fcpxml_sha256')):
            if _sha(paths[key]) != payload[hash_name]:
                raise ValueError(f'input_changed:{key}')
        selections = _json(paths['selection'])
        reel = selections.get('reel_id')
        if (selections.get('schema') != 'vc_f09.editor_selections.v1'
                or selections.get('selection_provenance') not in ('human_editor_selected_in_powershell', 'human_editor_selected_in_html')
                or selections.get('apply_status') != 'not_applied_to_resolve'
                or reel != payload['reel_id'] or not selections.get('groups')):
            raise ValueError('editor_selection_identity')
        if selections['f09_inputs_sha256'] != {
                'static_top3_sha256': _sha(paths['static']),
                'animation_top3_sha256': _sha(paths['animation'])}:
            raise ValueError('stale_editor_selection')
        if not static_only:
            native = Path(next(iter(selections['groups'].values()))['animation']['verified_native_setting_path_at_selection'])
            if not native.is_file() or _sha(native) != payload['native_sha256']:
                raise ValueError('native_preset_changed')
            _native_pop_contract(native.read_text(encoding='utf-8-sig'))
        for style_id, pair in selections['groups'].items():
            if pair['static']['decision'] != 'candidate':
                raise ValueError(f'missing_editor_static_choice:{style_id}')
            recipe = pair['static']['candidate']['selected_recipe_px']
            if not static_only and not Path(recipe['font_file']).is_file():
                raise ValueError(f'invalid_editor_style_or_font:{style_id}')
            if not static_only:
                anim = pair['animation']
                if (anim['decision'] != 'candidate' or anim['candidate']['preset'] != 'Bold Pop'
                        or anim['candidate']['setting_sha256'] != payload['native_sha256']):
                    raise ValueError(f'invalid_editor_animation:{style_id}')
        if static_only and _sha(root / 'data' / reel / 'analysis' / f'{reel}_caption_style.json') != payload['caption_style_sha256']:
            raise ValueError('caption_style_changed_since_owner_review')
        if static_only:
            approvals = selections.get('confirmed_style_groups')
            if (selections.get('selection_provenance') != 'human_editor_selected_in_html'
                    or selections.get('fcpxml_sha256') != _sha(paths['fcpxml'])
                    or selections.get('caption_style_sha256') != payload['caption_style_sha256']
                    or not isinstance(approvals, dict)
                    or approvals != payload.get('confirmed_style_groups')):
                raise ValueError('stale_or_missing_html_caption_assignments')
            profiles = _json(paths['static']).get('visual_proofs_by_profile') or {}
            native_font_options = {gid: _font_options(gid, selections['groups'], profiles)
                                   for gid in selections['groups']}
        static_doc = _json(paths['static'])
        rows, counts = plan_titles(root, selections, paths['fcpxml'], payload.get('confirmed_style_groups'), static_doc)
        result['mapping'] = counts
        if counts['ready'] < 1 or (static_only and counts['ready'] != counts['total']):
            raise ValueError(f'caption_mapping_requires_owner_confirmation:{counts}')
        result['static_color_policy'] = 'individual_fcpxml_fill_for_every_caption'
        result['static_only'] = static_only
        result['confirmed_style_groups'] = payload.get('confirmed_style_groups', {})
        selected_rows = [row for row in rows if row['style_id']]
        if static_only:
            analysis = _json(root / 'data' / reel / 'analysis' / f'{reel}_caption_style.json')
            tree = ET.parse(paths['fcpxml']).getroot()
            fps = 1 / _time(tree.find('./resources/format').get('frameDuration'))
            mapping = _source_geometry_mapping(analysis.get('video_info') or {}, counts['width'], counts['height'], tree)
            result['source_geometry_mapping'] = mapping
            for row in selected_rows:
                row['frame_height'] = counts['height']
            _attach_source_size_targets(selected_rows, analysis['caption_style_events'], fps,
                                        counts['width'], counts['height'], mapping)
            authority = {}
            if payload.get('compiler_report_path'):
                compiler_path = _inside(root, payload['compiler_report_path'])
                if _sha(compiler_path) != payload.get('compiler_report_sha256'):
                    raise ValueError('compiler_report_changed_since_queue')
                authority = _compiler_layout_authority(compiler_path, payload['fcpxml_sha256'],
                                                       payload['caption_style_sha256'], reel)
            result['composition_application'] = _attach_coupled_layout_targets(
                selected_rows, authority, analysis['caption_style_events'], fps, mapping)
            fills = _source_fills_from_ocr_python(root, reel, selected_rows, selections['groups'], fps)
            for row in selected_rows:
                row['source_fill'] = fills[str(row['ordinal'])]
            result['static_color_policy'] = 'source_glyph_pixel_estimate_with_explicit_legacy_fallback'
            result['color_fit_counts'] = dict(Counter(v['basis'] for v in fills.values()))
        flash = _load('vc_f09_flash', MODULE_DIR / 'advanced_transition_flash_application_v1.py')
        phase6 = _load('vc_f09_phase6', MODULE_DIR / 'video_cloner_phase6_textplus_application.py')
        native_rep = _load('vc_f09_oss002', MODULE_DIR / 'oss002_oss_animation_representative_batch.py')
        manager = resolve.GetProjectManager()
        project = manager.GetCurrentProject() if manager else None
        if project is None or _name(project) != payload['expected_project']:
            raise ValueError(f'Resolve_project_mismatch:{_name(project)}')
        pool = project.GetMediaPool()
        originals = [project.GetTimelineByIndex(i) for i in range(1, int(project.GetTimelineCount()) + 1)]
        matches = [row for row in originals if _name(row) == payload['source_timeline_name']]
        if len(matches) != 1 or any(_name(row) == payload['derivative_timeline_name'] for row in originals):
            raise ValueError('source_or_derivative_timeline_identity')
        source = matches[0]
        start_frame = int(source.GetStartFrame() or 0)
        basic = native_rep.canary.basic_title_rows(source)
        for row in selected_rows:
            matching = [b for b in basic if b['track'] == row['lane']+1
                        and b['start']-start_frame == row['start_frame'] and b['duration'] == row['duration']
                        and b['text_readback'] in (None, row['text'])]
            if len(matching) != 1:
                raise ValueError(f'source_basic_title_not_unique:{row["ordinal"]}')
        source_before = phase6.timeline_snapshot(source)
        current_before = project.GetCurrentTimeline()
        derivative = source.DuplicateTimeline(payload['derivative_timeline_name'])
        if derivative is None or _name(derivative) != payload['derivative_timeline_name'] or not _identity(derivative):
            raise RuntimeError('derivative_creation_failed')
        if project.SetCurrentTimeline(derivative) is not True:
            raise RuntimeError('derivative_activation_failed')
        dup_base = int(derivative.GetStartFrame() or 0)
        dup_basics = native_rep.canary.basic_title_rows(derivative)
        dup_matches = {}
        for row in selected_rows:
            matching = [b for b in dup_basics if b['track'] == row['lane']+1
                        and b['start']-dup_base == row['start_frame'] and b['duration'] == row['duration']
                        and b['text_readback'] in (None, row['text'])]
            if len(matching) != 1:
                raise RuntimeError(f'derivative_basic_title_not_unique:{row["ordinal"]}')
            dup_matches[row['ordinal']] = matching[0]
        first_track = int(derivative.GetTrackCount('video')) + 1
        occupied, tracks = {}, {}
        for row in selected_rows:
            start = row['start_frame']; end = start + row['duration']
            track = first_track
            while any(start < b and a < end for a,b in occupied.setdefault(track, [])):
                track += 1
            occupied[track].append((start,end)); tracks[row['ordinal']] = track
        while int(derivative.GetTrackCount('video')) < max(tracks.values()):
            if derivative.AddTrack('video') is not True:
                raise RuntimeError('overlay_video_track_add_failed')
        # One shared transparent PNG sequence; proven Phase6 flash carrier API.
        carrier = phase6._neutral_flash_carrier(pool, derivative, max(row['duration'] for row in selected_rows))
        if carrier.get('ok') is not True or carrier.get('source_video_pixels_possible') is not False:
            raise RuntimeError('transparent_carrier_missing')
        inserted = {}
        # Batched per overlay track, no target timeline switching.
        for track in sorted(set(tracks.values())):
            track_rows = [row for row in selected_rows if tracks[row['ordinal']] == track]
            specs = [{'name': f'VC_F09_CAP_{row["ordinal"]:03d}',
                      'start_frame': dup_base + row['start_frame'],
                      'duration_frames': row['duration'], 'ordinal': row['ordinal']}
                     for row in track_rows]
            batch = flash.append_flash_carriers(pool, derivative, carrier, specs, track)
            if batch.get('ok') is not True or len(batch['assigned']) != len(specs):
                raise RuntimeError(f'caption_batch_append_failed:track_{track}:{batch.get("rows", [])!r}')
            for spec, item in batch['assigned']:
                inserted[spec['ordinal']] = item
        result['carrier_clips_inserted'] = len(inserted)
        applied = []
        if static_only:
            result['font_fits'] = []
        group_scales = {} if static_only else None
        # Process measured rows first so uncertain rows can reuse actual calibration.
        apply_order = sorted(selected_rows, key=lambda r: not bool(r.get('source_size_target'))) if static_only else selected_rows
        for row in apply_order:
            ordinal = row['ordinal']
            applied.append(_configure_caption(flash, inserted[ordinal], row,
                                             selections['groups'][row['style_id']],
                                             native_rep.canary._set_static_style, static_only, group_scales,
                                             native_font_options[row['style_id']] if static_only else None))
            if static_only:
                result['font_fits'].append({'ordinal': ordinal, 'text': row['text'], 'style_id': row['style_id'],
                                            **applied[-1]['font_fit']})
            old = dup_matches[ordinal]['item']
            if old.SetClipEnabled(False) is False or native_rep.canary._clip_enabled(old) is not False:
                raise RuntimeError(f'derivative_basic_title_disable_failed:{ordinal}')
            result['applied'] = len(applied)
        result['original_timeline_untouched'] = phase6.timeline_snapshot(source) == source_before
        if not result['original_timeline_untouched']:
            raise RuntimeError('original_timeline_changed')
        if len(applied) != counts['ready']:
            raise RuntimeError('incomplete_selected_caption_apply')
        dup_after = native_rep.canary.basic_title_rows(derivative)
        if len(dup_after) != len(dup_basics):
            raise RuntimeError('basic_title_inventory_changed')
        expectation = {(row['lane']+1,dup_base+row['start_frame'],row['duration']):bool(row['style_id']) for row in rows}
        for basic_row in dup_after:
            key = (basic_row['track'],basic_row['start'],basic_row['duration'])
            should_disable = expectation.get(key)
            if should_disable is not None and basic_row['enabled'] == should_disable:
                raise RuntimeError(f'original_title_owner_wrong:{key!r}')
        if not manager.SaveProject():
            raise RuntimeError('save_project_failed')
        if static_only:
            applied_by_ordinal = {a['ordinal']: a for a in applied}
            for state in result['composition_application']['states']:
                for member in state['members']:
                    fitted = applied_by_ordinal[member['ordinal']]
                    member['physical_overlay_track'] = tracks[member['ordinal']]
                    member['native_after_lbrt'] = fitted['font_fit']['final_bounds_lbrt']
                    member['position_basis'] = fitted['position_fit']['basis']
                    member['position_error_after_px'] = fitted['position_fit'].get('error_after_px')
                    member['size_basis'] = fitted['size_fit']['basis']
                    if member['mode'] in ('full_bbox', 'partial_left_bottom'):
                        error = member['position_error_after_px']
                        member['position_verified'] = error is not None and error <= 1
                        if not member['position_verified']:
                            member['position_failure_reason'] = fitted['position_fit'].get('reason')
            result['font_fit_counts'] = dict(Counter(a['font_fit']['basis'] for a in applied))
            result['color_fits'] = [{'ordinal': a['ordinal'], 'text': a['text'], 'style_id': a['style_id'],
                                     'applied_fill_rgb': a['applied_fill_rgb'], **a['source_fill']} for a in applied]
            result['position_fit_counts'] = dict(Counter(a['position_fit']['basis'] for a in applied))
            result['position_fits'] = [{'ordinal': a['ordinal'], 'text': a['text'], 'style_id': a['style_id'], **a['position_fit']} for a in applied]
            result['size_fit_counts'] = dict(Counter(a['size_fit']['basis'] for a in applied))
            result['size_fits'] = [{'ordinal': a['ordinal'], 'text': a['text'], 'style_id': a['style_id'], **a['size_fit']} for a in applied]
        result.update({'ok': True, 'applied': len(applied), 'skipped': counts['skipped'],
                       'derivative_timeline': _name(derivative), 'derivative_unique_id': _identity(derivative),
                       'applied_samples': applied[:8], 'style_group_counts': dict(Counter(r['style_id'] for r in selected_rows)), 'native_preset_graph': None if static_only else 'Bold Pop visible text branch; duration-aware readable Blend and Size (native curves clamped for longer captions)',
                       'native_setting_sha256': None if static_only else payload['native_sha256'],
                       'source_timeline': _name(source),
                       'renderer_verified': False,
                       'style_renderer_units': ('Native TextPlus DoD fitted to source OCR bounds; missing evidence explicitly estimated' if static_only else 'OSS002 per-caption FCPXML size over frame width times 1.5; not renderer-calibrated'),
                       'static_style_application': 'OSS002 TextPlus full style setter with per-input readback'})
    except Exception as exc:
        result['failures'].append(f'{type(exc).__name__}: {exc}')
        result['traceback_tail'] = traceback.format_exc().splitlines()[-12:]
        if derivative is not None:
            result['partial_derivative_timeline'] = _name(derivative)
            result['manual_review_required'] = True
        if 'source' in locals() and 'source_before' in locals() and 'phase6' in locals():
            try: result['original_timeline_untouched'] = phase6.timeline_snapshot(source) == source_before
            except Exception: result['original_timeline_untouched'] = None
    finally:
        try:
            if 'project' in locals() and 'current_before' in locals() and current_before is not None:
                project.SetCurrentTimeline(current_before)
        except Exception:
            result['failures'].append('current_timeline_restore_failed'); result['ok'] = False
    return result


if __name__ == "__main__":
    import sys
    if sys.argv[1:] != ["--measure-source-fills"]:
        raise SystemExit("Use the existing Resolve Bridge to apply captions.")
    request = json.load(sys.stdin)
    request["root"] = Path(request["root"])
    print(json.dumps(_measure_source_fills(**request), ensure_ascii=True))
