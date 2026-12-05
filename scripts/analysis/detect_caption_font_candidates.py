#!/usr/bin/env python3
from __future__ import annotations

import argparse
import hashlib
import io
import json
import math
import os
import re
import sys
import time
import warnings
import zipfile
from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
from xml.etree import ElementTree
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

try:
    import cv2
    import numpy as np
except Exception as exc:
    raise SystemExit(
        "OpenCV and NumPy are required. Run this script with the Video Cloner OCR venv. "
        f"Import error: {exc}"
    )

try:
    from PIL import Image, ImageDraw, ImageFont
except Exception as exc:
    raise SystemExit(f"Pillow is required: {exc}")

try:
    from fontTools.ttLib import TTCollection, TTFont
except Exception as exc:
    raise SystemExit(
        "fontTools is required. Install it in venv_ocr with: pip install fonttools\n"
        f"Import error: {exc}"
    )


VERSION = "caption_font_detector_v1_0_22_adaptive_visual_groups"
FONT_EXTENSIONS = {".ttf", ".otf", ".ttc", ".otc"}
WINDOWS_FONT_ROOTS = {
    str(Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts").lower(),
    str(Path(os.environ.get("LOCALAPPDATA", "")) / "Microsoft" / "Windows" / "Fonts").lower(),
}


def load_json(path: Path) -> Dict[str, Any]:
    with path.open("r", encoding="utf-8") as handle:
        data = json.load(handle)
    if not isinstance(data, dict):
        raise ValueError(f"Expected JSON object: {path}")
    return data


def write_json(path: Path, payload: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="\n") as handle:
        json.dump(payload, handle, ensure_ascii=False, indent=2)
        handle.write("\n")


def parse_hex_color(value: Any) -> Optional[Tuple[int, int, int]]:
    raw = str(value or "").strip().lstrip("#")
    if len(raw) != 6 or not re.fullmatch(r"[0-9a-fA-F]{6}", raw):
        return None
    return tuple(int(raw[i:i + 2], 16) for i in (0, 2, 4))


def normalize_text(value: Any) -> str:
    text = str(value or "")
    text = re.sub(r"\s+", " ", text).strip()
    return text


def normalized_token(value: Any) -> str:
    return "".join(ch.lower() for ch in normalize_text(value) if ch.isalnum())


def safe_name(record: Any) -> Optional[str]:
    try:
        value = record.toUnicode()
    except Exception:
        try:
            value = record.string.decode(record.getEncoding(), errors="ignore")
        except Exception:
            return None
    value = " ".join(str(value).split()).strip()
    return value or None


def best_name(font: TTFont, ids: Sequence[int]) -> Optional[str]:
    table = font.get("name")
    if table is None:
        return None
    candidates: List[Tuple[int, str]] = []
    for record in table.names:
        if record.nameID not in ids:
            continue
        value = safe_name(record)
        if not value:
            continue
        priority = 0
        if record.platformID == 3:
            priority += 20
        if record.langID in (0x409, 0):
            priority += 10
        priority += max(0, 5 - ids.index(record.nameID))
        candidates.append((priority, value))
    if not candidates:
        return None
    candidates.sort(key=lambda item: (-item[0], len(item[1]), item[1].lower()))
    return candidates[0][1]


def is_path_installed(path: Path) -> bool:
    lower = str(path.resolve()).lower()
    for root in WINDOWS_FONT_ROOTS:
        if root and lower.startswith(root):
            return True
    return False


def font_faces_from_path(path: Path) -> List[Dict[str, Any]]:
    faces: List[Dict[str, Any]] = []
    suffix = path.suffix.lower()
    count = 1
    if suffix in {".ttc", ".otc"}:
        try:
            collection = TTCollection(str(path), lazy=True)
            count = len(collection.fonts)
            collection.close()
        except Exception:
            count = 1

    for index in range(count):
        try:
            font = TTFont(
                str(path),
                fontNumber=index if suffix in {".ttc", ".otc"} else 0,
                lazy=True,
                recalcBBoxes=False,
                recalcTimestamp=False,
            )
            family = best_name(font, (16, 1)) or path.stem
            face = best_name(font, (17, 2)) or "Regular"
            full_name = best_name(font, (4,)) or f"{family} {face}".strip()
            postscript = best_name(font, (6,))
            weight = 400
            italic = False
            os2 = font.get("OS/2")
            if os2 is not None:
                weight = int(getattr(os2, "usWeightClass", 400) or 400)
                fs_selection = int(getattr(os2, "fsSelection", 0) or 0)
                italic = bool(fs_selection & 0x01)
            post = font.get("post")
            if post is not None:
                italic = italic or abs(float(getattr(post, "italicAngle", 0.0) or 0.0)) > 0.01
            variable_axes = []
            fvar = font.get("fvar")
            if fvar is not None:
                for axis in fvar.axes:
                    variable_axes.append({
                        "tag": str(axis.axisTag),
                        "min": float(axis.minValue),
                        "default": float(axis.defaultValue),
                        "max": float(axis.maxValue),
                    })
            font.close()
            faces.append({
                "path": str(path),
                "index": index,
                "family": family,
                "face": face,
                "full_name": full_name,
                "postscript_name": postscript,
                "weight_class": weight,
                "italic": italic,
                "installed_on_windows": is_path_installed(path),
                "variable_axes": variable_axes,
                "file_name": path.name,
            })
        except Exception:
            continue
    return faces


def enumerate_font_files(font_dirs: Sequence[Path], max_files: int) -> Tuple[List[Path], List[str]]:
    files: List[Path] = []
    warnings: List[str] = []
    seen = set()
    for root in font_dirs:
        if not root.exists():
            warnings.append(f"font_dir_missing:{root}")
            continue
        iterator: Iterable[Path]
        if root.is_file():
            iterator = [root]
        else:
            iterator = (
                Path(directory) / name
                for directory, _, names in os.walk(root)
                for name in names
            )
        for path in iterator:
            if path.suffix.lower() not in FONT_EXTENSIONS:
                continue
            try:
                key = str(path.resolve()).lower()
            except Exception:
                key = str(path).lower()
            if key in seen:
                continue
            seen.add(key)
            files.append(path)
            if max_files > 0 and len(files) >= max_files:
                warnings.append(f"font_file_limit_reached:{max_files}")
                return files, warnings
    return files, warnings


def event_confidence(event: Dict[str, Any]) -> float:
    value = event.get("confidence")
    if isinstance(value, dict):
        value = value.get("score")
    try:
        return float(value or 0.0)
    except Exception:
        return 0.0


def choose_event_text(event: Dict[str, Any]) -> str:
    observed = normalize_text(event.get("observed_text") or event.get("text"))
    cue = normalize_text((event.get("match") or {}).get("cue_text"))
    similarity = float((event.get("match") or {}).get("text_similarity") or 0.0)
    # Visual matching must render the letters actually visible in the frame.
    # Transcript text is semantic authority, not authority for casing/punctuation.
    if observed:
        return observed
    return cue if cue and similarity >= 0.75 else ""


def valid_bbox(value: Any, width: int, height: int) -> Optional[List[int]]:
    if not isinstance(value, list) or len(value) != 4:
        return None
    try:
        x1, y1, x2, y2 = [int(round(float(v))) for v in value]
    except Exception:
        return None
    x1 = max(0, min(width - 1, x1))
    y1 = max(0, min(height - 1, y1))
    x2 = max(x1 + 1, min(width, x2))
    y2 = max(y1 + 1, min(height, y2))
    return [x1, y1, x2, y2]


def restrict_to_compiled_caption_evidence(style_report: Dict[str, Any], style_path: Path,
                                          compiler_path: Path, fcpxml_path: Path) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """Font evidence must belong to a final editable visual identity, not a rejected OCR owner."""
    report = load_json(compiler_path)
    if (report.get("success") is not True
            or report.get("inputs", {}).get("caption_style_sha256") != hashlib.sha256(style_path.read_bytes()).hexdigest()
            or report.get("output", {}).get("sha256") != hashlib.sha256(fcpxml_path.read_bytes()).hexdigest()):
        raise ValueError("font_review_compiler_inputs_changed")
    execution = (report.get("caption_authority") or {}).get("execution")
    fps = float(report.get("output", {}).get("fps") or 0)
    if not isinstance(execution, list) or not execution or fps <= 0:
        raise ValueError("font_review_requires_compiled_caption_authority")
    def compact(text):
        return "".join(str(text or "").split()).replace("’", "'")
    def without_internal_punctuation(text):
        return re.sub(r"(?<=\w)[.,:;!?]+(?=\w)", "", compact(text))
    windows = defaultdict(list)
    for row in execution:
        identity = row.get("visual_event_identity")
        if identity:
            windows[identity].append((row["text"], row["start_frame"]/fps, row["end_frame"]/fps))
    source_events = style_report.get("caption_style_events") or style_report.get("style_events") or []
    events = []
    normalized_reads = 0
    title_evidence = []
    for event in source_events:
        spans = windows.get(event.get("visual_event_identity")) or []
        if not spans:
            continue
        observations = []
        for display, start, end in spans:
            window = [o for o in event.get("observations") or []
                      if o.get("timestamp") is not None and start <= float(o["timestamp"]) < end]
            # Compiler output already owns the display text. A separator repair
            # may share the same crop only with corroborated whole-region reads.
            corroborated = {o["timestamp"] for o in window
                            if o.get("observation_provenance") == "accepted_direct"
                            and compact(o.get("text")) == compact(display)}
            for o in window:
                raw = str(o.get("text") or "")
                exact = compact(raw) == compact(display)
                separator = (len(corroborated) >= 2 and len(display.split()) > 1
                             and without_internal_punctuation(raw) == compact(display))
                if exact or separator:
                    observations.append({**o, "text": display, "raw_ocr_text": raw})
                    normalized_reads += raw != display
        if observations:
            # Parent refinement was already accepted by the existing OCR ownership gate.
            # Only repeated exact observations can contribute when direct reads are absent.
            refined = defaultdict(set)
            for o in observations:
                if o.get("observation_provenance") == "accepted_refined":
                    refined[o["text"]].add(o["timestamp"])
            observations = [{**o, "f09_repeated_refined_evidence": True}
                            if o.get("observation_provenance") == "accepted_refined" and len(refined[o["text"]]) >= 2 else o
                            for o in observations]
            events.append({**event, "observations": observations})
    for row in execution:
        start, end = row["start_frame"]/fps, row["end_frame"]/fps
        eids = [e["event_id"] for e in events if e.get("visual_event_identity") == row.get("visual_event_identity")
                and row.get("visual_event_identity") and any(o["text"] == row["text"] and start <= float(o["timestamp"]) < end
                                                            for o in e["observations"])]
        title_evidence.append({"start_frame": row["start_frame"], "end_frame": row["end_frame"],
                               "lane": row["lane"], "text": row["text"], "visual_event_identity": row.get("visual_event_identity"),
                               "event_ids": eids})
    evidence = {"basis": "final_compiler_visual_identity_and_visible_text_window",
                "compiler_report_sha256": hashlib.sha256(compiler_path.read_bytes()).hexdigest(),
                "fcpxml_sha256": report["output"]["sha256"],
                "source_event_count": len(source_events), "eligible_event_count": len(events),
                "excluded_event_count": len(source_events)-len(events),
                "normalized_display_observation_count": normalized_reads,
                "title_evidence": title_evidence}
    return {**style_report, "caption_style_events": events, "style_events": events}, evidence



def _glyph_stem_slant(mask):
    """Repeated near-vertical glyph edges, not a font identity classifier.

    Use a dominant direction with enough long edges; diagonal glyphs and
    whole-word rotation with a tilted baseline remain ambiguous.
    """
    bounds = mask_bbox(mask)
    if bounds is None:
        return None
    x1,y1,x2,y2 = bounds
    crop = mask[y1:y2,x1:x2]
    h,w = crop.shape
    if h < 15 or w/h > 20:
        return None
    normalized = cv2.resize(crop, (max(1, round(w*80/h)), 80), interpolation=cv2.INTER_NEAREST)
    # Pad the actual glyph edges; don't let the OCR crop truncate straight stems.
    normalized = cv2.copyMakeBorder(normalized, 2, 2, 2, 2, cv2.BORDER_CONSTANT, value=0)
    lines = cv2.HoughLinesP(cv2.Canny(normalized, 50, 150), 1, np.pi/180,
                           threshold=15, minLineLength=25, maxLineGap=3)
    if lines is None:
        return None
    stems, baselines = [], []
    for x,y,xx,yy in lines[:,0]:
        dx,dy = (int(xx-x),int(yy-y)) if yy > y else (int(x-xx),int(y-yy))
        length = math.hypot(dx,dy)
        angle = math.degrees(math.atan2(-dx,dy))
        if abs(angle) <= 27:
            stems.append((angle,length))
        elif abs(angle) >= 70:
            baselines.append((90-abs(angle),length))
    total = sum(v for _,v in stems)
    if total < 100:
        return None
    for label, lo, hi in (("upright", -3, 3), ("italic", 6, 21)):
        chosen = [(a,v) for a,v in stems if lo <= a <= hi]
        if len(chosen) < 3 or sum(v for _,v in chosen) < .72*total:
            continue
        if label == "italic":
            # A slanted baseline is evidence for rotation rather than font slant.
            if sum(v for a,v in baselines if a > 5) > .4*sum(v for _,v in baselines):
                continue
            if max(a for a,_ in chosen)-min(a for a,_ in chosen) > 8:
                continue
        return label
    return None


def measure_group_glyph_thickness(eligible: Dict[str, Any], video_path: Path,
                                 slant_out=None) -> Dict[str, float]:
    """Repeated direct glyph masks only: a grouping feature, not a font-weight label."""
    root = Path(__file__).resolve().parents[2]
    if str(root) not in sys.path:
        sys.path.insert(0, str(root))
    from scripts.standalone.video_cloner_thickness_stroke import measure_glyph_thickness
    info = eligible.get("video_info") or {}
    fps = float(info.get("fps") or 0)
    width, height = int(info.get("width") or 0), int(info.get("height") or 0)
    if fps <= 0 or min(width, height) <= 0:
        return {}
    requests = defaultdict(list)
    for event in eligible.get("caption_style_events") or []:
        color = parse_hex_color((event.get("colors") or {}).get("fill"))
        if color is None or not event.get("event_id"):
            continue
        reads = defaultdict(list)
        for obs in event.get("observations") or []:
            if (obs.get("observation_provenance") == "accepted_direct"
                    and obs.get("timestamp") is not None
                    and valid_bbox(obs.get("bbox"), width, height)
                    and len(normalized_token(obs.get("text"))) >= 3):
                reads[normalize_text(obs["text"])].append(obs)
        if not reads:
            continue
        _, observations = min(reads.items(), key=lambda row: (-len(row[1]), row[0]))
        ordered = sorted(observations, key=lambda obs: float(obs["timestamp"]))
        # Same repeated string, up to three distinct real frames.
        selected = {round(float(o["timestamp"])*fps): o for o in (
            ordered[0], ordered[-1], max(ordered, key=lambda o: float(o.get("caption_score") or 0)))}
        if len(selected) < 2:
            continue
        for index, obs in selected.items():
            if index >= 0:
                requests[index].append((event["event_id"], valid_bbox(obs["bbox"], width, height), color))
    values = defaultdict(list)
    slant_votes = defaultdict(list)
    cap = cv2.VideoCapture(str(video_path))
    try:
        if not cap.isOpened() or (int(cap.get(cv2.CAP_PROP_FRAME_WIDTH)), int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))) != (width, height):
            return {}
        # Decode once in order, as in the existing F09 source-fill pass.
        for index in range(max(requests, default=-1)+1):
            if not cap.grab():
                break
            if index not in requests:
                continue
            ok, frame = cap.retrieve()
            if not ok or frame is None:
                continue
            for eid, bbox, color in requests[index]:
                x1, y1, x2, y2 = bbox
                crop = frame[y1:y2, x1:x2]
                h, w = crop.shape[:2]
                if min(h, w) < 15:
                    continue
                # The same narrow color tolerance as the existing F09 fill pass;
                # no edge-only fallback for thickness (edges are not filled glyphs).
                mask = largest_reasonable_components(color_distance_mask(crop, [color], 38))
                if not source_mask_usable(mask, (0, 0, w, h)):
                    continue
                bounds = mask_bbox(mask)
                if (np.count_nonzero(mask)/mask.size > .55
                        or bounds[2]-bounds[0] < .75*w or bounds[3]-bounds[1] < .65*h):
                    continue
                result = measure_glyph_thickness(mask)
                if result and .035 <= result["normalized_to_glyph_height"] <= .35:
                    values[eid].append(result["normalized_to_glyph_height"])
                if slant_out is not None:
                    vote = _glyph_stem_slant(mask)
                    if vote is not None:
                        slant_votes[eid].append(vote)
    finally:
        cap.release()
    if slant_out is not None:
        slant_out.update({eid: rows[0] for eid, rows in slant_votes.items()
                          if len(rows) >= 2 and len(set(rows)) == 1})
    return {eid: round(float(np.median(rows)), 6) for eid, rows in values.items()
            if len(rows) >= 2 and max(rows)-min(rows) <= .35*float(np.median(rows))}


