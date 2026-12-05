#!/usr/bin/env python3
"""Read-only Fusion font inventory for Video Cloner font-candidate evidence.

Run from DaVinci Resolve > Workspace > Scripts > Utility. Never writes to a
project, timeline, composition, or Text+ tool. Writes only a JSON evidence file.
Fusion visibility is not source-font identification or Text+ write verification.
"""
from __future__ import annotations

import importlib.util
import json
import os
from datetime import datetime
from pathlib import Path


def project_root() -> Path:
    requested = os.environ.get("VC_PROJECT_ROOT", "").strip()
    options = [Path(requested)] if requested else []
    options.append(Path.home() / "Downloads" / "Projects" / "Video Cloner")
    for candidate in options:
        if (candidate / "resolve_workspace" / "resolve_probe_caption_font_candidates.py").is_file():
            return candidate
    raise FileNotFoundError("Set VC_PROJECT_ROOT to the Video Cloner project folder.")


def legacy_font_inventory_module(root: Path):
    # Reuse the existing font-manager integration; DO NOT call its main(),
    # which mutates a Text+ tool on the selected timeline.
    path = root / "resolve_workspace" / "resolve_probe_caption_font_candidates.py"
    spec = importlib.util.spec_from_file_location("vc_existing_font_inventory", str(path))
    if spec is None or spec.loader is None:
        raise RuntimeError("Cannot load existing font inventory helper")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def main() -> int:
    root = project_root()
    legacy = legacy_font_inventory_module(root)
    # Resolve injects a handle into Workspace -> Scripts in some installations.
    resolve_obj = globals().get("resolve") or globals().get("Resolve") or legacy.get_resolve()
    if resolve_obj is None:
        raise RuntimeError("Resolve API handle unavailable. Run inside Resolve Workspace > Scripts.")
    fusion_obj = globals().get("fusion") or globals().get("Fusion") or legacy.get_fusion(resolve_obj)
    if fusion_obj is None:
        raise RuntimeError("Fusion handle unavailable; no Text+ objects were accessed")

    inventory = legacy.font_manager_files(fusion_obj)
    # No compatibility or font-match conclusion is possible without an inventory.
    if not inventory.get("available") or not inventory.get("font_files"):
        raise RuntimeError("Fusion FontManager.GetFontList() unavailable or empty; no captions were changed")

    inventory_strings = inventory["font_files"]
    evidence = []
    for path in sorted((root / "data").glob("*/analysis/*_font_candidates.json")):
        try:
            payload = json.loads(path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError) as exc:
            evidence.append({"filename": path.name, "error": str(exc)})
            continue
        profiles = []
        for profile in payload.get("profiles") or []:
            selected = []
            seen = set()
            # Keep the source ordering, but avoid multiple copies of the same face.
            for candidate in profile.get("candidates") or []:
                family = str(candidate.get("family") or "").strip()
                face = str(candidate.get("face") or "Regular").strip()
                key = (legacy.normalize(family), legacy.normalize(face))
                if not family or key in seen:
                    continue
                seen.add(key)
                match = legacy.family_file_match({
                    "family": family,
                    "face": face,
                    "font_file": candidate.get("file_name") or candidate.get("path"),
                }, inventory_strings)
                selected.append({
                    "family": family,
                    "face": face,
                    "visual_score": candidate.get("visual_score"),
                    "detector_windows_installed": bool(candidate.get("installed_on_windows")),
                    "fusion_inventory_possible_match": bool(match["matched"]),
                    "matched_inventory_entries": match["matched_files"],
                    "textplus_write_verified": False,
                    "original_font_identified": False,
                })
                if len(selected) >= 8:
                    break
            profiles.append({
                "style_profile_id": profile.get("style_profile_id"),
                "primary": bool(profile.get("is_primary_style")),
                "detector_selection_status": profile.get("selection_status"),
                "font_identity": "UNKNOWN",
                "top_unique_candidates": selected,
            })
        evidence.append({
            "filename": path.name,
            "video_id": payload.get("video_info", {}).get("video_id") or path.name.split("_font_candidates")[0],
            "profile_count": len(profiles),
            "profiles": profiles,
        })

    report = {
        "schema": "vc_fusion_font_inventory_readonly_v1",
        "mode": "FUSION_FONT_MANAGER_INVENTORY_ONLY",
        "source_font_identity": "UNKNOWN",
        "fusion_font_manager": {
            "available": True,
            "entry_count": len(inventory_strings),
            "errors": inventory.get("errors") or [],
        },
        "reels": evidence,
        "limitations": [
            "Inventory entries are only potential availability matches, not Text+ API readback.",
            "A compatible font is not proof of the font in the source video.",
            "No timeline, Text+ parameter, Fusion comp, or project was modified.",
        ],
    }
    folder = root / ".agent" / "reports"
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / ("VC_FONT_INVENTORY_READONLY_" + datetime.now().strftime("%Y%m%d_%H%M%S") + ".json")
    target.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print("VC Font Inventory: read-only; no timeline/project changes")
    print("Fusion inventory entries:", len(inventory_strings))
    print("Candidate reels:", len(evidence))
    print("Output:", target)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
