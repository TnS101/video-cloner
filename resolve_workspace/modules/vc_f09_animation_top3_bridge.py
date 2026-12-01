"""F09 read-only animation Top 3 companion, using accepted D4 matcher unchanged.

No OCR, no Resolve writes, no Editing DNA mutation, no fabricated candidates.
Only a verified source-motion/text link authorizes measured group ranking.
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import zipfile
from pathlib import Path
from typing import Any

from vc_f09_animation_curve_probe import referenced_scalar_transform_curves
from vc_f09_follower_curve_probe import extract_follower
from vc_f09_position_curve_probe import referenced_transform_position_paths
from vc_f09_joint_curve_probe import assets_from_real_settings
from vc_f09_follower_curve_probe import build_report as follower_inventory
from vc_f09_unified_animation_matcher import rank_mechanism_fingerprint

SCHEMA = 'vc_f09.animation_top3_editor_choices.v1'


def _asset(path: str, data: bytes, origin: str) -> dict:
    if not (path.lower().endswith('.setting') and '..' not in Path(path.replace('\\', '/')).parts):
        raise ValueError('invalid_setting_path_in_catalog')
    text = data.decode('utf-8', 'replace')
    return {
        'name': Path(path).stem,
        'path': path.replace('\\', '/'),
        'sha256': hashlib.sha256(data).hexdigest(),
        'scalar': referenced_scalar_transform_curves(text),
        'position': referenced_transform_position_paths(text),
        'follower': extract_follower(text),
        'catalog_origin': origin,
    }


def _setting_path(path: Path) -> str:
    parts = path.parts
    # Installed Resolve Fusion template locations expose a real Edit/Titles path.
    for i in range(len(parts)-1):
        if parts[i].lower() == 'edit' and parts[i+1].lower() == 'titles':
            return '/'.join(parts[i:])
    return str(path.resolve()).replace('\\', '/')  # Real full path, never invented .drfx name.


def catalog_from_location(location: Path) -> list[dict]:
    """Read exact native preset bytes from .drfx, installed .setting, or D4 test ZIP.

    The nested D4 ZIP is supported only for read-only verification; product
    discovery searches actual installed presets or configured local library.
    """
    if not location.exists():
        raise ValueError('animation_preset_library_missing: ' + str(location))
    catalog: dict[str, dict] = {}

    def add(asset: dict) -> None:
        path = asset['path']
        old = catalog.get(path)
        if old is not None and old['sha256'] != asset['sha256']:
            raise ValueError('conflicting_setting_sha256_for_path: ' + path)
        catalog[path] = asset

    if location.is_file() and location.suffix.lower() == '.zip':
        # Existing accepted D4 input: NovaTitles.zip -> NovaTitles.drfx -> .setting
        parsed = assets_from_real_settings(location)
        follower_by_path = {a['path_in_drfx']: a for a in follower_inventory(location)['assets']}
        for asset in parsed:
            follower = follower_by_path.get(asset['path'])
            if follower is None or follower['setting_sha256'] != asset['sha256']:
                raise ValueError('D4_native_setting_catalog_SHA_mismatch')
            add(dict(asset, follower=follower['follower'], catalog_origin=str(location)))
    else:
        if location.is_file():
            candidates = [location]
        else:
            candidates = sorted(
                (p for p in location.rglob('*') if p.is_file() and p.suffix.lower() in ('.drfx', '.setting')),
                key=lambda p: str(p).lower(),
            )
        for item in candidates:
            if item.suffix.lower() == '.setting':
                add(_asset(_setting_path(item), item.read_bytes(), str(item)))
            elif item.suffix.lower() == '.drfx':
                if not zipfile.is_zipfile(item):
                    raise ValueError('invalid_native_drfx_archive: ' + str(item))
                with zipfile.ZipFile(item) as archive:
                    for name in sorted(n for n in archive.namelist() if n.lower().endswith('.setting')):
                        # Archive's actual member path, never a synthesized preset.
                        if name.startswith('/') or '..' in Path(name).parts:
                            raise ValueError('invalid_drfx_setting_member: ' + name)
                        add(_asset(name, archive.read(name), str(item)))
    if not catalog:
        raise ValueError('no_real_SHA_identified_animation_settings_in_library: ' + str(location))
    return [catalog[k] for k in sorted(catalog)]


def discover_library(repo: Path, configured: str | None = None) -> list[Path]:
    """Read existing library locations; never depend on earlier D4 Downloads proof."""
    if configured:
        if not isinstance(configured, str):
            raise ValueError('animation_preset_library_path_must_be_text')
        path = Path(configured).expanduser()
        return [(path if path.is_absolute() else repo / path).resolve()]
    options = [repo / 'data' / 'reference_library']
    appdata = os.environ.get('APPDATA')
    programdata = os.environ.get('PROGRAMDATA')
    if appdata:
        options.append(Path(appdata) / 'Blackmagic Design' / 'DaVinci Resolve' / 'Support'
                       / 'Fusion' / 'Templates' / 'Edit' / 'Titles')
    if programdata:
        options.append(Path(programdata) / 'Blackmagic Design' / 'DaVinci Resolve'
                       / 'Fusion' / 'Templates' / 'Edit' / 'Titles')
    available = [p for p in options if p.is_dir() and
                 (any(p.rglob('*.setting')) or any(p.rglob('*.drfx')))]
    if not available:
        raise ValueError('animation_native_library_not_found_in_configured_or_installed_paths')
    return available


def catalog_from_locations(locations: list[Path]) -> list[dict]:
    """Merge actual installed libraries; conflicting file identities are an error."""
    by_path: dict[str, dict] = {}
    for location in locations:
        for asset in catalog_from_location(location):
            path = asset['path']
            if path in by_path and by_path[path]['sha256'] != asset['sha256']:
                raise ValueError('ambiguous_installed_asset_versions_for_path: ' + path)
            by_path[path] = asset
    if not by_path:
        raise ValueError('no_real_native_animation_assets_across_libraries')
    return [by_path[k] for k in sorted(by_path)]


def _verified_compound_event(event: dict) -> list[dict] | None:
    """Require *both* independent motion and explicit source/text ownership."""
    if (event.get('decision') != 'independent_compound_motion_candidate'
            or event.get('safe_for_independent_preset_ranking') is not True
            or event.get('source_motion_association_verified') is not True):
        return None
    compound = (event.get('metrics') or {}).get('compound_motion') or {}
    if compound.get('status') != 'measured_compound_scale_rotation':
        return None
    curve = compound.get('curve') or []
    if len(curve) < 4:
        return None
    try:
        frames = [float(x['frame']) for x in curve]
        samples = [dict(frame=float(x['frame']), scale_relative=float(x['scale_relative']),
                        rotation_relative_degrees_image=float(x['rotation_relative_degrees_image']))
                   for x in curve]
    except (TypeError, KeyError, ValueError):
        return None
    from math import isfinite
    if frames != sorted(set(frames)) or not all(isfinite(v) for row in samples for v in row.values()):
        return None
    if not all(row['scale_relative'] > 0 for row in samples):
        return None
    return samples


def build_animation_top3(static_doc: dict, motion_doc: dict | None, assets: list[dict], *,
                         project_id: str | None = None,
                         accepted_editor_selections: list[dict] | None = None) -> dict:
    """Keep static profile identities; never modify the passed static/motion docs."""
    profiles = static_doc.get('visual_proofs_by_profile') or {}
    if not (static_doc.get('schema') == 'video_cloner_caption_font_candidates'
            and static_doc.get('success') is True and isinstance(profiles, dict) and profiles):
        raise ValueError('invalid_F09_static_profile_evidence')
    if motion_doc is not None and motion_doc.get('schema') != 'vc_f09.caption_motion_isolation_batch.v1':
        raise ValueError('invalid_F09_motion_evidence_schema')
    if len(assets) == 0:
        raise ValueError('real_native_animation_catalog_empty')
    events = (motion_doc or {}).get('events') or []
    grouping = static_doc.get('f09_style_grouping') or {}
    if grouping:
        # Same reviewed identity mapping, not the obsolete upstream profile ID.
        # Unassigned motion evidence stays in the source report; it cannot
        # authorize a different group's animation. No motion is re-detected.
        assignments = grouping['event_to_group']
        events = [{**e, 'style_profile_id': assignments[e['event_id']]}
                  for e in events if e.get('event_id') in assignments]
    if any(e.get('style_profile_id') not in profiles for e in events):
        raise ValueError('motion_event_outside_F09_static_style_profiles')
    groups = {}
    for style_id in sorted(profiles):
        group_events = [e for e in events if e.get('style_profile_id') == style_id]
        proven = [(e, curve) for e in group_events
                  if (curve := _verified_compound_event(e)) is not None]
        # Multiple unrelated events cannot be collapsed into a group-level recipe.
        if len(proven) == 1:
            e, samples = proven[0]
            fp = dict(source_id=e.get('event_id'), style_profile_id=style_id,
                      mechanism_family='transform_scale_rotation',
                      source_motion_association_verified=True,
                      independent_motion_verified=True,
                      evidence_valid=True, samples=samples)
        else:
            fp = dict(source_id=None, style_profile_id=style_id,
                      mechanism_family=None,
                      source_motion_association_verified=False,
                      evidence_valid=False)
        result = rank_mechanism_fingerprint(
            fp, asset_catalog=assets,
            prior_editor_selections=accepted_editor_selections, project_id=project_id)
        candidates = result['top3_actual_local_preset_candidates']
        if len(candidates) != min(3, len(assets)):
            raise ValueError('animation_top3_must_have_real_candidates_for_every_group')
        groups[style_id] = {
            'source_motion_evidence': 'verified_single_text_associated_compound' if len(proven) == 1
                else 'unknown_no_single_verified_source_text_motion',
            'matched_event_id': proven[0][0].get('event_id') if len(proven) == 1 else None,
            'mechanism_family': result['mechanism_family'],
            'candidate_scope': result['candidate_scope'],
            'measured_candidates_count': result['measured_candidates_count'],
            'fallback_candidates_count': result['fallback_candidates_count'],
            'top3_actual_local_preset_candidates': candidates,
            'production_ranking_authorized': False,
            'editor_choice_required': True,
        }
    return {'schema': SCHEMA, 'status': 'editor_candidates_not_auto_recipe',
            'style_groups': groups, 'total_actual_library_assets': len(assets),
            'static_F09_unchanged': True, 'motion_isolation_unchanged': True,
            'motion_evidence_status': (motion_doc or {}).get('status') or 'missing_or_failed_fallback_only',
            'no_empty_match_if_real_library_available': True,
            'no_automatic_Editing_DNA_selection': True,
            'history_is_preference_not_motion_similarity': True}


def write_animation_top3(path: Path, document: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(path.suffix + '.tmp')
    temp.write_text(json.dumps(document, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    temp.replace(path)