def refine_compiled_style_groups(source: Dict[str, Any], eligible: Dict[str, Any],
                                 glyph_thickness: Optional[Dict[str, float]] = None,
                                 glyph_slant: Optional[Dict[str, str]] = None) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """Group compatible glyph evidence, not size, fill, or composition.

    Complete-link compatibility prevents a chain of intermediate proportions
    from merging materially different extremes. Unknown weight/slant are not
    observations of regular/upright. Singletons remain optional evidence.
    """
    height = int(source.get("video_info", {}).get("height") or 0)
    width = int(source.get("video_info", {}).get("width") or 0)
    if min(height, width) <= 0:
        raise ValueError("missing_source_dimensions_for_style_grouping")
    thickness, slant = glyph_thickness or {}, glyph_slant or {}
    evidence = {}
    events = eligible.get("caption_style_events") or []
    for event in events:
        eid = event.get("event_id")
        reads = defaultdict(list)
        for o in event.get("observations") or []:
            if ((o.get("observation_provenance") == "accepted_direct" or o.get("f09_repeated_refined_evidence"))
                    and valid_bbox(o.get("bbox"), width, height)
                    and normalized_token(o.get("text"))):
                reads[normalize_text(o["text"])].append(o)
        if not eid or not reads:
            continue
        text, observations = min(reads.items(), key=lambda p: (-len(p[1]), -len(normalized_token(p[0])), p[0]))
        chars = sum(c.isalnum() for c in text)
        if not chars:
            continue
        ratios = [(o["bbox"][2]-o["bbox"][0])/max(1,o["bbox"][3]-o["bbox"][1])/chars for o in observations]
        # Short strings have little proportion evidence (I vs W). They may
        # supply repeated measured ink/slant but must not seed aspect groups.
        aspect = float(np.median(ratios)) if chars >= 3 else None
        evidence[eid] = (aspect, thickness.get(eid), slant.get(eid), len(observations), chars)

    def compatible(a, b):
        return ((a[0] is None or b[0] is None or abs(math.log(a[0]/b[0])) <= math.log(1.50))
                and (a[1] is None or b[1] is None or abs(math.log(a[1]/b[1])) <= math.log(1.40))
                and (a[2] is None or b[2] is None or a[2] == b[2]))

    def distance(a, b):
        return sum(abs(math.log(a[i]/b[i])) for i in (0,1) if a[i] is not None and b[i] is not None)

    # Stronger repeated measurements establish prototypes first. A weak
    # observation may join a compatible group, but may not move its prototype.
    ordered = sorted(evidence, key=lambda eid: (evidence[eid][0] is None,
                     evidence[eid][1] is None, evidence[eid][2] is None,
                     -evidence[eid][3], -evidence[eid][4], eid))
    clusters = []
    for eid in ordered:
        f = evidence[eid]
        candidates = [c for c in clusters if all(compatible(f, evidence[m]) for m in c["anchors"])]
        if candidates:
            group = min(candidates, key=lambda c: (np.mean([distance(f,evidence[m]) for m in c["anchors"]]), -len(c["members"])))
        else:
            group = {"anchors": [], "members": []}
            clusters.append(group)
        group["members"].append(eid)
        if not group["anchors"] or (f[0] is not None and f[3] >= 2):
            group["anchors"].append(eid)
    if not clusters:
        return eligible, {}
    assignments, profiles = {}, []
    uncertain = []
    clusters.sort(key=lambda c: (-len(c["members"]), min(c["members"])))
    for i, cluster in enumerate(clusters, 1):
        gid = f"f09_style_{i:02d}"
        members = cluster["members"]
        values = [evidence[eid] for eid in cluster["anchors"]]
        inks = [f[1] for f in values if f[1] is not None]
        aspects = [f[0] for f in values if f[0] is not None]
        orientations = {f[2] for f in values if f[2] is not None}
        policy = ("observed_italic" if orientations == {"italic"} else
                  "observed_upright" if orientations == {"upright"} else None)
        profiles.append({"style_id": gid, "role": "visual_caption_review", "sample_count": len(members),
                         "seed_identity_count": len(cluster["anchors"]),
                         "glyph_thickness_ratio": float(np.median(inks)) if inks else None,
                         "glyph_aspect_ratio": float(np.median(aspects)) if aspects else None,
                         "slant_policy": policy,
                         "optional_uncertain": len(cluster["anchors"]) < 2})
        for eid in members:
            assignments[eid] = gid
            f = evidence[eid]
            if f[3] < 2 or (f[0] is None and f[1] is None):
                uncertain.append(eid)
    grouped = [{**e, "style_profile_id": assignments[e["event_id"]],
                "f09_group_glyph_thickness_ratio": thickness.get(e["event_id"]),
                "f09_group_glyph_slant": slant.get(e["event_id"])}
               for e in events if e.get("event_id") in assignments]
    return {**eligible, "caption_style_events": grouped, "style_events": grouped,
            "caption_style_profiles": profiles, "style_profiles": profiles,
            "caption_style_resolved": {**(eligible.get("caption_style_resolved") or {}), "primary_style_id": profiles[0]["style_id"]}}, {
                "basis": "compiled_visual_identity_adaptive_glyph_proportions_thickness_slant",
                "glyph_thickness_identity_count": len(thickness), "glyph_slant_evidence": dict(slant),
                "profiles": profiles, "event_to_group": assignments,
                "uncertain_event_ids": uncertain, "eligible_identity_count": len(evidence),
                "source_font_identity_verified": False,
            }


def select_samples(
    style_report: Dict[str, Any],
    min_confidence: float,
    min_chars: int,
    max_chars: int,
) -> Dict[str, List[Dict[str, Any]]]:
    info = style_report.get("video_info") or {}
    width = int(info.get("width") or 0)
    height = int(info.get("height") or 0)
    events = style_report.get("caption_style_events", style_report.get("style_events")) or []
    grouped: Dict[str, List[Dict[str, Any]]] = defaultdict(list)

    for event in events:
        if not isinstance(event, dict):
            continue
        profile = str(event.get("style_profile_id") or "unassigned")
        # Match the rendered string, crop and timestamp to the SAME direct
        # observation. A modal event label plus an unrelated midpoint box can
        # compare different letters, even when both belong to the same track.
        if event_confidence(event) < min_confidence:
            continue
        label = normalize_text(event.get("observed_text"))
        direct = [o for o in event.get("observations") or []
                  if (o.get("observation_provenance") == "accepted_direct" or o.get("f09_repeated_refined_evidence"))
                  and o.get("timestamp") is not None
                  and valid_bbox(o.get("bbox"), width, height)
                  and min_chars <= len(normalized_token(o.get("text"))) <= max_chars]
        if not direct:
            continue
        reads = defaultdict(int)
        for o in direct:
            reads[normalize_text(o.get("text"))] += 1
        # Prefer the repeated visual read, not the transcript. A label that
        # is absent from direct observations cannot supply font evidence.
        text = min(reads, key=lambda value: (-reads[value], value != label,
                                             -len(normalized_token(value)), value))
        token = normalized_token(text)
        target_mid = float(event.get("mid") or 0.0)
        observation = min((o for o in direct if normalize_text(o.get("text")) == text),
                          key=lambda o: (-float(o.get("caption_score") or 0),
                                         abs(float(o["timestamp"]) - target_mid),
                                         float(o["timestamp"])))
        timestamp = float(observation["timestamp"])
        bbox = valid_bbox(observation["bbox"], width, height)
        typography = event.get("typography") or {}
        stroke = event.get("stroke") or {}
        grouped[profile].append({
            "event_id": event.get("event_id"),
            "cue_id": event.get("cue_id"),
            "profile_id": profile,
            "text": text,
            "timestamp": timestamp,
            "bbox": bbox,
            "direct_read_count": reads[text],
            "observation_provenance": observation.get("observation_provenance"),
            "raw_ocr_text": observation.get("raw_ocr_text", text),
            "font_height_px": int(typography.get("font_height_px") or max(10, bbox[3] - bbox[1])),
            "font_weight_hint": str(typography.get("font_weight") or "unknown"),
            "font_style_hint": str(typography.get("font_style") or "unknown"),
            "f09_group_glyph_thickness_ratio": event.get("f09_group_glyph_thickness_ratio"),
            "fill_rgb": parse_hex_color((event.get("colors") or {}).get("fill")),
            "stroke_rgb": parse_hex_color((event.get("colors") or {}).get("stroke")),
            "shadow_rgb": parse_hex_color((event.get("colors") or {}).get("shadow")),
            "stroke_width_px": int(stroke.get("width_px_estimate") or 0),
            "confidence": event_confidence(event),
            "match_score": float((event.get("match") or {}).get("score") or 0.0),
            "text_similarity": float((event.get("match") or {}).get("text_similarity") or 0.0),
        })

    selected: Dict[str, List[Dict[str, Any]]] = {}
    for profile, rows in grouped.items():
        rows.sort(
            key=lambda row: (
                row.get("f09_group_glyph_thickness_ratio") is None,
                -float(row["confidence"]),
                -float(row["text_similarity"]),
                -min(3, int(row["direct_read_count"])),
                -len(normalized_token(row["text"])),
                float(row["timestamp"]),
            )
        )
        distinct: List[Dict[str, Any]] = []
        seen_texts = set()
        for row in rows:
            token = normalized_token(row["text"])
            if token in seen_texts:
                continue
            seen_texts.add(token)
            distinct.append(row)
        if distinct:
            selected[profile] = distinct
    return selected


def read_frame(cap: Any, frame_index: int) -> Optional[np.ndarray]:
    try:
        cap.set(cv2.CAP_PROP_POS_FRAMES, max(0, frame_index))
        ok, frame = cap.read()
        if ok and frame is not None:
            return frame
    except Exception:
        return None
    return None


def crop_with_padding(frame: np.ndarray, bbox: Sequence[int], padding_ratio: float) -> Tuple[np.ndarray, List[int]]:
    height, width = frame.shape[:2]
    x1, y1, x2, y2 = bbox
    bw = max(1, x2 - x1)
    bh = max(1, y2 - y1)
    px = int(round(bw * padding_ratio))
    py = int(round(bh * padding_ratio))
    cx1 = max(0, x1 - px)
    cy1 = max(0, y1 - py)
    cx2 = min(width, x2 + px)
    cy2 = min(height, y2 + py)
    return frame[cy1:cy2, cx1:cx2].copy(), [cx1, cy1, cx2, cy2]


def color_distance_mask(crop_bgr: np.ndarray, colors_rgb: Sequence[Optional[Tuple[int, int, int]]], threshold: float) -> np.ndarray:
    rgb = cv2.cvtColor(crop_bgr, cv2.COLOR_BGR2RGB).astype(np.float32)
    masks = []
    for color in colors_rgb:
        if color is None:
            continue
        target = np.array(color, dtype=np.float32).reshape(1, 1, 3)
        distance = np.linalg.norm(rgb - target, axis=2)
        masks.append((distance <= threshold).astype(np.uint8) * 255)
    if not masks:
        return np.zeros(crop_bgr.shape[:2], dtype=np.uint8)
    combined = masks[0]
    for mask in masks[1:]:
        combined = cv2.bitwise_or(combined, mask)
    return combined


def largest_reasonable_components(mask: np.ndarray) -> np.ndarray:
    binary = (mask > 0).astype(np.uint8)
    count, labels, stats, _ = cv2.connectedComponentsWithStats(binary, 8)
    if count <= 1:
        return mask
    total = mask.shape[0] * mask.shape[1]
    output = np.zeros_like(mask)
    for label in range(1, count):
        area = int(stats[label, cv2.CC_STAT_AREA])
        w = int(stats[label, cv2.CC_STAT_WIDTH])
        h = int(stats[label, cv2.CC_STAT_HEIGHT])
        if area < max(3, total * 0.00025):
            continue
        if w > mask.shape[1] * 0.98 and h > mask.shape[0] * 0.98:
            continue
        output[labels == label] = 255
    return output


def observed_text_mask(crop_bgr: np.ndarray, sample: Dict[str, Any], color_threshold: float) -> np.ndarray:
    # Glyph matching compares the fill, not the union with dark stroke/shadow.
    # On dark footage, stroke/shadow can merge with the background and force
    # Canny's edge-only fallback, incorrectly favoring thin fonts. Effects
    # remain an independent comparison downstream.
    mask = color_distance_mask(crop_bgr, [sample.get("fill_rgb")], color_threshold)
    kernel = np.ones((3, 3), np.uint8)
    mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, kernel, iterations=1)
    mask = largest_reasonable_components(mask)

    ratio = float(np.count_nonzero(mask)) / float(mask.size or 1)
    if ratio < 0.004 or ratio > 0.62:
        # Preserve the existing fallback for cases without usable fill evidence.
        gray = cv2.cvtColor(crop_bgr, cv2.COLOR_BGR2GRAY)
        blur = cv2.GaussianBlur(gray, (3, 3), 0)
        edges = cv2.Canny(blur, 50, 150)
        mask = cv2.dilate(edges, kernel, iterations=1)
        mask = largest_reasonable_components(mask)
    return mask


def mask_bbox(mask: np.ndarray) -> Optional[Tuple[int, int, int, int]]:
    ys, xs = np.where(mask > 0)
    if len(xs) == 0:
        return None
    return int(xs.min()), int(ys.min()), int(xs.max()) + 1, int(ys.max()) + 1


def _safe_font_bbox(
    font: ImageFont.FreeTypeFont,
    text: str,
    stroke_width: int,
    max_glyph_side_px: int,
    max_glyph_pixels: int,
) -> Optional[Tuple[int, int, int, int]]:
    """Return a sane glyph bbox or None for malformed/pathological fonts."""
    try:
        with warnings.catch_warnings():
            # Some malformed fonts request enormous internal glyph masks.
            # Convert Pillow's warning to an exception before allocation.
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            left, top, right, bottom = font.getbbox(
                text,
                stroke_width=max(0, int(stroke_width)),
            )
    except (Image.DecompressionBombError, Image.DecompressionBombWarning):
        return None
    except (MemoryError, OverflowError, OSError, ValueError):
        return None
    except Exception:
        return None

    try:
        values = [int(left), int(top), int(right), int(bottom)]
    except Exception:
        return None

    left, top, right, bottom = values
    glyph_w = right - left
    glyph_h = bottom - top
    if glyph_w <= 0 or glyph_h <= 0:
        return None

    if glyph_w > max_glyph_side_px or glyph_h > max_glyph_side_px:
        return None
    if glyph_w * glyph_h > max_glyph_pixels:
        return None

    # Extreme origin offsets are another sign of broken font metrics.
    max_offset = max_glyph_side_px * 4
    if any(abs(value) > max_offset for value in values):
        return None
    return left, top, right, bottom


