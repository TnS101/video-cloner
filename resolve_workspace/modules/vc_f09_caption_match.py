"""Read-only F09 local-library Top 3 analysis via the existing Resolve queue bridge.

Use the existing font_candidates command without modifying the Resolve timeline.
"""
from __future__ import annotations

import json
import zipfile
import subprocess
import sys
from pathlib import Path
from typing import Any


TASK_ID = "F09_CAPTION_LIBRARY_TOP3_V1"
MODE = "f09_caption_library_top3"


def run(resolve: Any, context: dict[str, Any]) -> dict[str, Any]:
    command = context.get("command") or {}
    payload = command.get("payload") or {}
    run_id = context.get("run_id")
    if command.get("task") != TASK_ID or command.get("mode") != MODE or not run_id:
        return {"ok": False, "error": "f09_command_contract"}
    root = Path(__file__).resolve().parents[2]
    if Path(str(payload.get("repository_root") or "")).resolve() != root:
        return {"ok": False, "error": "repository_root_mismatch"}

    video_id = str(payload.get("video_id") or "").strip()
    if not video_id or video_id in (".", "..") or any(ch in video_id for ch in ("/", "\\")):
        return {"ok": False, "error": "invalid_video_id"}
    source = root / "input" / (video_id + ".mp4")
    library = root / "data" / "reference_library"
    if not source.is_file() or not library.is_dir():
        return {"ok": False, "error": "source_video_or_reference_library_missing"}

    # Resolve's Python environment may not have OpenCV. Use Video Cloner's
    # configured OCR interpreter and its canonical font_candidates command.
    if str(root) not in sys.path:
        sys.path.insert(0, str(root))
    from video_cloner.config import RuntimeConfig, build_run_context
    from video_cloner.contracts import InputSpec
    from video_cloner.analysis.pipeline import ANALYZER_BY_NAME, AnalysisOrchestrator

    config = RuntimeConfig.load(root)
    analysis = AnalysisOrchestrator(build_run_context(InputSpec.from_local(source), config))
    if analysis.context.video_id != video_id:
        return {"ok": False, "error": "video_identity_mismatch"}
    readiness = analysis.readiness("font_candidates")
    if not readiness["ready"]:
        return {"ok": False, "error": "missing_analysis_inputs", "missing": readiness["missing"]}
    argv = analysis._command(ANALYZER_BY_NAME["font_candidates"])
    if "--visual-proof-all" not in argv:
        return {"ok": False, "error": "local_reference_library_not_configured"}

    # Keep the existing canonical font_candidates and Editing DNA untouched.
    output = analysis.context.analysis_dir / f"{video_id}_f09_bridge_top3.json"
    argv[argv.index("--output") + 1] = str(output)
    if payload.get("compiler_report_path"):
        argv.extend(("--compiler-report", str(payload["compiler_report_path"]),
                     "--review-fcpxml", str(payload["fcpxml_path"])))
    result = subprocess.run(argv, cwd=str(root), capture_output=True, text=True)
    if result.returncode != 0:
        return {"ok": False, "error": "f09_detector_failed", "detail": result.stderr[-1500:]}
    if not output.is_file():
        return {"ok": False, "error": "f09_output_missing"}
    data = json.loads(output.read_text(encoding="utf-8"))
    profiles = data.get("visual_proofs_by_profile") or {}
    counts = {key: len(value.get("top_three_combinations") or []) for key, value in profiles.items()}

    # One Resolve invocation; a second deterministic local Python calculation
    # supplies isolated motion evidence without touching accepted static Top 3.
    # This is NOT an animation matcher and never auto-promotes presets.
    gate_output = analysis.context.analysis_dir / f"{video_id}_f09_motion_isolation.json"
    gate_argv = [
        argv[0], "-m", "video_cloner.analysis.caption_motion_isolation",
        "--video", str(source),
        "--caption-style", str(analysis.artifacts["caption_style"]),
        "--include-ocr-tracklets",
        "--output", str(gate_output),
    ]
    gate_result = subprocess.run(gate_argv, cwd=str(root), capture_output=True, text=True)
    gate_data = None
    motion_gate = {"status": "failed", "output_path": None,
                   "error": (gate_result.stderr or gate_result.stdout)[-1200:]}
    if gate_result.returncode == 0 and gate_output.is_file():
        try:
            gate_data = json.loads(gate_output.read_text(encoding="utf-8"))
            if gate_data.get("schema") == "vc_f09.caption_motion_isolation_batch.v1":
                motion_gate = {
                    "status": "evidence_only_not_preset_matching",
                    "output_path": str(gate_output),
                    "upstream_events": gate_data.get("total_upstream_detected"),
                    "supplemental_ocr_tracklets": gate_data.get("total_ocr_tracklet_supplemental"),
                    "total_events_considered": gate_data.get("total_events_considered"),
                    "total_events_gate_evaluated": gate_data.get("total_events_gate_evaluated"),
                    "independent_candidates": gate_data.get("total_independent_candidates"),
                    "decisions": gate_data.get("decision_counts"),
                }
            else:
                motion_gate["error"] = "unexpected_motion_gate_schema"
        except (OSError, ValueError) as exc:
            motion_gate["error"] = "invalid_motion_gate_output:" + type(exc).__name__

    # Separate animation candidate output; do not alter canonical static Top 3,
    # accepted R4 motion evidence, Editing DNA, or the Resolve timeline.
    animation_top3 = {"status": "error", "error": "animation_preset_library_unavailable"}
    try:
        module_dir = str(Path(__file__).resolve().parent)
        if module_dir not in sys.path:
            sys.path.insert(0, module_dir)
        from vc_f09_animation_top3_bridge import (
            discover_library, catalog_from_locations, build_animation_top3,
            write_animation_top3,
        )
        locations = discover_library(root, payload.get("animation_preset_library"))
        assets = catalog_from_locations(locations)
        history = payload.get("accepted_editor_selections")
        if history is not None and not isinstance(history, list):
            raise ValueError("accepted_editor_selections_must_be_list")
        candidate_doc = build_animation_top3(
            data, gate_data, assets,
            project_id=payload.get("project_id"),
            accepted_editor_selections=history,
        )
        candidate_path = analysis.context.analysis_dir / f"{video_id}_f09_animation_top3.json"
        write_animation_top3(candidate_path, candidate_doc)
        animation_top3 = {
            "status": "editor_choices_generated",
            "output_path": str(candidate_path),
            "library_sources": [str(location) for location in locations],
            "real_library_settings": len(assets),
            "top3_counts_by_group": {
                gid: len(group["top3_actual_local_preset_candidates"])
                for gid, group in candidate_doc["style_groups"].items()
            },
            "measured_candidates_by_group": {
                gid: group["measured_candidates_count"]
                for gid, group in candidate_doc["style_groups"].items()
            },
            "editing_dna_modified": False,
        }
    except (OSError, ValueError, KeyError, ImportError, zipfile.BadZipFile) as exc:
        # Missing native library is a real, surfaced error, not empty Top 3.
        # The accepted static F09 pass still reports its own independent status.
        animation_top3 = {"status": "error", "error": str(exc),
                          "editor_choices_generated": False}

    # Reuse the actual F09 comparison images and current candidate recipes.
    # No extra matcher run; a partial Top 3 can still be reviewed by the editor.
    try:
        from vc_f09_editor_review import build_editor_review
        editor_review = build_editor_review(root, video_id,
                                            Path(payload["fcpxml_path"]) if payload.get("fcpxml_path") else None)
    except (OSError, ValueError, KeyError, ImportError) as exc:
        editor_review = {"status": "error", "error": str(exc)}

    return {
        "editor_review": editor_review,
        "ok": bool(data.get("success")) and bool(profiles) and all(row.get("status") == "generated" for row in profiles.values()),
        "video_id": video_id,
        "output_path": str(output),
        "style_groups": len(profiles),
        "top3_counts_by_group": counts,
        "unavailable_groups": [key for key, row in profiles.items() if row.get("status") != "generated"],
        "motion_isolation": motion_gate,
        "animation_top3": animation_top3,
        "template_choice": "pending_human_selection",
        "resolve_modified": False,
    }