def render_mask(
    face: Dict[str, Any],
    text: str,
    canvas_size: Tuple[int, int],
    target_height: int,
    observed_bbox: Optional[Tuple[int, int, int, int]],
    stroke_width: int,
    max_render_font_size_px: int = 512,
    max_glyph_side_px: int = 8192,
    max_glyph_pixels: int = 16_000_000,
) -> Optional[np.ndarray]:
    """
    Render one candidate safely.

    A single corrupt or pathological font must never terminate the whole scan.
    Pillow can raise DecompressionBombError while rasterising a glyph even when
    the output canvas itself is small. This function rejects that face instead.
    """
    width, height = canvas_size
    if width <= 2 or height <= 2:
        return None

    text = normalize_text(text)
    if not text:
        return None

    max_render_font_size_px = max(16, min(int(max_render_font_size_px), 2048))
    max_glyph_side_px = max(512, min(int(max_glyph_side_px), 32768))
    max_glyph_pixels = max(1_000_000, min(int(max_glyph_pixels), 64_000_000))

    # A detected text height should not require a font size dozens of times
    # larger than the crop itself. Clamp bad style metadata before loading fonts.
    target_height = max(4, int(target_height))
    target_height = min(
        target_height,
        max(16, height * 2),
        max_render_font_size_px,
    )
    stroke_width = max(0, min(int(stroke_width), max(1, target_height // 3)))

    def load(size: int) -> Optional[ImageFont.FreeTypeFont]:
        try:
            loaded = ImageFont.truetype(
                face["path"],
                size=max(4, min(int(size), max_render_font_size_px)),
                index=int(face.get("index") or 0),
            )
            if face.get("reference_variable_weight") is not None:
                axes = face.get("variable_axes") or []
                values = [
                    float(face["reference_variable_weight"]) if axis["tag"] == "wght"
                    else float(axis["default"])
                    for axis in axes
                ]
                loaded.set_variation_by_axes(values)
            return loaded
        except (MemoryError, OverflowError, OSError, ValueError):
            return None
        except Exception:
            return None

    lo = 4
    hi = min(
        max_render_font_size_px,
        max(12, int(target_height * 3.0)),
    )
    best_font: Optional[ImageFont.FreeTypeFont] = None
    best_bbox: Optional[Tuple[int, int, int, int]] = None
    best_error = float("inf")

    for _ in range(12):
        if lo > hi:
            break
        mid = max(4, (lo + hi) // 2)
        font = load(mid)
        if font is None:
            return None

        bbox = _safe_font_bbox(
            font,
            text,
            stroke_width,
            max_glyph_side_px,
            max_glyph_pixels,
        )
        if bbox is None:
            # Large sizes may be unsafe while smaller sizes remain valid.
            hi = mid - 1
            continue

        left, top, right, bottom = bbox
        glyph_h = max(1, bottom - top)
        error = abs(glyph_h - target_height)
        if error < best_error:
            best_error = error
            best_font = font
            best_bbox = bbox

        if glyph_h < target_height:
            lo = mid + 1
        else:
            hi = mid - 1

    if best_font is None or best_bbox is None:
        return None

    left, top, right, bottom = best_bbox
    glyph_w = max(1, right - left)
    glyph_h = max(1, bottom - top)
    # Do not let a candidate render a glyph that is wildly larger than the
    # observed crop. Normal long words can exceed the crop slightly, so the
    # limit is intentionally generous.
    crop_relative_side_limit = max(width, height) * 8
    if glyph_w > crop_relative_side_limit or glyph_h > crop_relative_side_limit:
        return None

    if observed_bbox:
        ox1, oy1, ox2, oy2 = observed_bbox
        center_x = (ox1 + ox2) / 2.0
        center_y = (oy1 + oy2) / 2.0
    else:
        center_x = width / 2.0
        center_y = height / 2.0

    x = int(round(center_x - glyph_w / 2.0 - left))
    y = int(round(center_y - glyph_h / 2.0 - top))

    try:
        image = Image.new("L", (width, height), 0)
        draw = ImageDraw.Draw(image)
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            draw.text(
                (x, y),
                text,
                font=best_font,
                fill=255,
                stroke_width=stroke_width,
                stroke_fill=255,
            )
        rendered = np.asarray(image, dtype=np.uint8)
    except (Image.DecompressionBombError, Image.DecompressionBombWarning):
        return None
    except (MemoryError, OverflowError, OSError, ValueError):
        return None
    except Exception:
        return None

    if rendered.shape != (height, width):
        return None
    return rendered


def mask_score(observed: np.ndarray, rendered: np.ndarray) -> Dict[str, float]:
    if observed.shape != rendered.shape:
        return {"score": 0.0}
    obs = observed > 0
    ren = rendered > 0
    if not obs.any() or not ren.any():
        return {"score": 0.0}

    kernel = np.ones((3, 3), np.uint8)
    obs_d = cv2.dilate(obs.astype(np.uint8), kernel, iterations=1) > 0
    ren_d = cv2.dilate(ren.astype(np.uint8), kernel, iterations=1) > 0
    intersection = float(np.logical_and(obs_d, ren_d).sum())
    union = float(np.logical_or(obs_d, ren_d).sum())
    iou = intersection / union if union else 0.0

    obs_edges = cv2.Canny((obs.astype(np.uint8) * 255), 50, 150)
    ren_edges = cv2.Canny((ren.astype(np.uint8) * 255), 50, 150)
    inv_obs = np.where(obs_edges > 0, 0, 255).astype(np.uint8)
    inv_ren = np.where(ren_edges > 0, 0, 255).astype(np.uint8)
    dist_obs = cv2.distanceTransform(inv_obs, cv2.DIST_L2, 3)
    dist_ren = cv2.distanceTransform(inv_ren, cv2.DIST_L2, 3)
    ren_points = ren_edges > 0
    obs_points = obs_edges > 0
    diag = math.hypot(observed.shape[0], observed.shape[1]) or 1.0
    d1 = float(dist_obs[ren_points].mean()) / diag if ren_points.any() else 1.0
    d2 = float(dist_ren[obs_points].mean()) / diag if obs_points.any() else 1.0
    chamfer_similarity = max(0.0, 1.0 - min(1.0, (d1 + d2) * 5.0))

    ob = mask_bbox(observed)
    rb = mask_bbox(rendered)
    width_similarity = 0.0
    height_similarity = 0.0
    if ob and rb:
        ow, oh = max(1, ob[2] - ob[0]), max(1, ob[3] - ob[1])
        rw, rh = max(1, rb[2] - rb[0]), max(1, rb[3] - rb[1])
        width_similarity = math.exp(-abs(math.log(rw / ow)))
        height_similarity = math.exp(-abs(math.log(rh / oh)))

    obs_density = float(obs.sum()) / float(obs.size)
    ren_density = float(ren.sum()) / float(ren.size)
    density_similarity = math.exp(-abs(obs_density - ren_density) * 8.0)

    score = (
        0.42 * iou
        + 0.25 * chamfer_similarity
        + 0.18 * width_similarity
        + 0.10 * height_similarity
        + 0.05 * density_similarity
    )
    return {
        "score": round(float(score), 6),
        "iou": round(iou, 6),
        "chamfer_similarity": round(chamfer_similarity, 6),
        "width_similarity": round(width_similarity, 6),
        "height_similarity": round(height_similarity, 6),
        "density_similarity": round(density_similarity, 6),
    }


def face_hint_penalty(face: Dict[str, Any], samples: Sequence[Dict[str, Any]]) -> float:
    # The upstream detector does not establish a font face or intrinsic weight.
    # Historical caches may contain Bold from box height/outline and
    # normal_or_unknown from a missing slant classifier. Neither is glyph
    # evidence. Rank real rendered faces on pixels; retain the score field
    # for the existing report contract, not as a fabricated typographic prior.
    return 0.0


def _comparison_padding(mask: np.ndarray) -> Tuple[int, int]:
    """Extra canvas for comparing wide glyphs without clipping or rescaling."""
    bounds = mask_bbox(mask)
    if bounds is None:
        return 0, 0
    return max(8, (bounds[2]-bounds[0])//2), max(8, (bounds[3]-bounds[1])//2)


def _complete_glyph(mask: np.ndarray) -> bool:
    bounds = mask_bbox(mask)
    return bool(bounds and bounds[0] > 1 and bounds[1] > 1
                and bounds[2] < mask.shape[1]-1 and bounds[3] < mask.shape[0]-1)


def evaluate_face(
    face: Dict[str, Any],
    prepared_samples: Sequence[Dict[str, Any]],
    max_render_font_size_px: int = 512,
    max_glyph_side_px: int = 8192,
    max_glyph_pixels: int = 16_000_000,
) -> Dict[str, Any]:
    sample_results: List[Dict[str, Any]] = []
    render_rejected_count = 0

    try:
        for prepared in prepared_samples:
            observed = prepared["mask"]
            sample = prepared["sample"]
            px, py = _comparison_padding(observed)
            observed = cv2.copyMakeBorder(observed, py, py, px, px, cv2.BORDER_CONSTANT, value=0)
            bbox = mask_bbox(observed)
            if bbox is None:
                render_rejected_count += 1
                continue
            try:
                rendered = render_mask(
                    face=face,
                    text=sample["text"],
                    canvas_size=(observed.shape[1], observed.shape[0]),
                    target_height=max(8, bbox[3]-bbox[1]),
                    observed_bbox=bbox,
                    stroke_width=0,
                    max_render_font_size_px=max_render_font_size_px,
                    max_glyph_side_px=max_glyph_side_px,
                    max_glyph_pixels=max_glyph_pixels,
                )
            except Exception:
                # A font-specific failure is a rejected candidate, not a fatal run.
                rendered = None

            if rendered is None or not _complete_glyph(rendered):
                render_rejected_count += 1
                continue

            result = mask_score(observed, rendered)
            result.update({
                "event_id": sample.get("event_id"),
                "cue_id": sample.get("cue_id"),
                "text": sample.get("text"),
                "timestamp": sample.get("timestamp"),
            })
            sample_results.append(result)
    except Exception as exc:
        return {
            **face,
            "visual_score": 0.0,
            "samples_scored": 0,
            "sample_scores": [],
            "render_rejected_count": len(prepared_samples),
            "evaluation_error": f"{type(exc).__name__}: {exc}",
        }

    if not sample_results:
        return {
            **face,
            "visual_score": 0.0,
            "samples_scored": 0,
            "sample_scores": [],
            "render_rejected_count": render_rejected_count,
            "evaluation_error": "all_sample_renders_rejected",
        }

    # Failed or clipped samples cannot improve a group ranking by disappearing.
    raw = sum(float(row["score"]) for row in sample_results) / len(prepared_samples)
    penalty = face_hint_penalty(face, [p["sample"] for p in prepared_samples])
    final = max(0.0, raw - penalty)
    return {
        **face,
        "visual_score": round(final, 6),
        "raw_shape_score": round(raw, 6),
        "hint_penalty": round(penalty, 6),
        "samples_scored": len(sample_results),
        "sample_scores": sample_results,
        "render_rejected_count": render_rejected_count,
        "evaluation_error": None,
    }


def candidate_key(row: Dict[str, Any]) -> Tuple[str, str]:
    return (
        normalized_token(row.get("family")),
        normalized_token(row.get("face") or "Regular"),
    )


def distinct_face_candidates(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    # Resolve selects a font by family/face, not by font file path. Multiple
    # copies of that same selectable face must not consume finalist slots or
    # artificially force the top-two margin to zero.
    ordered = sorted(rows, key=lambda row: (
        -float(row.get("visual_score") or 0.0),
        -int(bool(row.get("installed_on_windows"))),
        str(row.get("path") or "").lower(),
        int(row.get("index") or 0),
    ))
    unique: List[Dict[str, Any]] = []
    seen = set()
    for row in ordered:
        key = candidate_key(row)
        if key in seen:
            continue
        seen.add(key)
        unique.append(row)
    return unique


def source_mask_usable(mask: np.ndarray, bbox: Sequence[int]) -> bool:
    # The OCR box describes the observed word. A mask covering only a corner
    # is not that word; a near-solid mask is typically background, not glyphs.
    bounds = mask_bbox(mask)
    if bounds is None:
        return False
    source_width = max(1, int(bbox[2]) - int(bbox[0]))
    source_height = max(1, int(bbox[3]) - int(bbox[1]))
    mask_width = bounds[2] - bounds[0]
    mask_height = bounds[3] - bounds[1]
    if mask_width < source_width * 0.5 or mask_height < source_height * 0.5:
        return False
    density = float(np.count_nonzero(mask)) / float(source_width * source_height)
    return density <= 0.8


def score_profile(task: Tuple[str, List[Dict[str, Any]], List[Dict[str, Any]], Dict[str, int]]) -> Dict[str, Any]:
    profile, prepared, faces, options = task
    coarse_prepared = prepared[:max(1, options["coarse_samples"])]
    coarse = [
        evaluate_face(
            face,
            coarse_prepared,
            max_render_font_size_px=options["max_render_font_size_px"],
            max_glyph_side_px=options["max_glyph_side_px"],
            max_glyph_pixels=options["max_glyph_pixels"],
        )
        for face in faces
    ]
    coarse = distinct_face_candidates(coarse)
    finalists = coarse[:max(options["top_k"], options["coarse_top_k"])]
    full = []
    for row in finalists:
        base_face = {key: row[key] for key in (
            "path", "index", "family", "face", "full_name", "postscript_name",
            "weight_class", "italic", "installed_on_windows", "variable_axes", "file_name"
        )}
        full.append(
            evaluate_face(
                base_face,
                prepared,
                max_render_font_size_px=options["max_render_font_size_px"],
                max_glyph_side_px=options["max_glyph_side_px"],
                max_glyph_pixels=options["max_glyph_pixels"],
            )
        )
    full = distinct_face_candidates(full)
    top = full[:max(1, options["top_k"])]

    top_score = float(top[0].get("visual_score") or 0.0) if top else 0.0
    second_score = float(top[1].get("visual_score") or 0.0) if len(top) > 1 else 0.0
    margin = top_score - second_score
    if len(prepared) < 2:
        status = "insufficient_samples"
    elif top_score >= 0.56 and margin >= 0.035:
        status = "strong_visual_candidate"
    elif top_score >= 0.42:
        status = "ambiguous_visual_candidates"
    else:
        status = "weak_visual_match"

    installed_top = [row for row in top if row.get("installed_on_windows")]
    return {
        "style_profile_id": profile,
        "sample_count": len(prepared),
        "samples": [row["sample"] for row in prepared],
        "selection_status": status,
        "top_score": round(top_score, 6),
        "top_two_margin": round(margin, 6),
        "visual_best_candidate": top[0] if top else None,
        "best_installed_candidate": installed_top[0] if installed_top else None,
        "requires_font_installation": bool(top and not top[0].get("installed_on_windows")),
        "candidates": top,
    }



# Read Fusion Text+ reference literals without executing Fusion/Lua-like syntax.
# A reference alone is never proof of the source font or production renderer.
_TEXTPLUS_BLOCK = re.compile(r'(?m)^\s*([A-Za-z_]\w*)\s*=\s*TextPlus\s*\{')
_LITERAL_INPUT = re.compile(
    r'\b([A-Za-z_]\w*)\s*=\s*Input\s*\{\s*Value\s*=\s*'
    r'(?:"((?:\\.|[^"\\])*)"|(-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?))'
)


def _fusion_braced_body(text: str, opening_brace: int) -> str:
    depth = 0
    quoted = False
    escaped = False
    for i in range(opening_brace, len(text)):
        char = text[i]
        if quoted:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                quoted = False
            continue
        if char == '"':
            quoted = True
        elif char == '{':
            depth += 1
        elif char == '}':
            depth -= 1
            if depth == 0:
                return text[opening_brace + 1:i]
    raise ValueError("unclosed_textplus_block")


def parse_fusion_textplus_bytes(raw_bytes: bytes, source: str) -> List[Dict[str, Any]]:
    """One library candidate per real Fusion preset, preserving its text layers."""
    if len(raw_bytes) > 2_000_000:
        raise ValueError(f"reference_preset_too_large:{source}")
    content = raw_bytes.decode("utf-8-sig")
    sha = hashlib.sha256(raw_bytes).hexdigest()
    layers: List[Dict[str, Any]] = []
    for node in _TEXTPLUS_BLOCK.finditer(content):
        body = _fusion_braced_body(content, node.end() - 1)
        inputs_match = re.search(r"\bInputs\s*=\s*\{", body)
        if not inputs_match:
            continue
        inputs = _fusion_braced_body(body, inputs_match.end() - 1)
        values: Dict[str, Any] = {}
        for found in _LITERAL_INPUT.finditer(inputs):
            key, quoted, numeric = found.groups()
            if quoted is not None:
                values[key] = quoted.replace('\\"', '"').replace('\\\\', '\\')
            elif numeric is not None:
                number = float(numeric)
                if math.isfinite(number):
                    values[key] = number
        if not str(values.get("Font") or "").strip():
            continue
        rgb = None
        if all(key in values for key in ("Red1", "Green1", "Blue1")):
            channels = [values[key] for key in ("Red1", "Green1", "Blue1")]
            if all(isinstance(c, float) and 0 <= c <= 1 for c in channels):
                rgb = [int(round(c * 255)) for c in channels]
        thickness = values.get("Thickness2") if values.get("Enabled2", 1) != 0 else None
        layers.append({
            "textplus_node": node.group(1),
            "family": str(values["Font"]).strip(),
            "face": str(values.get("Style") or "Regular").strip(),
            "size_fusion_units": values.get("Size"),
            "fill_rgb": rgb,
            "fill_opacity": values.get("Alpha1"),
            "outline_thickness_fusion_units": thickness,
            "shadow_enabled": values.get("Enabled3"),
            "explicit_inputs": sorted(values),
        })
    if not layers:
        raise ValueError(f"reference_has_no_literal_font_textplus:{source}")
    # The animation is a dependency, not a visual match. Expressions/keyframes
    # require a renderer and source motion evidence before scoring.
    splines = re.findall(r"(?m)^\s*([A-Za-z_]\w*)\s*=\s*BezierSpline\s*\{", content)
    expressions = len(re.findall(r"\bExpression\s*=", content))
    effect_nodes = sorted(set(re.findall(
        r"(?m)^\s*[A-Za-z_]\w*\s*=\s*"
        r"(Background|RectangleMask|Merge|Transform|SoftGlow|Glow|Blur|"
        r"DirectionalBlur|Dissolve|Custom|Displace|ColorCorrector)\s*\{", content
    )))
    first = layers[0]
    return [{
        "reference_id": f"{sha[:16]}:fusion_preset",
        "path": source, "sha256": sha,
        "preset_name": Path(source.split("!")[-1]).stem,
        "verification_status": "unverified_example",
        "renderer_lane": "fusion_textplus",
        "family": first["family"], "face": first["face"],
        "size_fusion_units": first["size_fusion_units"],
        "fill_rgb": first["fill_rgb"],
        "outline_thickness_fusion_units": first["outline_thickness_fusion_units"],
        "shadow_enabled": first["shadow_enabled"],
        "explicit_inputs": first["explicit_inputs"],
        "text_layers": layers,
        "effect_node_types": effect_nodes,
        "animation_evidence": {
            "bezier_spline_names": sorted(splines),
            "expression_count": expressions,
            "status": "detected_not_visually_compared" if splines or expressions else "no_motion_evidence_in_file",
        },
    }]


def parse_fusion_textplus_presets(paths: Sequence[Path]) -> List[Dict[str, Any]]:
    """Read individual Text+ .setting/.comp examples without executing Fusion syntax."""
    references: List[Dict[str, Any]] = []
    for path in paths:
        if not path.is_file() or path.suffix.lower() not in {".setting", ".comp"}:
            raise ValueError(f"unsupported_reference_preset:{path}")
        if path.stat().st_size > 2_000_000:
            raise ValueError(f"reference_preset_too_large:{path}")
        references.extend(parse_fusion_textplus_bytes(path.read_bytes(), str(path)))
    return references


def parse_reference_library(root: Path) -> Tuple[List[Dict[str, Any]], List[str]]:
    """Read installed-style examples directly from a local folder and downloaded ZIP/DRFX."""
    if not root.is_dir():
        raise ValueError(f"reference_library_not_directory:{root}")
    candidates: List[Dict[str, Any]] = []
    skipped: List[str] = []
    seen: set[str] = set()
    count = 0

    def accept(raw: bytes, source: str) -> None:
        nonlocal count
        if len(raw) > 2_000_000:
            skipped.append(f"too_large:{source}")
            return
        digest = hashlib.sha256(raw).hexdigest()
        if digest in seen:
            return  # A .setting can also occur inside its pack's .drfx.
        seen.add(digest)
        count += 1
        if count > 200:
            raise ValueError("reference_library_limit_200_presets")
        try:
            candidates.extend(parse_fusion_textplus_bytes(raw, source))
        except (ValueError, UnicodeError) as exc:
            skipped.append(f"{source}:{exc}")

    def archive(raw: bytes, source: str, depth: int) -> None:
        if depth > 1 or len(raw) > 30_000_000:
            skipped.append(f"archive_limit:{source}")
            return
        try:
            with zipfile.ZipFile(io.BytesIO(raw)) as z:
                if len(z.infolist()) > 1000:
                    skipped.append(f"archive_too_many_entries:{source}")
                    return
                for item in sorted(z.infolist(), key=lambda entry: (entry.filename.lower().endswith(".drfx"), entry.filename.lower())):
                    name = item.filename
                    ext = Path(name).suffix.lower()
                    if item.is_dir() or ext not in {".setting", ".comp", ".drfx"}:
                        continue
                    if item.file_size > (2_000_000 if ext != ".drfx" else 30_000_000):
                        skipped.append(f"entry_too_large:{source}!{name}")
                        continue
                    payload = z.read(item)
                    if ext == ".drfx":
                        archive(payload, f"{source}!{name}", depth + 1)
                    else:
                        accept(payload, f"{source}!{name}")
        except (zipfile.BadZipFile, RuntimeError, OSError, ValueError) as exc:
            skipped.append(f"archive_unreadable:{source}:{exc}")

    for path in sorted(root.rglob("*"), key=lambda p: str(p).lower()):
        if not path.is_file():
            continue
        ext = path.suffix.lower()
        if ext not in {".setting", ".comp", ".zip", ".drfx"}:
            continue
        if ext in {".setting", ".comp"}:
            if path.stat().st_size <= 2_000_000:
                accept(path.read_bytes(), str(path))
            else:
                skipped.append(f"too_large:{path}")
        elif path.stat().st_size <= 30_000_000:
            archive(path.read_bytes(), str(path), depth=0)
        else:
            skipped.append(f"archive_too_large:{path}")
    return candidates, skipped


def parse_basic_title_fcpxml_reference(path: Path) -> Dict[str, Any]:
    """Read one actual Basic Title style from FCPXML, without treating it as a render proof."""
    if not path.is_file() or path.suffix.lower() != ".fcpxml":
        raise ValueError(f"unsupported_basic_title_reference:{path}")
    if path.stat().st_size > 2_000_000:
        raise ValueError(f"reference_preset_too_large:{path}")
    raw = path.read_bytes()
    root = ElementTree.fromstring(raw)
    effects = {
        effect.get("id"): effect
        for effect in root.findall(".//resources/effect")
    }
    titles = []
    for title in root.iter("title"):
        effect = effects.get(title.get("ref"))
        if effect is None or "Basic Title.moti" not in (effect.get("uid") or ""):
            continue
        style = title.find("./text-style-def/text-style")
        if style is not None and style.get("font"):
            titles.append((title, style))
    if len(titles) != 1:
        raise ValueError(f"reference_requires_exactly_one_basic_title:{path}:found={len(titles)}")
    title, style = titles[0]

    def finite_number(attribute: str, nonnegative: bool = True) -> Optional[float]:
        raw_value = style.get(attribute)
        if raw_value is None:
            return None
        try:
            value = float(raw_value)
            return value if math.isfinite(value) and (not nonnegative or value >= 0) else None
        except ValueError:
            return None

    def rgba(attribute: str) -> Optional[List[float]]:
        try:
            channels = [float(v) for v in (style.get(attribute) or "").split()]
        except ValueError:
            return None
        if len(channels) != 4 or not all(math.isfinite(v) and 0 <= v <= 1 for v in channels):
            return None
        return channels

    fill = rgba("fontColor")
    bold = style.get("bold") == "1"
    italic = style.get("italic") == "1"
    face = style.get("fontFace") or (
        "Bold Italic" if bold and italic else "Bold" if bold else "Italic" if italic else "Regular"
    )
    position = title.find("adjust-transform")
    sha = hashlib.sha256(raw).hexdigest()
    return {
        "reference_id": f"{sha[:16]}:basic_title",
        "path": str(path), "sha256": sha,
        "verification_status": "unverified_example",
        "renderer_lane": "resolve_basic_title_fcpxml",
        "title_name": title.get("name"),
        "family": style.get("font"), "face": face,
        "size_fcpxml_units": finite_number("fontSize"),
        "fill_rgb": [round(v * 255) for v in fill[:3]] if fill else None,
        "fill_opacity": fill[3] if fill else None,
        "stroke_width_fcpxml_units": finite_number("strokeWidth"),
        "shadow_offset_fcpxml_units": finite_number("shadowOffset", nonnegative=False),
        "position_fcpxml_units": position.get("position") if position is not None else None,
        "explicit_inputs": sorted(style.attrib),
    }


def parse_reference_presets(paths: Sequence[Path]) -> List[Dict[str, Any]]:
    references: List[Dict[str, Any]] = []
    for path in paths:
        if path.suffix.lower() == ".fcpxml":
            references.append(parse_basic_title_fcpxml_reference(path))
        else:
            references.extend(parse_fusion_textplus_presets([path]))
    return references


def _reference_color_comparison(reference_rgb: Any, samples: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    if reference_rgb is None:
        return {"status": "not_specified_in_preset"}
    observed = [row["fill_rgb"] for row in samples if row.get("fill_rgb") is not None]
    if not observed:
        return {"status": "missing_source_color"}
    # A single style profile may contain white, yellow and other color spans;
    # report every observation rather than claiming one profile-wide color.
    distances = [round(math.dist(reference_rgb, rgb), 2) for rgb in observed]
    return {"status": "observed_color_distance", "distances_rgb": distances,
            "mean_rgb_distance": round(sum(distances) / len(distances), 2),
            "sample_count": len(observed)}


def _reference_style_weight(style: str) -> Optional[int]:
    # Named variable-font weight instances can have only one physical .ttf.
    # An exact Bold font takes priority; otherwise wght=700 is a real instance,
    # not an artificial bold drawn over a Regular face.
    key = normalized_token(style)
    return {
        "thin": 100, "extralight": 200, "light": 300, "regular": 400,
        "medium": 500, "semibold": 600, "demibold": 600, "bold": 700,
        "extrabold": 800, "black": 900, "heavy": 900,
    }.get(key)


def compare_reference_presets(
    references: Sequence[Dict[str, Any]], faces: Sequence[Dict[str, Any]],
    prepared_by_profile: Dict[str, List[Dict[str, Any]]],
    profile_results: Sequence[Dict[str, Any]], options: Dict[str, int],
) -> List[Dict[str, Any]]:
    """Compare each preset's available text layers; never auto-select a style."""
    indexed: Dict[Tuple[str, str], List[Dict[str, Any]]] = defaultdict(list)
    by_family: Dict[str, set[str]] = defaultdict(set)
    for face in faces:
        indexed[candidate_key(face)].append(face)
        by_family[normalized_token(face.get("family"))].add(str(face.get("face")))

    def lookup(layer: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        key = candidate_key(layer)
        matches = sorted(indexed.get(key, []), key=lambda row: (
            -int(bool(row.get("installed_on_windows"))),
            str(row.get("path") or "").lower(), int(row.get("index") or 0),
        ))
        if matches:
            return matches[0]
        weight = _reference_style_weight(layer["face"])
        if weight is None:
            return None
        variables = []
        for candidate in faces:
            if normalized_token(candidate.get("family")) != key[0]:
                continue
            axis = next((a for a in candidate.get("variable_axes") or []
                         if a.get("tag") == "wght"), None)
            if axis and float(axis["min"]) <= weight <= float(axis["max"]):
                variables.append(candidate)
        if variables:
            variables.sort(key=lambda row: (-int(bool(row.get("installed_on_windows"))),
                                            str(row.get("path") or "").lower()))
            return {**variables[0], "reference_variable_weight": weight}
        return None

    output: List[Dict[str, Any]] = []
    for reference in references:
        layers = reference.get("text_layers") or [reference]
        layer_fonts = [(layer, lookup(layer)) for layer in layers]
        rows = []
        for profile in profile_results:
            profile_id = profile["style_profile_id"]
            prepared = prepared_by_profile[profile_id]
            source_samples = [row["sample"] for row in prepared]
            possibilities = []
            for layer, font in layer_fonts:
                key = candidate_key(layer)
                if font is None:
                    shape = {"status": "exact_font_face_unavailable", "score": None,
                             "available_family_faces": sorted(by_family.get(key[0], set()))[:12]}
                else:
                    measured = evaluate_face(
                        font, prepared, max_render_font_size_px=options["max_render_font_size_px"],
                        max_glyph_side_px=options["max_glyph_side_px"],
                        max_glyph_pixels=options["max_glyph_pixels"],
                    )
                    shape = {
                        "status": "compared_source_glyph_mask" if measured.get("samples_scored") else "render_unavailable",
                        "score": measured.get("visual_score") if measured.get("samples_scored") else None,
                        "samples_scored": measured.get("samples_scored", 0),
                        "font_path": font["path"], "font_index": font["index"],
                        "installed_on_windows": bool(font.get("installed_on_windows")),
                        "reference_variable_weight": font.get("reference_variable_weight"),
                        "variable_axes": font.get("variable_axes") or [],
                        "generic_top_score": profile.get("top_score"),
                    }
                color = _reference_color_comparison(layer.get("fill_rgb"), source_samples)
                possibilities.append((layer, shape, color))
            # Matching one text layer is not matching the entire multi-layer preset.
            selected, shape, color = max(possibilities, key=lambda row: (
                float(row[1].get("score") if row[1].get("score") is not None else -1),
                -float(row[2].get("mean_rgb_distance", 999)),
            ))
            basic_title = reference.get("renderer_lane") == "resolve_basic_title_fcpxml"
            size_value = selected.get("size_fcpxml_units" if basic_title else "size_fusion_units")
            outline_value = selected.get("stroke_width_fcpxml_units" if basic_title
                                         else "outline_thickness_fusion_units")
            shadow_value = selected.get("shadow_offset_fcpxml_units" if basic_title
                                        else "shadow_enabled")
            rows.append({
                "style_profile_id": profile_id,
                "matching_text_layer": selected.get("textplus_node"),
                "text_layer_count": len(layers),
                "match_coverage": "font_glyph_and_observed_fill_only",
                "font_shape": shape,
                "fill_color": color,
                "font_size": {
                    "status": "requires_renderer_pixel_proof" if size_value is not None
                              else "not_specified_in_preset",
                    "reference_value": size_value,
                    "units": "fcpxml" if basic_title else "fusion",
                },
                "outline": {
                    "status": "requires_renderer_pixel_proof" if outline_value is not None
                              else "not_specified_in_preset",
                    "reference_value": outline_value,
                    "units": "fcpxml" if basic_title else "fusion",
                },
                "shadow": {"status": "requires_renderer_pixel_proof" if shadow_value is not None
                           else "not_specified_in_preset"},
                "position": {"status": "requires_renderer_pixel_proof" if basic_title
                             and reference.get("position_fcpxml_units") is not None
                             else "not_compared"},
                "animation": {"status": "not_compared_to_source_motion",
                              "preset_evidence": reference.get("animation_evidence")},
                "renderer_lane": reference.get("renderer_lane", "fusion_textplus"),
                "actionable": False,
            })
        output.append({"reference": reference, "profiles": rows, "actionable": False,
                       "reason": "full_style_and_animation_not_visually_verified"})
    return output



def _render_absolute_font_mask(
    face: Dict[str, Any], text: str, canvas_size: Tuple[int, int],
    observed_bbox: Tuple[int, int, int, int], font_size_px: int,
) -> Optional[np.ndarray]:
    """Pillow font pixels, not source-height-normalized or Resolve title units."""
    width, height = canvas_size
    try:
        font = ImageFont.truetype(face["path"], font_size_px, index=int(face.get("index") or 0))
        if face.get("reference_variable_weight") is not None:
            axes = face.get("variable_axes") or []
            if axes:
                font.set_variation_by_axes([
                    float(face["reference_variable_weight"]) if axis["tag"] == "wght"
                    else float(axis["default"])
                    for axis in axes
                ])
        bbox = _safe_font_bbox(font, text, 0, 8192, 16_000_000)
        if bbox is None:
            return None
        left, top, right, bottom = bbox
        if right - left >= width - 2 or bottom - top >= height - 2:
            return None
        x = int(round((observed_bbox[0] + observed_bbox[2] - (right - left)) / 2 - left))
        y = int(round((observed_bbox[1] + observed_bbox[3] - (bottom - top)) / 2 - top))
        image = Image.new("L", (width, height), 0)
        ImageDraw.Draw(image).text((x, y), text, font=font, fill=255)
        return np.asarray(image, dtype=np.uint8)
    except (OSError, ValueError, MemoryError, OverflowError):
        return None


def _render_effect_trial(
    glyph: np.ndarray, background_bgr: np.ndarray, fill_rgb: Sequence[int],
    fill_opacity: float, outline_px: int, shadow_xy: Tuple[int, int],
) -> np.ndarray:
    """Small independent local preview; not a Fusion/Resolve renderer."""
    alpha = glyph.astype(np.float32) / 255.0
    composite = background_bgr.astype(np.float32)
    if shadow_xy != (0, 0):
        dx, dy = shadow_xy
        moved = np.zeros_like(alpha)
        y0, y1 = max(0, dy), min(alpha.shape[0], alpha.shape[0] + dy)
        x0, x1 = max(0, dx), min(alpha.shape[1], alpha.shape[1] + dx)
        moved[y0:y1, x0:x1] = alpha[y0-dy:y1-dy, x0-dx:x1-dx]
        shade = cv2.GaussianBlur(moved, (0, 0), 1.4) * 0.5
        composite *= (1 - shade[..., None])  # black shadow, 50% alpha
    if outline_px:
        k = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (2 * outline_px + 1,) * 2)
        outer = cv2.dilate(alpha, k)
        stroke = np.clip(outer - alpha, 0, 1)
        composite *= (1 - stroke[..., None])  # black outline
    fill = np.array(list(reversed(fill_rgb)), dtype=np.float32)
    a = (alpha * fill_opacity)[..., None]
    composite = composite * (1 - a) + fill * a
    return np.clip(composite, 0, 255).astype(np.uint8)




def _estimate_opacity_on_known_plate(
    composite_bgr: np.ndarray, plate_bgr: np.ndarray,
    glyph: np.ndarray, fill_rgb: Sequence[int],
) -> Dict[str, Any]:
    """Estimate blend alpha only with a known background and known fill RGB."""
    interior = glyph > 245  # Ignore antialias coverage at glyph edges.
    foreground = np.array(list(reversed(fill_rgb)), dtype=np.float32)
    background = plate_bgr.astype(np.float32)
    color_delta = foreground - background
    contrast = np.sum(color_delta ** 2, axis=2)
    valid = interior & (contrast >= 30.0 ** 2)
    if int(np.count_nonzero(valid)) < 100:
        return {"status": "insufficient_known_plate_contrast", "opacity": None}
    residual = composite_bgr.astype(np.float32) - background
    alpha = float(np.sum(residual[valid] * color_delta[valid]) / np.sum(contrast[valid]))
    alpha = float(np.clip(alpha, 0.0, 1.0))
    predicted = background + alpha * color_delta
    error = float(np.mean(np.abs(composite_bgr.astype(np.float32)[valid] - predicted[valid])))
    return {
        "status": "measured_with_known_plate",
        "opacity": round(alpha, 4),
        "pixels_used": int(np.count_nonzero(valid)),
        "reconstruction_mae_rgb": round(error, 4),
    }


def _opacity_known_plate_calibration(
    glyph: np.ndarray, fill_rgb: Sequence[int], proof_dir: Path,
) -> Dict[str, Any]:
    """A fixed synthetic check; cannot infer alpha from an unknown baked-in plate."""
    plate = np.empty((*glyph.shape, 3), dtype=np.uint8)
    plate[:] = (80, 120, 155)  # Known BGR background, not source scene pixels.
    cases = []
    panels = []
    for alpha in (0.30, 0.60, 1.00):
        image = _render_effect_trial(glyph, plate, fill_rgb, alpha, 0, (0, 0))
        measured = _estimate_opacity_on_known_plate(image, plate, glyph, fill_rgb)
        cases.append({"expected": alpha, **measured})
        bar = np.full((26, image.shape[1], 3), 30, dtype=np.uint8)
        label = f"KNOWN alpha={alpha:.2f}; measured={measured.get('opacity')}"
        cv2.putText(bar, label, (8, 19), cv2.FONT_HERSHEY_SIMPLEX, 0.48,
                    (240, 240, 240), 1, cv2.LINE_AA)
        panels.append(np.vstack((bar, image)))
    passed = all(case.get("status") == "measured_with_known_plate"
                 and abs(case["opacity"] - case["expected"]) <= 0.02 for case in cases)
    cv2.imwrite(str(proof_dir / "one_frame_opacity_calibration.png"), np.vstack(panels))
    return {
        "status": "synthetic_pass" if passed else "synthetic_fail",
        "method": "known_background_rgb_blend_fit",
        "test_cases": cases,
        "image": str(proof_dir / "one_frame_opacity_calibration.png"),
        "real_source_opacity": None,
        "real_source_status": "unresolved_without_matching_background_and_unblurred_glyph",
        "note": "Calibration uses a synthetic known plate. It is not evidence that opacity "
                "can be recovered from a moving baked-in caption.",
    }

def _source_edge_effect_evidence(
    source_bgr: np.ndarray, observed: np.ndarray, proof_dir: Path,
) -> Dict[str, Any]:
    """Detect dark fringe *near glyph contours*, without needing a clean plate.

    Pair each outside-edge pixel with one farther outward along the local mask
    normal. A dark edge compared with its nearby control is evidence, not a
    measurement of the original Fusion shadow/outline/opacity parameters.
    """
    ink = observed > 0
    if not np.any(ink):
        return {"status": "insufficient_source_glyph_mask"}
    h, w = ink.shape
    distance = cv2.distanceTransform((~ink).astype(np.uint8), cv2.DIST_L2, 5)
    gy, gx = np.gradient(distance)
    norm = np.maximum(np.hypot(gx, gy), 0.001)
    gy, gx = gy / norm, gx / norm
    yy, xx = np.indices((h, w), dtype=np.float32)
    near = (distance >= 1.0) & (distance < 3.5)
    near &= (xx >= 8) & (xx < w - 8) & (yy >= 8) & (yy < h - 8)
    lightness = cv2.cvtColor(source_bgr, cv2.COLOR_BGR2LAB)[:, :, 0].astype(np.float32)
    far_lightness = cv2.remap(
        lightness, (xx + 5.0 * gx).astype(np.float32),
        (yy + 5.0 * gy).astype(np.float32), cv2.INTER_LINEAR,
        borderMode=cv2.BORDER_REFLECT_101,
    )
    # Positive means pixels close to text are darker than pixels 5px outward.
    contrast = far_lightness - lightness
    selectors = {"right": gx > 0.65, "left": gx < -0.65,
                 "down": gy > 0.65, "up": gy < -0.65}
    directions: Dict[str, Dict[str, Any]] = {}
    for name, selector in selectors.items():
        region = near & selector
        if int(np.count_nonzero(region)) < 60:
            continue
        values = contrast[region]
        directions[name] = {
            "pixels": int(values.size),
            "median_darkening_lab_l": round(float(np.median(values)), 2),
            "fraction_darker_by_12_lab_l": round(float(np.mean(values > 12)), 4),
        }
    if len(directions) != 4:
        return {"status": "insufficient_directional_edge_samples", "directions": directions}

    # Directional asymmetry is more consistent with a displaced dark fringe
    # than a uniform black stroke, but busy source video can mimic it.
    strong = [name for name, val in directions.items()
              if val["fraction_darker_by_12_lab_l"] >= 0.58
              and val["median_darkening_lab_l"] >= 12]
    opposites = {"right": "left", "left": "right", "up": "down", "down": "up"}
    # A weak-versus-strong threshold misses shadows when a thin dark edge
    # surrounds every side. Compare opposing edges *relatively* instead.
    offset_directions = [name for name in strong if (
        directions[name]["median_darkening_lab_l"]
        - directions[opposites[name]]["median_darkening_lab_l"] >= 24.0
        and directions[name]["fraction_darker_by_12_lab_l"]
        - directions[opposites[name]]["fraction_darker_by_12_lab_l"] >= 0.15
    )]
    shadow_possible = bool(offset_directions)
    symmetric_dark_edge = len(strong) >= 3

    # Diagnostics only: CLAHE enhances local contrast for inspection, not scoring.
    display = cv2.createCLAHE(clipLimit=2.0, tileGridSize=(8, 8)).apply(
        lightness.astype(np.uint8))
    display = cv2.cvtColor(display, cv2.COLOR_GRAY2BGR)
    display[near] = (210, 185, 80)  # thin measurement band in cyan/yellow
    display[near & (contrast > 12)] = (60, 60, 255)  # dark fringe evidence, red
    diag_path = proof_dir / "one_frame_edge_evidence.png"
    cv2.imwrite(str(diag_path), display)
    return {
        "status": "provisional_local_edge_evidence",
        "method": "lab_l_near_glyph_vs_5px_outward_normal_control",
        "diagnostic_image": str(diag_path),
        "shadow_presence": {
            "status": "possible_dark_offset_fringe" if shadow_possible else "not_established",
            "confidence": "medium" if len(offset_directions) >= 2 else "low",
            "supported_directions": offset_directions,
            "offset_px": None,
            "opacity": None,
        },
        "outline_presence": {
            "status": "possible_symmetric_dark_fringe" if symmetric_dark_edge else "not_established",
            "confidence": "low", "width_px": None,
        },
        "directional_darkening": directions,
        "opacity": "unresolved_without_true_background",
        "limitation": "Nearby scene edges and glyph-mask errors can mimic dark fringes; "
                      "no exact shadow/outline parameters inferred.",
    }


def _fit_one_frame_effects(
    source_bgr: np.ndarray, observed: np.ndarray,
    sample: Dict[str, Any], combinations: List[Dict[str, Any]],
    proof_dir: Path, max_successful: int = 0,
) -> Dict[str, Any]:
    """Fit one caption with an *estimated* plate; do not infer exact opacity."""
    bbox = mask_bbox(observed)
    if bbox is None:
        return {"status": "source_mask_missing"}
    # No clean plate exists in a baked-in frame. Inpainting is strictly a
    # provisional visual hypothesis, never ground truth for alpha or shadow.
    removal = cv2.dilate((observed > 0).astype(np.uint8) * 255,
                         np.ones((9, 9), np.uint8))
    plate = cv2.inpaint(source_bgr, removal, 7, cv2.INPAINT_TELEA)
    cv2.imwrite(str(proof_dir / "estimated_background.png"), plate)
    measured_glyph_bbox_px = [int(bbox[0]), int(bbox[1]),
                              int(bbox[2] - bbox[0]), int(bbox[3] - bbox[1])]
    panels = [("SOURCE - baked-in pixels", source_bgr)]
    for combination in combinations:
        font = combination["font_source"]
        fill = combination["fill_source"]["rgb"]
        face = {"path": font["font_file"], "index": int(font.get("font_index") or 0),
                "reference_variable_weight": font.get("reference_variable_weight"),
                "variable_axes": font.get("variable_axes") or []}
        target_h = measured_glyph_bbox_px[3]
        sizes = range(max(8, int(target_h * 0.9)),
                      min(300, max(12, int(target_h * 2.0))) + 1, 4)
        size_trials = []
        for px in sizes:
            mask = _render_absolute_font_mask(face, sample["text"],
                                              (observed.shape[1], observed.shape[0]), bbox, px)
            if mask is None:
                continue
            m = mask_score(observed, mask)
            size_trials.append((m["score"], px, mask))
        if not size_trials:
            combination["effects_proof"] = {"status": "font_render_failed"}
            continue
        _, px, glyph = max(size_trials, key=lambda t: (t[0], -t[1]))
        core = (cv2.erode(glyph, np.ones((3, 3), np.uint8)) > 180) & (observed > 0)
        border = (cv2.dilate((glyph > 32).astype(np.uint8), np.ones((11, 11), np.uint8)) > 0) & (~core)
        if core.sum() < 15 or border.sum() < 15:
            combination["effects_proof"] = {"status": "insufficient_core_or_border_pixels"}
            continue

        # Separate local fit scores; keep the previous combined ranking intact.
        def error(rgb: np.ndarray, region: np.ndarray) -> float:
            return float(np.abs(rgb.astype(np.int16) - source_bgr.astype(np.int16))[region].mean())

        opacity_trials = [(error(_render_effect_trial(glyph, plate, fill, op, 0, (0, 0)), core), op)
                          for op in (0.6, 0.8, 1.0)]
        opacity_mae, opacity = min(opacity_trials)
        opacity_gain = next(err for err, value in opacity_trials if value == 1.0) - opacity_mae
        outline_trials = [(error(_render_effect_trial(glyph, plate, fill, opacity, stroke, (0, 0)), border), stroke)
                          for stroke in (0, 1, 2, 3, 4)]
        outline_mae, outline_px = min(outline_trials)
        outline_gain = next(err for err, value in outline_trials if value == 0) - outline_mae
        shadow_trials = [(error(_render_effect_trial(glyph, plate, fill, opacity, outline_px, offset), border), offset)
                         for offset in ((0, 0), (0, 2), (2, 2), (0, 4), (3, 3))]
        shadow_mae, shadow_xy = min(shadow_trials)
        shadow_gain = next(err for err, value in shadow_trials if value == (0, 0)) - shadow_mae
        trial = _render_effect_trial(glyph, plate, fill, opacity, outline_px, shadow_xy)
        region = core | border
        full_mae = error(trial, region)
        frame_bbox = None
        if sample.get("crop_bbox"):
            frame_bbox = [int(sample["crop_bbox"][0] + bbox[0]),
                          int(sample["crop_bbox"][1] + bbox[1]),
                          measured_glyph_bbox_px[2], measured_glyph_bbox_px[3]]
        combination["effects_proof"] = {
            "status": "provisional_inpaint_plate_not_render_calibrated",
            "source_glyph_bbox_px_in_frame": frame_bbox,
            "source_glyph_bbox_px_in_crop": measured_glyph_bbox_px,
            "render_recipe_px": {
                "font_family": font["family"], "font_face": font["face"],
                "font_file": font["font_file"], "font_size_pillow_px": px,
                "fill_rgb": fill, "fill_opacity_trial": opacity,
                "fill_opacity_verified": None,
                "outline_width_px_trial": outline_px, "outline_rgb_trial": [0, 0, 0],
                "outline_width_px_verified": None,
                "shadow_offset_xy_px_trial": list(shadow_xy),
                "shadow_offset_xy_px_verified": None,
                "shadow_rgb_trial": [0, 0, 0], "shadow_opacity_trial": 0.5,
                "shadow_blur_sigma_px_trial": 1.4,
            },
            "property_scores": {
                "absolute_size_mask_similarity": round(max(size_trials, key=lambda t: t[0])[0], 6),
                "fill_opacity_core_mae_rgb": round(opacity_mae, 4),
                "fill_opacity_improvement_over_opaque_mae": round(opacity_gain, 4),
                "outline_border_mae_rgb": round(outline_mae, 4),
                "outline_improvement_over_no_stroke_mae": round(outline_gain, 4),
                "shadow_border_mae_rgb": round(shadow_mae, 4),
                "shadow_improvement_over_no_shadow_mae": round(shadow_gain, 4),
                "composite_foreground_mae_rgb": round(full_mae, 4),
            },
            "confidence": {
                "size": "approximate_source_mask_fit",
                "opacity": "unknown_without_clean_background",
                "outline": "unknown_without_clean_background",
                "shadow": "unknown_without_clean_background",
            },
            "resolve_mapping": "pixel-space evidence only; Resolve Basic Title/Fusion adapter must calibrate units",
        }
        panels.append((f"EFFECT TRIAL: {font['family']} / {px}px", trial))
        if max_successful and len(panels)-1 >= max_successful:
            break
    if len(panels) > 1:
        image = []
        for label, panel in panels:
            bar = np.full((28, panel.shape[1], 3), 30, np.uint8)
            cv2.putText(bar, label[:60], (8, 19), cv2.FONT_HERSHEY_SIMPLEX,
                        0.5, (240, 240, 240), 1, cv2.LINE_AA)
            image.append(np.vstack([bar, panel]))
        cv2.imwrite(str(proof_dir / "one_frame_effects_comparison.png"), np.vstack(image))
    return {
        "status": "provisional_one_frame_effects_proof",
        "estimated_background": str(proof_dir / "estimated_background.png"),
        "comparison_image": str(proof_dir / "one_frame_effects_comparison.png"),
        "source_background_is_known": False,
        "note": "Baked-in captions obscure the clean plate. Opacity/outline/shadow are fitted hypotheses, not verified original parameters. No animation matching.",
    }



def _edge_strengths(evidence: Dict[str, Any]) -> Dict[str, float]:
    """The existing whole-caption edge evidence expressed as directional strengths."""
    strengths = {}
    for direction in ("left", "right", "up", "down"):
        row = evidence.get("directional_darkening", {}).get(direction)
        if not row:
            return {}
        strengths[direction] = (
            max(0.0, float(row["median_darkening_lab_l"])) / 60.0
            + float(row["fraction_darker_by_12_lab_l"])
        )
    return strengths


def _effect_components(evidence: Dict[str, Any]) -> Dict[str, float]:
    strengths = _edge_strengths(evidence)
    if len(strengths) != 4:
        return {}
    softness = []
    for direction in ("left", "right", "up", "down"):
        row = evidence["directional_darkening"][direction]
        median = max(0.0, float(row["median_darkening_lab_l"]))
        frac = float(row["fraction_darker_by_12_lab_l"])
        softness.append(frac / (0.25 + median / 12.0))
    return {
        **strengths,
        "outline_energy": min(strengths.values()),
        "shadow_dx": strengths["right"] - strengths["left"],
        "shadow_dy": strengths["down"] - strengths["up"],
        "softness": float(np.mean(softness)),
    }


def _effect_distance(source: Dict[str, Any], candidate: Dict[str, Any]) -> Tuple[float, Dict[str, float]]:
    """The accepted full-caption ranking: direction, outline, shadow and softness."""
    src, dst = _effect_components(source), _effect_components(candidate)
    if not src or not dst:
        return float("inf"), {}
    directions = ("left", "right", "up", "down")
    raw = float(np.mean([abs(src[key] - dst[key]) for key in directions]))
    outline = abs(src["outline_energy"] - dst["outline_energy"])
    shadow = abs(src["shadow_dx"] - dst["shadow_dx"]) + abs(src["shadow_dy"] - dst["shadow_dy"])
    softness = abs(src["softness"] - dst["softness"])
    mismatch = 0.25 if max(directions, key=src.get) != max(directions, key=dst.get) else 0.0
    score = 0.20 * raw + 0.20 * outline + 0.45 * shadow + 0.15 * softness + mismatch
    return score, {"directional": round(raw, 6), "outline": round(outline, 6),
                   "shadow": round(shadow, 6), "softness": round(softness, 6),
                   "direction_penalty": round(mismatch, 6)}


def _rank_one_frame_effects(
    source_bgr: np.ndarray, observed: np.ndarray, proof_dir: Path,
    source_edge: Dict[str, Any],
) -> Dict[str, Any]:
    """Rank whole-caption trials, but never add an unsupported effect."""
    if len(source_edge.get("directional_darkening", {})) != 4:
        return {"status": "insufficient_source_edge_evidence", "top_three": []}
    neutral = np.full_like(source_bgr, 180)
    offsets = ((0, 0), (0, 2), (2, 0), (3, 0), (2, 2), (-2, 2), (3, 3), (0, 4))
    trials = []
    for outline in (0, 1, 2, 3):
        for offset in offsets:
            rendered = _render_effect_trial(observed, neutral, (255, 255, 255), 1.0, outline, offset)
            candidate_edge = _source_edge_effect_evidence(rendered, observed, proof_dir)
            score, parts = _effect_distance(source_edge, candidate_edge)
            trials.append((score, outline, offset, parts))
    trials.sort(key=lambda row: (row[0], row[1], row[2]))

    no_effect = next(row for row in trials if row[1] == 0 and row[2] == (0, 0))
    shadow_only = min((row for row in trials if row[1] == 0 and row[2] != (0, 0)), key=lambda row: row[0])
    shadow_gain = no_effect[0] - shadow_only[0]
    shadow_signal = source_edge.get("shadow_presence", {}).get("status") == "possible_dark_offset_fringe"
    # Require both measured source evidence and a meaningful improvement over no shadow.
    shadow_enabled = shadow_signal and shadow_gain > max(0.05, 0.08 * no_effect[0])
    shadow_offset = shadow_only[2] if shadow_enabled else (0, 0)

    no_outline = next(row for row in trials if row[1] == 0 and row[2] == shadow_offset)
    outline_candidate = min((row for row in trials if row[1] > 0 and row[2] == shadow_offset), key=lambda row: row[0])
    outline_gain = no_outline[0] - outline_candidate[0]
    # The common thin-outline case may have strong *fraction* evidence without a
    # large median darkness. Require darkness on all sides, not just one shadow edge.
    fractions = [float(row["fraction_darker_by_12_lab_l"])
                 for row in source_edge["directional_darkening"].values()]
    outline_signal = (
        source_edge.get("outline_presence", {}).get("status") == "possible_symmetric_dark_fringe"
        or min(fractions) >= 0.35
    )
    outline_enabled = outline_signal and outline_gain > max(0.05, 0.08 * no_outline[0])

    eligible = [row for row in trials
                if (row[1] > 0 if outline_enabled else row[1] == 0)
                and (row[2] != (0, 0) if shadow_enabled else row[2] == (0, 0))]
    selected = eligible[0]  # Deterministic best *eligible* trial, not best raw trial.
    return {
        "status": "evidence_gated_provisional_effect_comparison",
        "trials_evaluated": len(trials),
        "method": "whole_caption_independent_presence_then_effect_ranking_v1",
        "shadow_opacity_trial": 0.5 if selected[2] != (0, 0) else 0.0,
        "shadow_blur_sigma_px_trial": 1.4 if selected[2] != (0, 0) else 0.0,
        "effect_presence_gate": {
            "shadow": {
                "enabled": bool(shadow_enabled),
                "source_status": source_edge.get("shadow_presence", {}).get("status", "unknown"),
                "gain_over_no_shadow": round(shadow_gain, 6),
            },
            "outline": {
                "enabled": bool(outline_enabled),
                "source_status": source_edge.get("outline_presence", {}).get("status", "unknown"),
                "min_direction_dark_fraction": round(min(fractions), 6),
                "gain_over_no_outline": round(outline_gain, 6),
            },
            "selection_rule": "source_evidence_and_improvement_required; otherwise_effect_off",
        },
        "selected_effect_trial": {
            "outline_width_px_trial": selected[1],
            "shadow_offset_xy_px_trial": list(selected[2]),
            "edge_distance_lower_is_better": round(selected[0], 6),
            "component_distances": selected[3],
        },
        "top_three": [{"outline_width_px_trial": outline,
                       "shadow_offset_xy_px_trial": list(offset),
                       "edge_distance_lower_is_better": round(score, 6),
                       "component_distances": parts}
                      for score, outline, offset, parts in eligible[:3]],
        "confidence": "provisional_busy_source_background",
    }


def write_one_frame_visual_proof(
    reference_matches: Sequence[Dict[str, Any]],
    prepared_by_profile: Dict[str, List[Dict[str, Any]]],
    profile_id: str,
    proof_dir: Path,
    options: Dict[str, int],
    generic_candidates: Sequence[Dict[str, Any]] = (),
    slant_policy: Optional[str] = None,
    dominant_families: Sequence[str] = (),
    optional_uncertain: bool = False,
) -> Dict[str, Any]:
    """Compare independent source properties; visualize mixed font + fill candidates."""
    if profile_id not in prepared_by_profile:
        raise ValueError(f"visual_proof_profile_not_prepared:{profile_id}")
    prepared = prepared_by_profile[profile_id][0]
    sample = prepared["sample"]
    observed = prepared["mask"]
    source_bgr = cv2.imread(str(sample["crop_path"]))
    if source_bgr is None or source_bgr.shape[:2] != observed.shape:
        raise RuntimeError("visual_proof_source_crop_missing_or_wrong_size")
    proof_dir.mkdir(parents=True, exist_ok=True)
    cv2.imwrite(str(proof_dir / "source_crop.png"), source_bgr)
    cv2.imwrite(str(proof_dir / "source_mask.png"), observed)
    group_samples = []
    for i, row in enumerate(prepared_by_profile[profile_id], 1):
        evidence = row["sample"]
        crop = cv2.imread(str(evidence["crop_path"]))
        if crop is None:
            continue
        path = proof_dir / f"group_sample_{i:02d}.png"
        cv2.imwrite(str(path), crop)
        group_samples.append({"text": evidence["text"], "event_id": evidence.get("event_id"),
                              "source_frame": evidence["source_frame"], "image": str(path)})

    # Keep the actual source crop intact; add neutral margins only to the
    # comparison canvas. The mask is zero in those margins.
    px, py = _comparison_padding(observed)
    source_bgr = cv2.copyMakeBorder(source_bgr, py, py, px, px, cv2.BORDER_CONSTANT, value=(96,96,96))
    observed = cv2.copyMakeBorder(observed, py, py, px, px, cv2.BORDER_CONSTANT, value=0)
    sample = dict(sample)
    if sample.get("crop_bbox"):
        x1,y1,x2,y2 = sample["crop_bbox"]
        sample["crop_bbox"] = [x1-px,y1-py,x2+px,y2+py]

    rgb = cv2.cvtColor(source_bgr, cv2.COLOR_BGR2RGB)
    hint = sample.get("fill_rgb")
    if hint is None:
        raise ValueError("visual_proof_source_fill_hint_missing")
    distance = np.linalg.norm(rgb.astype(np.float32) - np.array(hint), axis=2)
    fill_pixels = rgb[(observed > 0) & (distance <= 48)]
    source_fill = [int(v) for v in np.median(fill_pixels, axis=0)] if len(fill_pixels) >= 12 else None
    if source_fill is None:
        raise ValueError("visual_proof_insufficient_source_fill_pixels")

    fonts: List[Dict[str, Any]] = []
    fills: List[Dict[str, Any]] = []
    masks: Dict[str, np.ndarray] = {}
    legacy_presets: List[Dict[str, Any]] = []
    bbox = mask_bbox(observed)

    def complete_preview(mask: np.ndarray) -> bool:
        return _complete_glyph(mask)

    for match in reference_matches:
        ref = match["reference"]
        ref_id = ref["reference_id"]
        layers = ref.get("text_layers") or [ref]
        # Color is independent of whether this preset's font is installed.
        for layer in layers:
            color = layer.get("fill_rgb")
            if not isinstance(color, (list, tuple)) or len(color) != 3:
                continue
            delta = math.dist(color, source_fill)
            fills.append({
                "reference_id": ref_id, "preset": ref["preset_name"],
                "reference_path": ref["path"], "layer": layer.get("textplus_node"),
                "rgb": list(color), "rgb_distance": round(delta, 2),
                "score": round(max(0.0, 1.0 - delta / math.sqrt(3 * 255**2)), 6),
            })
        result = next((row for row in match["profiles"] if row["style_profile_id"] == profile_id), None)
        if not result:
            continue
        shape = result["font_shape"]
        font_file = shape.get("font_path")
        layer_name = result.get("matching_text_layer")
        layer = next((row for row in layers if row.get("textplus_node") == layer_name), None)
        if not font_file or layer is None or not Path(font_file).is_file():
            continue
        if slant_policy:
            # Preset fonts must respect the same review group policy as local
            # candidates; their colors remain independent evidence.
            if bool(re.search(r"italic|oblique|slanted", str(layer.get("face") or ""), re.I)) != (slant_policy == "observed_italic"):
                continue
        rendered = render_mask(
            {"path": font_file, "index": int(shape.get("font_index") or 0),
             "reference_variable_weight": shape.get("reference_variable_weight"),
             "variable_axes": shape.get("variable_axes") or []},
            sample["text"], (observed.shape[1], observed.shape[0]),
            bbox[3]-bbox[1], bbox, stroke_width=0,
            max_render_font_size_px=options["max_render_font_size_px"],
            max_glyph_side_px=options["max_glyph_side_px"],
            max_glyph_pixels=options["max_glyph_pixels"],
        )
        if rendered is None or not complete_preview(rendered):
            continue
        metrics = mask_score(observed, rendered)
        # Split the EXISTING mask-score components rather than blending color
        # into a preset-wide rank. All metrics are source-height fitted.
        glyph_shape = (0.42 * metrics["iou"] + 0.25 * metrics["chamfer_similarity"]) / 0.67
        proportions = (0.18 * metrics["width_similarity"] + 0.10 * metrics["height_similarity"]) / 0.28
        render_key = "preset:" + ref_id
        fonts.append({
            "render_key": render_key, "origin": "library_preset",
            "reference_id": ref_id, "preset": ref["preset_name"],
            "reference_path": ref["path"], "layer": layer_name,
            "family": layer["family"], "face": layer["face"],
            "font_file": font_file, "font_index": int(shape.get("font_index") or 0),
            "reference_variable_weight": shape.get("reference_variable_weight"),
            "variable_axes": shape.get("variable_axes") or [],
            "group_visual_score": float(shape.get("score") or 0),
            "group_samples_scored": int(shape.get("samples_scored") or 0),
            "installed_on_windows": bool(shape.get("installed_on_windows")),
            "weight_class": _reference_style_weight(layer["face"]),
            "glyph_shape_score": round(glyph_shape, 6),
            "fitted_proportions_score": round(proportions, 6),
            "ink_density_proxy_score": metrics["density_similarity"],
            "legacy_glyph_score": metrics["score"],
            "glyph_metrics": metrics,
        })
        masks[render_key] = rendered
        if layer.get("fill_rgb") is not None:
            color = layer["fill_rgb"]
            similarity = max(0.0, 1.0 - math.dist(color, source_fill) / math.sqrt(3 * 255**2))
            legacy_presets.append({
                "reference_id": ref_id, "preset": ref["preset_name"],
                "glyph_score": metrics["score"], "fill_score": round(similarity, 6),
                "old_blended_partial_score": round(0.8 * metrics["score"] + 0.2 * similarity, 6),
            })

    # The regular font detector already searches the installed/local fonts.
    # Reuse its best faces as well; presets alone are not the candidate universe.
    for index, face in enumerate(generic_candidates):
        font_file = face.get("path")
        if not font_file or not Path(font_file).is_file():
            continue
        rendered = render_mask(
            face, sample["text"], (observed.shape[1], observed.shape[0]),
            bbox[3]-bbox[1], bbox, stroke_width=0,
            max_render_font_size_px=options["max_render_font_size_px"],
            max_glyph_side_px=options["max_glyph_side_px"],
            max_glyph_pixels=options["max_glyph_pixels"],
        )
        if rendered is None or not complete_preview(rendered):
            continue
        metrics = mask_score(observed, rendered)
        render_key = f"generic:{index}"
        fonts.append({
            "render_key": render_key, "origin": "installed_or_local_font_detector",
            "reference_id": None, "preset": None,
            "family": face["family"], "face": face["face"],
            "font_file": font_file, "font_index": int(face.get("index") or 0),
            "reference_variable_weight": face.get("reference_variable_weight"),
            "variable_axes": face.get("variable_axes") or [],
            "group_visual_score": float(face.get("visual_score") or 0),
            "group_samples_scored": int(face.get("samples_scored") or 0),
            "installed_on_windows": bool(face.get("installed_on_windows")),
            "weight_class": face.get("weight_class"),
            "glyph_shape_score": round((0.42 * metrics["iou"] +
                                          0.25 * metrics["chamfer_similarity"]) / 0.67, 6),
            "fitted_proportions_score": round((0.18 * metrics["width_similarity"] +
                                                0.10 * metrics["height_similarity"]) / 0.28, 6),
            "ink_density_proxy_score": metrics["density_similarity"],
            "legacy_glyph_score": metrics["score"],
            "glyph_metrics": metrics,
        })
        masks[render_key] = rendered

    if not fonts or not fills:
        raise ValueError("visual_proof_requires_renderable_font_and_explicit_fill")

    # Stable rankings, with distinct font family/face and RGB alternatives.
    glyph_ranked: List[Dict[str, Any]] = []
    seen_faces: set[Tuple[str, str]] = set()
    seen_glyphs: set[bytes] = set()
    for row in sorted(fonts, key=lambda x: (-x["group_visual_score"], -x["glyph_shape_score"], -x["fitted_proportions_score"],
                                            str(x["reference_id"] or ""), x["render_key"])):
        key = (normalized_token(row["family"]), normalized_token(row["face"]))
        # Different variable font labels may render identically when their
        # weight is not supported. Identical pixels are not distinct Top 3.
        image_hash = hashlib.sha256(masks[row["render_key"]].tobytes()).digest()
        if key not in seen_faces and image_hash not in seen_glyphs:
            glyph_ranked.append(row)
            seen_faces.add(key)
            seen_glyphs.add(image_hash)
    color_ranked: List[Dict[str, Any]] = []
    seen_colors: set[Tuple[int, int, int]] = set()
    for row in sorted(fills, key=lambda x: (-x["score"], x["reference_id"], str(x["layer"]))):
        key = tuple(int(v) for v in row["rgb"])
        if key not in seen_colors:
            color_ranked.append(row)
            seen_colors.add(key)
    proportions_ranked = sorted(glyph_ranked, key=lambda x: (
        -x["fitted_proportions_score"], str(x.get("reference_id") or ""), x["render_key"]))
    density_ranked = sorted(glyph_ranked, key=lambda x: (
        -x["ink_density_proxy_score"], str(x.get("reference_id") or ""), x["render_key"]))
    legacy_presets.sort(key=lambda x: (-x["old_blended_partial_score"], x["reference_id"]))

    # Keep real preset colors AND one source-measured color adjustment. A color
    # measured from the video is not misrepresented as an existing preset fill.
    source_color_option = {
        "reference_id": None, "preset": None, "reference_path": None, "layer": None,
        "rgb": source_fill, "rgb_distance": 0.0, "score": 1.0,
        "origin": "source_measured_fill_adjustment",
        "base_preset": color_ranked[0]["preset"],
    }
    # Choose color independently of the imperfect glyph mask. The source
    # pixels are the strongest evidence for fill; library colors remain in
    # property_rankings as alternative references, not competing glyph scores.
    fill_options = [source_color_option]

    # Compare the complete rendered font+fill image against the source's
    # measured foreground pixels. Use a shared neutral background so baked-in
    # video background pixels are not mistaken for font/color differences.
    background = 96
    source_foreground = np.full_like(source_bgr, background)
    source_foreground[observed > 0] = source_bgr[observed > 0]
    scored: List[Tuple[float, Dict[str, Any], np.ndarray]] = []
    for font in glyph_ranked:
        glyph_alpha = masks[font["render_key"]].astype(np.float32) / 255.0
        glyph_coverage = glyph_alpha > 0
        union = (observed > 0) | glyph_coverage
        if not np.any(union):
            continue
        for fill in fill_options:
            fill_bgr = np.array(list(reversed(fill["rgb"])), dtype=np.float32)
            # Alpha compositing, rather than binary coloring, preserves the
            # font rasterizer's antialiased edge pixels in the final candidate.
            preview = np.clip(
                background * (1.0 - glyph_alpha[..., None])
                + fill_bgr * glyph_alpha[..., None], 0, 255
            ).astype(np.uint8)
            pixel_mae = float(np.abs(
                source_foreground.astype(np.int16) - preview.astype(np.int16)
            )[union].mean())
            similarity = max(0.0, 1.0 - pixel_mae / 255.0)
            combination = {
                "font_source": {k: font[k] for k in (
                    "origin", "reference_id", "preset", "family", "face", "font_file",
                    "font_index", "reference_variable_weight", "variable_axes", "weight_class", "installed_on_windows"
                )},
                "fill_source": {k: fill[k] for k in (
                    "reference_id", "preset", "layer", "rgb", "origin", "base_preset"
                ) if k in fill},
                "measured": {
                    "group_visual_score": font["group_visual_score"],
                    "group_samples_scored": font["group_samples_scored"],
                    "group_samples_total": len(prepared_by_profile[profile_id]),
                    "glyph_shape_score": font["glyph_shape_score"],
                    "fitted_proportions_score": font["fitted_proportions_score"],
                    "fill_color_score": fill["score"],
                    "rerender_foreground_pixel_mae_rgb": round(pixel_mae, 4),
                    "rerender_foreground_pixel_similarity": round(similarity, 6),
                },
                "status": "source_height_fitted_font_and_solid_fill_only",
                "actionable": False,
            }
            scored.append((similarity, combination, preview))

    # Top 3 distinct font faces by measured *combined* pixel similarity.
    # Do not allow near-identical color variants of one face to consume Top 3.
    scored.sort(key=lambda item: (
        -item[1]["measured"]["group_visual_score"], -item[0], -item[1]["measured"]["glyph_shape_score"],
        str(item[1]["font_source"]["reference_id"] or ""),
        tuple(item[1]["fill_source"]["rgb"]),
    ))
    combinations: List[Dict[str, Any]] = []
    panels = [("SOURCE - actual pixels", source_bgr)]
    seen_font_faces: set[Tuple[str, str]] = set()
    for _, combo, preview in scored:
        font = combo["font_source"]
        key = (normalized_token(font["family"]), normalized_token(font["face"]))
        if key in seen_font_faces:
            continue
        seen_font_faces.add(key)
        combinations.append(combo)
        fill_name = combo["fill_source"].get("preset") or "source RGB"
    effects_proof = _fit_one_frame_effects(source_bgr, observed, sample, combinations, proof_dir, max_successful=3)
    primary = [c for c in combinations if (c.get("effects_proof") or {}).get("render_recipe_px")]
    for c in primary:
        c["candidate_role"] = "visual_top3"
    extras = []
    if len(primary) == 3 and (dominant_families or optional_uncertain) and (optional_uncertain or primary[0]["measured"]["group_visual_score"] - primary[-1]["measured"]["group_visual_score"] <= .06):
        floor = primary[-1]["measured"]["group_visual_score"] - .08
        remaining = [c for c in combinations if c not in primary and c["measured"]["group_visual_score"] >= floor]
        family = lambda c: normalized_token(c["font_source"]["family"])
        primary_families = {family(c) for c in primary}
        dominant = next((c for name in dominant_families for c in remaining if family(c) == name and name not in primary_families), None)
        diverse = next((c for c in remaining if family(c) not in primary_families and (dominant is None or family(c) != family(dominant))), None)
        for c in (dominant, diverse):
            if c is None:
                continue
            extra_dir = proof_dir / ("context_" + str(len(extras)+1))
            extra_dir.mkdir(exist_ok=True)
            _fit_one_frame_effects(source_bgr, observed, sample, [c], extra_dir, max_successful=1)
            if (c.get("effects_proof") or {}).get("render_recipe_px"):
                c["candidate_role"] = "contextual_alternative"
                extras.append(c)
    combinations = primary + extras
    for i, combo in enumerate(combinations, 1):
        preview = next(p for _, c, p in scored if c is combo)
        panels.append((f"COMBO #{i}: {combo['font_source']['family']} / {combo['font_source']['face']}", preview))
    edge_evidence = _source_edge_effect_evidence(source_bgr, observed, proof_dir)
    ranked_effects = _rank_one_frame_effects(source_bgr, observed, proof_dir, edge_evidence)
    # Ranking the effect separately cannot erase proven font+fill candidate identities.
    # Restore the *source* diagnostic (the trials also write to that filename).
    edge_evidence = _source_edge_effect_evidence(source_bgr, observed, proof_dir)
    combined_panels = [("SOURCE - actual pixels", source_bgr)]
    best_effect = ranked_effects.get("selected_effect_trial")
    opacity_glyph = None
    opacity_fill = None
    for combination in combinations:
        # Inpaint-based trials provide size evidence only, not final effect values.
        plate_trial = combination.get("effects_proof") or {}
        recipe = plate_trial.pop("render_recipe_px", None)
        if recipe is not None:
            plate_trial["diagnostic_unselected_trial_px"] = recipe
        if not recipe or best_effect is None:
            combination["integrated_status"] = "font_or_effect_render_unavailable"
            continue
        font = combination["font_source"]
        face = {"path": font["font_file"], "index": int(font.get("font_index") or 0),
                "reference_variable_weight": font.get("reference_variable_weight"),
                "variable_axes": font.get("variable_axes") or []}
        glyph = _render_absolute_font_mask(
            face, sample["text"], (observed.shape[1], observed.shape[0]), bbox,
            int(recipe["font_size_pillow_px"]),
        )
        if glyph is None:
            combination["integrated_status"] = "absolute_font_render_failed"
            continue
        # Use the measured fill and the previous size hypothesis, but keep
        # opacity opaque until it can be tested against a dedicated source.
        selected = {
            "font_family": font["family"], "font_face": font["face"],
            "font_file": font["font_file"],
            "font_index": face["index"],
            "font_variable_weight": face.get("reference_variable_weight"),
            "font_size_pillow_px": recipe["font_size_pillow_px"],
            "fill_rgb": combination["fill_source"]["rgb"],
            "fill_opacity_trial": 1.0,
            "outline_width_px_trial": best_effect["outline_width_px_trial"],
            "shadow_offset_xy_px_trial": best_effect["shadow_offset_xy_px_trial"],
            "shadow_opacity_trial": ranked_effects["shadow_opacity_trial"],
            "shadow_blur_sigma_px_trial": ranked_effects["shadow_blur_sigma_px_trial"],
            "render_target": "pillow_preview_not_resolve_units",
        }
        selected["fill_opacity_status"] = "opaque_default_real_source_not_verified"
        if opacity_glyph is None:
            opacity_glyph = glyph
            opacity_fill = selected["fill_rgb"]
        neutral = np.full_like(source_bgr, 180)
        preview = _render_effect_trial(
            glyph, neutral, selected["fill_rgb"], 1.0,
            selected["outline_width_px_trial"], tuple(selected["shadow_offset_xy_px_trial"]),
        )
        combination["integrated_status"] = "rendered_provisional_complete_candidate"
        combination["selected_recipe_px"] = selected
        combination["candidate_selection_status"] = "awaiting_human_template_choice"
        combination["effect_alternatives"] = ranked_effects["top_three"]
        combination["effect_presence_gate"] = ranked_effects["effect_presence_gate"]
        combination["independent_property_scores"] = {
            "font_shape": combination["measured"]["glyph_shape_score"],
            "font_proportions_fitted": combination["measured"]["fitted_proportions_score"],
            "fill_color": combination["measured"]["fill_color_score"],
            "font_fill_pixel_similarity": combination["measured"]["rerender_foreground_pixel_similarity"],
            "absolute_size_mask_fit": combination["effects_proof"]["property_scores"]["absolute_size_mask_similarity"],
            "effect_edge_distance": best_effect["edge_distance_lower_is_better"],
            "opacity": None,
            "animation": None,
        }
        combined_panels.append((f"COMBINED: {font['family']} / {selected['font_size_pillow_px']}px", preview))
    combinations = [c for c in combinations if c.get("integrated_status") == "rendered_provisional_complete_candidate"]
    if len(combined_panels) > 1:
        rendered_panels = []
        for caption, picture in combined_panels:
            bar = np.full((28, picture.shape[1], 3), 30, np.uint8)
            cv2.putText(bar, caption[:60], (8, 19), cv2.FONT_HERSHEY_SIMPLEX,
                        0.5, (240, 240, 240), 1, cv2.LINE_AA)
            rendered_panels.append(np.vstack([bar, picture]))
        cv2.imwrite(str(proof_dir / "one_frame_integrated_comparison.png"), np.vstack(rendered_panels))
    # Validate the estimator on known synthetic composites without pretending
    # that a moving baked-in caption provides its underlying clean background.
    opacity_calibration = (
        _opacity_known_plate_calibration(opacity_glyph, opacity_fill, proof_dir)
        if opacity_glyph is not None else {"status": "skipped_no_renderable_font"}
    )
    # One shared source observation per style group; the font/fill Top 3 stays unchanged.
    for combination in combinations:
        if combination.get("effects_proof"):
            combination["effects_proof"]["source_edge_presence"] = {
                "shadow": edge_evidence.get("shadow_presence"),
                "outline": edge_evidence.get("outline_presence"),
            }
    pictures = []
    for caption, picture in panels:
        strip = np.full((28, picture.shape[1], 3), 30, np.uint8)
        cv2.putText(strip, caption[:60], (8, 19), cv2.FONT_HERSHEY_SIMPLEX,
                    0.5, (240, 240, 240), 1, cv2.LINE_AA)
        pictures.append(np.vstack([strip, picture]))
    cv2.imwrite(str(proof_dir / "one_frame_comparison.png"), np.vstack(pictures))
    combinations = [c for c in combinations if c.get("integrated_status") == "rendered_provisional_complete_candidate"]
    summary = {
        "profile_id": profile_id, "source_event_id": sample.get("event_id"),
        "group_samples": group_samples,
        "comparison_padding_xy_px": [px, py],
        "source_frame": sample["source_frame"], "source_text": sample["text"],
        "source_crop": str(proof_dir / "source_crop.png"),
        "source_mask": str(proof_dir / "source_mask.png"),
        "comparison_image": str(proof_dir / "one_frame_comparison.png"),
        "effects_proof": effects_proof,
        "opacity_calibration": opacity_calibration,
        "ranked_full_caption_effects": ranked_effects,
        "integrated_comparison_image": str(proof_dir / "one_frame_integrated_comparison.png")
        if len(combined_panels) > 1 else None,
        "source_edge_effect_evidence": edge_evidence,
        "source_fill_rgb_measured": source_fill,
        "property_status": {
            "glyph_shape": "source_mask_compared_with_pillow_glyphs",
            "font_geometry": "source_height_fitted_width_height_only_not_absolute_size",
            "font_weight": "ink_density_proxy_only_face_weight_not_verified",
            "fill_color": "source_pixel_rgb_measured_independently_of_font",
            "effects": "outline_shadow_applied_only_if_source_supported_and_better_than_no_effect",
            "opacity": "known_plate_synthetic_calibration_only_real_source_unresolved",
            "animation": "preset_metadata_only_no_source_motion_comparison",
        },
        "property_rankings": {
            "glyph_shape": glyph_ranked[:5],
            "fitted_proportions": proportions_ranked[:5],
            "ink_density_proxy_not_verified_weight": density_ranked[:5],
            "fill_color": color_ranked[:5],
        },
        "top_three_combinations": combinations,
        "template_choice_status": "awaiting_human_choice_of_one_top_three_candidate",
        "template_selected_candidate": None,
        "combined_candidate_count": sum(
            row.get("integrated_status") == "rendered_provisional_complete_candidate"
            for row in combinations
        ),
        "combinations_rerendered_and_scored": len(scored),
        "rescore_method": "mean_absolute_rgb_error_on_union_of_source_and_candidate_foreground_masks; neutral_background_96; pillow_antialiasing; source_height_fitted",
        "legacy_preset_ranking_for_comparison": legacy_presets[:3],
        "unscored": ["position", "font_weight_identity", "true_opacity_without_clean_plate",
                     "true_outline_without_clean_plate", "true_shadow_without_clean_plate",
                     "multi_layer_compositing", "animation"],
        "ranking": "rank_by_multi_sample_group_glyph_score_then_representative_foreground_similarity_then_top_3_rendered_distinct_faces",
        "render_mode": "pillow_single_text_layer_fitted_to_source_height_with_antialiased_solid_fill",
        "note": "One invocation combines font, fill, size and independently gated shadow/outline. "
                "Each candidate has exactly one selected_recipe_px; other measured trials are diagnostic. "
                "No effect is added when presence evidence or improvement is insufficient. "
                "Fill opacity remains 1.0 for unknown source backgrounds; synthetic known-plate "
                "calibration does not validate real opacity. Animations are metadata only. "
                "Rendering is Pillow/OpenCV, not Resolve.",
        "candidate_font_face_count": len(glyph_ranked),
        "candidate_fill_color_count": len(color_ranked),
        "actionable": False,
    }
    write_json(proof_dir / "one_frame_scores.json", summary)
    return summary


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Rank real font files against caption pixels and emit Resolve probe candidates."
    )
    parser.add_argument("--video", required=True)
    parser.add_argument("--caption-style", required=True)
    parser.add_argument("--compiler-report", type=Path, help="Use final editable visual identities for F09 font evidence")
    parser.add_argument("--review-fcpxml", type=Path, help="Exact FCPXML of the compiler report")
    parser.add_argument("--output", required=True)
    parser.add_argument("--reference-preset", type=Path, action="append", default=[],
                        help="Optional Fusion Text+ .setting/.comp or single Basic Title .fcpxml reference. Never auto-promote.")
    parser.add_argument("--reference-library", type=Path,
                        help="Local directory of downloaded .zip/.drfx and .setting/.comp presets (read-only).")
    parser.add_argument("--visual-proof-profile", default="",
                        help="Optional profile id: compare source properties and preview three font+fill combinations.")
    parser.add_argument("--visual-proof-all", action="store_true",
                        help="Run the integrated Top 3 visual proof for every prepared caption style group.")
    parser.add_argument("--visual-proof-dir", type=Path,
                        help="Output directory for an isolated one-frame proof; default beside --output.")
    parser.add_argument("--debug-dir", default="")
    parser.add_argument("--font-dir", action="append", default=[])
    parser.add_argument("--samples-per-profile", type=int, default=5)
    parser.add_argument("--min-event-confidence", type=float, default=0.48)
    parser.add_argument("--min-text-chars", type=int, default=3)
    parser.add_argument("--max-text-chars", type=int, default=14)
    parser.add_argument("--max-font-files", type=int, default=2500)
    parser.add_argument("--max-font-faces", type=int, default=3000)
    parser.add_argument("--coarse-samples", type=int, default=2)
    parser.add_argument("--coarse-top-k", type=int, default=45)
    parser.add_argument("--top-k", type=int, default=12)
    parser.add_argument("--resolve-probe-limit", type=int, default=24)
    parser.add_argument("--crop-padding-ratio", type=float, default=0.14)
    parser.add_argument("--color-distance", type=float, default=72.0)
    parser.add_argument(
        "--max-render-font-size-px",
        type=int,
        default=512,
        help="Hard safety cap for candidate font rasterisation. Default: 512.",
    )
    parser.add_argument(
        "--max-glyph-side-px",
        type=int,
        default=8192,
        help="Reject candidate glyph metrics exceeding this side length. Default: 8192.",
    )
    parser.add_argument(
        "--max-glyph-pixels",
        type=int,
        default=16000000,
        help="Reject candidate glyph masks exceeding this pixel count. Default: 16000000.",
    )
    args = parser.parse_args()
    if args.visual_proof_all and args.visual_proof_profile:
        parser.error("--visual-proof-all and --visual-proof-profile cannot be combined")
    reference_presets = parse_reference_presets(args.reference_preset) if args.reference_preset else []
    library_skipped: List[str] = []
    if args.reference_library:
        library_references, library_skipped = parse_reference_library(args.reference_library)
        known = {ref["sha256"] for ref in reference_presets}
        for ref in library_references:
            if ref["sha256"] not in known:
                reference_presets.append(ref)
                known.add(ref["sha256"])

    started = time.time()
    video_path = Path(args.video)
    style_path = Path(args.caption_style)
    output_path = Path(args.output)
    debug_dir = Path(args.debug_dir) if args.debug_dir else output_path.parent / "debug_caption_font"

    if not video_path.is_file():
        raise FileNotFoundError(video_path)
    if not style_path.is_file():
        raise FileNotFoundError(style_path)

    style_report = load_json(style_path)
    ownership_evidence = {"basis": "upstream_style_events_no_final_compiler_authority"}
    grouping = {}
    if bool(args.compiler_report) != bool(args.review_fcpxml):
        parser.error("--compiler-report and --review-fcpxml must be supplied together")
    if args.compiler_report:
        original_style = style_report
        style_report, ownership_evidence = restrict_to_compiled_caption_evidence(
            style_report, style_path, args.compiler_report, args.review_fcpxml)
    if args.compiler_report:
        slant = {}
        thickness = measure_group_glyph_thickness(style_report, video_path, slant)
        style_report, grouping = refine_compiled_style_groups(original_style, style_report, thickness, slant)
        if grouping:
            grouping["caption_style_sha256"] = hashlib.sha256(style_path.read_bytes()).hexdigest()
            grouping["fcpxml_sha256"] = ownership_evidence["fcpxml_sha256"]
            grouping["title_evidence"] = ownership_evidence.pop("title_evidence")

    video_info = style_report.get("video_info") or {}
    fps = float(video_info.get("fps") or 0.0)
    width = int(video_info.get("width") or 0)
    height = int(video_info.get("height") or 0)
    if fps <= 0 or width <= 0 or height <= 0:
        raise RuntimeError("caption-style video_info is incomplete")

    font_dirs = [Path(value) for value in args.font_dir if str(value).strip()]
    if not font_dirs:
        font_dirs = [
            Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts",
            Path(os.environ.get("LOCALAPPDATA", "")) / "Microsoft" / "Windows" / "Fonts",
            Path(os.environ.get("USERPROFILE", "")) / "Downloads",
        ]

    font_files, warnings = enumerate_font_files(font_dirs, args.max_font_files)
    faces: List[Dict[str, Any]] = []
    seen_font_contents: set[bytes] = set()
    duplicate_font_files = 0
    for path in font_files:
        try:
            fingerprint = hashlib.sha256(path.read_bytes()).digest()
        except OSError:
            continue
        if fingerprint in seen_font_contents:
            duplicate_font_files += 1
            continue
        seen_font_contents.add(fingerprint)
        faces.extend(font_faces_from_path(path))
        if args.max_font_faces > 0 and len(faces) >= args.max_font_faces:
            faces = faces[:args.max_font_faces]
            warnings.append(f"font_face_limit_reached:{args.max_font_faces}")
            break
    if duplicate_font_files:
        warnings.append(f"duplicate_font_files_skipped:{duplicate_font_files}")
    if not faces:
        raise RuntimeError("No readable TTF/OTF/TTC font faces were found")
    samples_by_profile = select_samples(
        style_report,
        min_confidence=args.min_event_confidence,
        min_chars=1 if args.compiler_report else max(1, args.min_text_chars),
        max_chars=max(args.min_text_chars, args.max_text_chars),
    )
    if not samples_by_profile:
        raise RuntimeError("No reliable caption samples were found in caption_style_events")

    cap = cv2.VideoCapture(str(video_path))
    if not cap.isOpened():
        raise RuntimeError(f"Could not open video: {video_path}")

    debug_dir.mkdir(parents=True, exist_ok=True)
    prepared_by_profile: Dict[str, List[Dict[str, Any]]] = {}
    sample_failures: List[str] = []
    for profile, samples in samples_by_profile.items():
        prepared = []
        profile_dir = debug_dir / profile
        profile_dir.mkdir(parents=True, exist_ok=True)
        for index, sample in enumerate(samples, start=1):
            source_frame = int(round(float(sample["timestamp"]) * fps))
            frame = read_frame(cap, source_frame)
            if frame is None:
                sample_failures.append(f"{profile}:{sample.get('event_id')}:frame_read_failed")
                continue
            crop, crop_bbox = crop_with_padding(frame, sample["bbox"], args.crop_padding_ratio)
            mask = observed_text_mask(crop, sample, args.color_distance)
            # The padded crop gives the renderer room to draw, but the font
            # matcher must never score clothing, faces or UI outside the actual
            # OCR glyph box. Such pixels can make unrelated fonts rank higher.
            x1, y1, x2, y2 = sample["bbox"]
            cx1, cy1 = crop_bbox[:2]
            left = max(0, x1 - cx1 - 2)
            top = max(0, y1 - cy1 - 2)
            right = min(mask.shape[1], x2 - cx1 + 2)
            bottom = min(mask.shape[0], y2 - cy1 + 2)
            mask[:top, :] = 0
            mask[bottom:, :] = 0
            mask[:, :left] = 0
            mask[:, right:] = 0
            if np.count_nonzero(mask) < 8:
                sample_failures.append(f"{profile}:{sample.get('event_id')}:text_mask_empty")
                continue
            if not source_mask_usable(mask, sample["bbox"]):
                sample_failures.append(f"{profile}:{sample.get('event_id')}:text_mask_not_glyph")
                continue
            crop_path = profile_dir / f"sample_{index:02d}_{source_frame:06d}_crop.jpg"
            mask_path = profile_dir / f"sample_{index:02d}_{source_frame:06d}_mask.png"
            cv2.imwrite(str(crop_path), crop)
            cv2.imwrite(str(mask_path), mask)
            prepared.append({
                "sample": {
                    **sample,
                    "source_frame": source_frame,
                    "crop_bbox": crop_bbox,
                    "crop_path": str(crop_path),
                    "mask_path": str(mask_path),
                },
                "mask": mask,
            })
            # Retry another real source event only when the current sample is
            # unusable. Keep the requested number of valid samples unchanged.
            if len(prepared) >= max(1, args.samples_per_profile):
                break
        if prepared:
            prepared_by_profile[profile] = prepared
    cap.release()

    if not prepared_by_profile:
        raise RuntimeError("All caption sample masks failed")

    options = {
        "coarse_samples": args.coarse_samples,
        "coarse_top_k": args.coarse_top_k,
        "top_k": args.top_k,
        "max_render_font_size_px": args.max_render_font_size_px,
        "max_glyph_side_px": args.max_glyph_side_px,
        "max_glyph_pixels": args.max_glyph_pixels,
    }
    slant_policies = {row["style_id"]: row.get("slant_policy") for row in grouping.get("profiles", [])}
    tasks = []
    for profile, prepared in prepared_by_profile.items():
        policy = slant_policies.get(profile)
        pool = ([face for face in faces if bool(face["italic"]) == (policy == "observed_italic")]
                if policy else faces)
        if not pool:
            slant_policies[profile] = None
        tasks.append((profile, prepared, pool or faces, options))
    with ProcessPoolExecutor(max_workers=min(5, len(tasks))) as executor:
        profile_results = list(executor.map(score_profile, tasks))

    profiles_lookup = {
        str(row.get("style_id")): row
        for row in (style_report.get("caption_style_profiles") or style_report.get("style_profiles") or [])
        if isinstance(row, dict)
    }
    primary_style_id = str(
        (style_report.get("caption_style_resolved") or {}).get("primary_style_id")
        or ""
    )
    for result in profile_results:
        result["profile_role"] = (profiles_lookup.get(result["style_profile_id"]) or {}).get("role")
        result["is_primary_style"] = result["style_profile_id"] == primary_style_id

    consensus: Dict[Tuple[str, str], Dict[str, Any]] = {}
    for result in profile_results:
        for rank, candidate in enumerate(result["candidates"][:5], start=1):
            key = candidate_key(candidate)
            if not all(key):
                continue
            row = consensus.setdefault(key, {
                "family": candidate["family"],
                "face": candidate["face"],
                "installed_on_windows": bool(candidate.get("installed_on_windows")),
                "paths": [],
                "profile_votes": 0,
                "weighted_score_sum": 0.0,
                "profiles": [],
            })
            row["profile_votes"] += 1
            row["weighted_score_sum"] += float(candidate.get("visual_score") or 0.0) / rank
            row["profiles"].append(result["style_profile_id"])
            if candidate["path"] not in row["paths"]:
                row["paths"].append(candidate["path"])
    consensus_rows = list(consensus.values())
    for row in consensus_rows:
        row["consensus_score"] = round(
            row["weighted_score_sum"] / max(1, row["profile_votes"]),
            6,
        )
        del row["weighted_score_sum"]
    consensus_rows.sort(
        key=lambda row: (
            -int(row["installed_on_windows"]),
            -int(row["profile_votes"]),
            -float(row["consensus_score"]),
        )
    )

    resolve_candidates: List[Dict[str, Any]] = []
    seen = set()
    for result in profile_results:
        for candidate in result["candidates"]:
            if not candidate.get("installed_on_windows"):
                continue
            key = candidate_key(candidate)
            if key in seen:
                continue
            seen.add(key)
            resolve_candidates.append({
                "family": candidate["family"],
                "face": candidate["face"] or "Regular",
                "font_file": candidate["path"],
                "font_index": candidate["index"],
                "visual_score": candidate["visual_score"],
                "style_profile_ids": [result["style_profile_id"]],
                "source": "visual_font_detector",
            })
    resolve_candidates.sort(key=lambda row: float(row["visual_score"]), reverse=True)
    resolve_candidates = resolve_candidates[:max(1, args.resolve_probe_limit)]

    payload = {
        "success": True,
        "schema": "video_cloner_caption_font_candidates",
        "schema_version": "1.0",
        "analysis_version": VERSION,
        "inputs": {
            "video": str(video_path),
            "caption_style": str(style_path),
            "font_dirs": [str(path) for path in font_dirs],
        },
        "video_info": {
            "fps": fps,
            "width": width,
            "height": height,
        },
        "font_sample_ownership": ownership_evidence,
        "f09_style_grouping": grouping,
        "inventory": {
            "font_file_count": len(font_files),
            "font_face_count": len(faces),
            "installed_face_count": sum(1 for face in faces if face.get("installed_on_windows")),
            "downloaded_or_uninstalled_face_count": sum(1 for face in faces if not face.get("installed_on_windows")),
        },
        "render_safety": {
            "max_render_font_size_px": int(args.max_render_font_size_px),
            "max_glyph_side_px": int(args.max_glyph_side_px),
            "max_glyph_pixels": int(args.max_glyph_pixels),
            "coarse_faces_rejected_for_all_samples": sum(
                1
                for result in profile_results
                for candidate in result.get("candidates", [])
                if candidate.get("evaluation_error") == "all_sample_renders_rejected"
            ),
            "policy": "reject_pathological_font_face_and_continue",
        },
        "primary_style_id": primary_style_id or None,
        "profiles": profile_results,
        "global_consensus": consensus_rows[:20],
        "resolve_probe_candidates": resolve_candidates,
        "policy": {
            "visual_detection_is_not_resolve_verification": True,
            "downloaded_uninstalled_fonts_are_candidate_only": True,
            "resolve_probe_required_before_automatic_textplus_write": True,
            "font_weight_hint_is_not_treated_as_a_real_face_name": True,
        },
        "debug_dir": str(debug_dir),
        "sample_failures": sample_failures,
        "warnings": warnings,
        "runtime_seconds": round(time.time() - started, 3),
    }
    if reference_presets:
        payload["reference_preset_matches"] = compare_reference_presets(
            reference_presets, faces, prepared_by_profile, profile_results, options,
        )
        if args.visual_proof_profile:
            proof_dir = args.visual_proof_dir or output_path.parent / "f09_one_frame_proof"
            payload["one_frame_visual_proof"] = write_one_frame_visual_proof(
                payload["reference_preset_matches"], prepared_by_profile,
                args.visual_proof_profile, proof_dir, options,
                generic_candidates=next((row["candidates"] for row in profile_results
                                         if row["style_profile_id"] == args.visual_proof_profile), []),
                slant_policy=slant_policies.get(args.visual_proof_profile),
            )
        if args.visual_proof_all:
            proof_root = args.visual_proof_dir or output_path.parent / "f09_visual_proofs"
            by_profile = {}
            family_votes = defaultdict(int)
            for result in profile_results:
                if result["candidates"]:
                    family_votes[normalized_token(result["candidates"][0]["family"])] += int(profiles_lookup.get(result["style_profile_id"], {}).get("sample_count") or 1)
            dominant_families = sorted(family_votes, key=lambda f: (-family_votes[f], f))
            for profile_id in sorted(set(profiles_lookup) | set(prepared_by_profile)):
                if profile_id not in prepared_by_profile:
                    by_profile[profile_id] = {
                        "status": "unavailable", "reason": "source_mask_unavailable",
                        "top_three_combinations": [], "actionable": False,
                    }
                    continue
                try:
                    proof = write_one_frame_visual_proof(
                        payload["reference_preset_matches"], prepared_by_profile,
                        profile_id, proof_root / profile_id, options,
                        generic_candidates=next((row["candidates"] for row in profile_results
                                                 if row["style_profile_id"] == profile_id), []),
                        slant_policy=slant_policies.get(profile_id),
                        dominant_families=dominant_families,
                        optional_uncertain=bool(profiles_lookup.get(profile_id, {}).get("optional_uncertain")),
                    )
                    by_profile[profile_id] = {
                        "status": "generated" if proof.get("combined_candidate_count", 0) > 0 else "unavailable",
                        "source_event_id": proof.get("source_event_id"),
                        "source_frame": proof.get("source_frame"),
                        "source_text": proof.get("source_text"),
                        "group_samples": proof.get("group_samples", []),
                        "comparison_padding_xy_px": proof.get("comparison_padding_xy_px"),
                        "comparison_image": proof.get("integrated_comparison_image"),
                        "top_three_combinations": proof.get("top_three_combinations", []),
                        "template_selected_candidate": None,
                        "property_status": proof.get("property_status"),
                        "actionable": False,
                    }
                except (ValueError, RuntimeError, OSError) as exc:
                    by_profile[profile_id] = {
                        "status": "unavailable", "reason": str(exc),
                        "top_three_combinations": [], "actionable": False,
                    }
            payload["visual_proofs_by_profile"] = by_profile
        payload["inputs"]["reference_presets"] = [
            {"path": ref["path"], "sha256": ref["sha256"]} for ref in reference_presets
        ]
    elif args.visual_proof_profile or args.visual_proof_all:
        raise ValueError("visual_proof_requires_reference_library_or_preset")
    if args.reference_library:
        payload["inputs"]["reference_library"] = str(args.reference_library)
        payload["reference_library_skipped"] = library_skipped
    write_json(output_path, payload)
    print(json.dumps({
        "success": True,
        "output": str(output_path),
        "profiles": len(profile_results),
        "font_faces": len(faces),
        "resolve_probe_candidates": len(resolve_candidates),
        "primary_style_id": primary_style_id or None,
        "runtime_seconds": payload["runtime_seconds"],
    }, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
