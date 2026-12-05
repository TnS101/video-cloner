"""One existing Bridge job: Phase6 application followed by F09 static application."""
from pathlib import Path
import importlib.util
import json
import subprocess
import time
import xml.etree.ElementTree as ET
from fractions import Fraction


def _load(name, filename):
    spec = importlib.util.spec_from_file_location(name, Path(__file__).with_name(filename))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _compiled_format(contract):
    fmt = ET.parse(contract['fcpxml']).find('./resources/format')
    width, height = int(fmt.get('width')), int(fmt.get('height'))
    fps = int(contract['xml']['fps'])
    if min(width, height, fps) <= 0:
        raise ValueError('invalid_compiled_format')
    return width, height, fps


def _settings(obj):
    return {key: obj.GetSetting(key) for key in (
        'timelineFrameRate', 'timelinePlaybackFrameRate',
        'timelineResolutionWidth', 'timelineResolutionHeight')}


def _same_number(value, expected):
    try:
        return float(value) == expected
    except (TypeError, ValueError):
        return False


def _require_format(obj, width, height, fps):
    actual = _settings(obj)
    expected = {'timelineResolutionWidth': width, 'timelineResolutionHeight': height,
                'timelineFrameRate': fps}
    if any(not _same_number(actual[k], v) for k, v in expected.items()):
        raise RuntimeError(f'resolve_format_mismatch: expected {expected}, actual {actual}')
    return actual


def _create_project(resolve, name, width, height, fps, evidence):
    manager = resolve.GetProjectManager()
    current = manager.GetCurrentProject()
    if current is not None and current.IsRenderingInProgress():
        raise RuntimeError('existing_project_render_in_progress')
    # Never load/reconfigure an existing project under this generated name.
    project = manager.CreateProject(name)
    if project is None or project.GetName() != name:
        raise RuntimeError(f'create_project_failed:{name}')
    evidence['created'] = True
    current = manager.GetCurrentProject()
    if current is None or current.GetName() != name:
        project = manager.LoadProject(name)
        if project is None or project.GetName() != name:
            raise RuntimeError('new_project_activation_failed')
    # Set timebase before the first media import/timeline creation (Resolve locks it later).
    for key, value in (('timelineFrameRate', fps), ('timelinePlaybackFrameRate', fps),
                       ('timelineResolutionWidth', width), ('timelineResolutionHeight', height)):
        if not _same_number(project.GetSetting(key), value):
            if project.SetSetting(key, str(value)) is not True:
                raise RuntimeError(f'project_setting_failed:{key}:{value}')
    evidence['actual'] = _require_format(project, width, height, fps)
    if not _same_number(evidence['actual']['timelinePlaybackFrameRate'], fps):
        raise RuntimeError('project_playback_fps_mismatch')
    if manager.SaveProject() is not True:
        raise RuntimeError('new_project_save_failed')
    evidence['ok'] = True


def _export_proof(resolve, command, applied, contract, evidence, *,
                  filename="final_static_proof.mp4", export_audio=True):
    root = Path(command['payload']['repository_root']).resolve()
    payload = command['phase6_command']['payload']
    width, height, fps = _compiled_format(contract)
    evidence['source_path'] = payload.get('proof_source_path')
    project = resolve.GetProjectManager().GetCurrentProject()
    if project is None or project.GetName() != payload['expected_project']:
        raise RuntimeError('proof_project_mismatch')
    evidence['project'] = project.GetName()
    if project.IsRenderingInProgress():
        raise RuntimeError('another_render_in_progress')
    name, uid = applied['derivative_timeline'], applied['derivative_unique_id']
    evidence.update(timeline=name, timeline_unique_id=uid)
    matches = []
    for index in range(1, project.GetTimelineCount() + 1):
        timeline = project.GetTimelineByIndex(index)
        if timeline is not None and timeline.GetName() == name and str(timeline.GetUniqueId()) == uid:
            matches.append(timeline)
    if not uid or len(matches) != 1:
        raise RuntimeError('proof_derivative_not_found')
    if project.SetCurrentTimeline(matches[0]) is not True:
        raise RuntimeError('proof_derivative_activation_failed')
    current = project.GetCurrentTimeline()
    if current is None or str(current.GetUniqueId()) != uid:
        raise RuntimeError('proof_current_timeline_mismatch')
    evidence['timeline_settings'] = _require_format(current, width, height, fps)
    folder = (root / command['report_path']).resolve().parent
    folder.relative_to(root)
    output = folder / filename
    evidence['path'] = str(output.relative_to(root))
    if output.exists():
        raise RuntimeError('proof_output_already_exists')
    if project.SetCurrentRenderMode(1) is not True:
        raise RuntimeError('proof_single_clip_mode_failed')
    if project.SetCurrentRenderFormatAndCodec('mp4', 'H264') is not True:
        raise RuntimeError('proof_mp4_h264_unavailable')
    settings = {'SelectAllFrames': True, 'TargetDir': str(folder),
                'CustomName': output.stem, 'FormatWidth': width, 'FormatHeight': height,
                'FrameRate': float(fps), 'ExportVideo': True, 'ExportAudio': export_audio}
    if export_audio:
        settings['AudioCodec'] = 'aac'
    evidence['requested_settings'] = settings
    if project.SetRenderSettings(settings) is not True:
        raise RuntimeError('proof_render_settings_failed')
    job = project.AddRenderJob()
    if not job:
        raise RuntimeError('proof_add_render_job_failed')
    evidence['render_job_id'] = str(job)
    # Start only our own job, never the full existing render queue.
    if project.StartRendering([job], False) is not True:
        raise RuntimeError('proof_start_render_failed')
    deadline = time.monotonic() + 3600
    idle_polls = 0
    while True:
        status = project.GetRenderJobStatus(job) or {}
        evidence['render_job_status'] = status
        state = str(status.get('JobStatus', '')).strip().lower()
        if state in ('complete', 'completed'):
            break
        if state in ('failed', 'cancelled', 'canceled'):
            raise RuntimeError(f'proof_render_{state}')
        idle_polls = 0 if project.IsRenderingInProgress() else idle_polls + 1
        if idle_polls >= 15 or time.monotonic() >= deadline:
            raise RuntimeError(f'proof_render_not_completed:{status}')
        time.sleep(1)
    if not output.is_file() or output.stat().st_size <= 0:
        raise RuntimeError('proof_mp4_missing')
    evidence['bytes'] = output.stat().st_size
    probe = payload.get('proof_ffprobe')
    if not probe:
        raise RuntimeError('proof_exported_but_ffprobe_unavailable')
    # File metadata, not Deliver settings, is the final authority on the MP4 canvas.
    raw = subprocess.run([probe, '-v', 'error', '-select_streams', 'v:0',
                          '-show_entries', 'stream=width,height,avg_frame_rate,nb_frames,duration,codec_name',
                          '-of', 'json', str(output)], capture_output=True, text=True, check=True, timeout=60)
    actual = json.loads(raw.stdout)['streams'][0]
    evidence['mp4_video'] = actual
    expected_frames = int(contract['xml']['duration_frames'])
    evidence['expected_frames'] = expected_frames
    if ((actual.get('width'), actual.get('height')) != (width, height)
            or Fraction(actual['avg_frame_rate']) != fps or actual.get('codec_name') != 'h264'):
        raise RuntimeError(f'proof_mp4_format_mismatch:{actual}')
    if actual.get('nb_frames') not in (None, '', 'N/A'):
        if int(actual['nb_frames']) != expected_frames:
            raise RuntimeError(f'proof_mp4_frame_count_mismatch:{actual["nb_frames"]}:{expected_frames}')
    elif abs(float(actual['duration']) * fps - expected_frames) > 1:
        raise RuntimeError('proof_mp4_duration_mismatch')
    evidence['ok'] = True


def _export_captions_only(resolve, command, applied, contract, evidence):
    """Render only F09-owned tracks on a disposable duplicate of the exact result."""
    manager = resolve.GetProjectManager()
    project = manager.GetCurrentProject()
    expected_project = command['phase6_command']['payload']['expected_project']
    if project is None or project.GetName() != expected_project:
        raise RuntimeError('caption_proof_project_mismatch')
    if project.IsRenderingInProgress():
        raise RuntimeError('another_render_in_progress')
    # The combined route arrives here directly after the full Deliver render.
    # Return to the established Edit-page context before modifying track state.
    evidence['page_before_isolation'] = resolve.GetCurrentPage()
    if evidence['page_before_isolation'] != 'edit':
        evidence['open_edit_result'] = resolve.OpenPage('edit')
        for _ in range(10):
            if resolve.GetCurrentPage() == 'edit':
                break
            time.sleep(0.2)
    evidence['page_for_isolation'] = resolve.GetCurrentPage()
    if evidence['page_for_isolation'] != 'edit':
        raise RuntimeError('caption_proof_edit_page_unavailable')
    name, uid = applied['derivative_timeline'], applied['derivative_unique_id']
    evidence.update(source_timeline=name, source_timeline_unique_id=uid)
    timelines = [project.GetTimelineByIndex(i) for i in range(1, project.GetTimelineCount() + 1)]
    matches = [t for t in timelines if t is not None and t.GetName() == name
               and str(t.GetUniqueId()) == uid]
    if not uid or len(matches) != 1:
        raise RuntimeError('caption_proof_derivative_not_found')
    source = matches[0]
    # F09 allocates ALL generated carriers on new video tracks immediately above
    # the source Phase6 track count. The Phase6 report is the actual live count.
    base_count = int(applied['phase6']['target']['snapshot']['video_track_count'])
    total = int(source.GetTrackCount('video'))
    expected = int(applied['applied'])
    if not (0 < base_count < total and expected > 0):
        raise RuntimeError('caption_proof_track_boundary_invalid')
    overlay_tracks = list(range(base_count + 1, total + 1))
    counts = {i: len(source.GetItemListInTrack('video', i) or []) for i in overlay_tracks}
    if sum(counts.values()) != expected or expected != int(applied['carrier_clips_inserted']):
        raise RuntimeError(f'caption_proof_carrier_count_mismatch:{counts}:{expected}')
    if any(source.GetIsTrackEnabled('video', i) is not True for i in overlay_tracks):
        raise RuntimeError('caption_proof_source_overlay_disabled')
    evidence.update(base_video_tracks=base_count, caption_tracks=overlay_tracks,
                    carrier_counts=counts, expected_caption_count=expected)
    if project.SetCurrentTimeline(source) is not True:
        raise RuntimeError('caption_proof_source_activation_failed')
    before_ids = {str(t.GetUniqueId()) for t in timelines if t is not None}
    duplicate_name = '_VC_CAPTIONS_ONLY_' + command['run_id'][-12:]
    if any(t is not None and t.GetName() == duplicate_name for t in timelines):
        raise RuntimeError('caption_proof_duplicate_name_collision')
    duplicate = source.DuplicateTimeline(duplicate_name)
    if duplicate is None:
        raise RuntimeError('caption_proof_duplicate_failed')
    dup_id = str(duplicate.GetUniqueId() or '')
    if not dup_id or dup_id in before_ids or duplicate.GetName() != duplicate_name:
        raise RuntimeError('caption_proof_duplicate_identity')
    evidence['temporary_timeline'] = duplicate_name
    evidence['temporary_timeline_unique_id'] = dup_id
    try:
        if project.SetCurrentTimeline(duplicate) is not True:
            raise RuntimeError('caption_proof_duplicate_activation_failed')
        # Reacquire the actual active copy, rather than relying on a handle
        # returned during the immediately preceding DuplicateTimeline call.
        for _ in range(10):
            active = project.GetCurrentTimeline()
            if active is not None and str(active.GetUniqueId()) == dup_id:
                break
            time.sleep(0.2)
        else:
            raise RuntimeError('caption_proof_active_duplicate_mismatch')
        if int(active.GetTrackCount('video')) != total:
            raise RuntimeError('caption_proof_duplicate_track_count')
        # Only mutate the run-owned copy. Keep disabled clips in place to preserve
        # leading/trailing empty intervals and the full timeline duration.
        evidence['track_disable_readback'] = []
        for kind, indices in (('video', range(1, base_count + 1)),
                              ('subtitle', range(1, int(active.GetTrackCount('subtitle') or 0) + 1))):
            for i in indices:
                before = active.GetIsTrackEnabled(kind, i)
                row = {'kind': kind, 'track': i, 'before': before, 'reads': []}
                evidence['track_disable_readback'].append(row)
                # Explicit boolean False or integer 0 only; None is not proof.
                if not (type(before) in (bool, int) and before == 0):
                    row['set_result'] = active.SetTrackEnable(kind, i, False)
                    if row['set_result'] is not True:
                        raise RuntimeError(f'caption_proof_disable_failed:{kind}:{i}')
                for _ in range(10):
                    observed = active.GetIsTrackEnabled(kind, i)
                    row['reads'].append(observed)
                    if type(observed) in (bool, int) and observed == 0:
                        break
                    time.sleep(0.2)
                else:
                    raise RuntimeError(f'caption_proof_disable_readback:{kind}:{i}:{observed!r}')
        # Recheck the whole isolation state immediately before exporting.
        for row in evidence['track_disable_readback']:
            observed = active.GetIsTrackEnabled(row['kind'], row['track'])
            row['final'] = observed
            if not (type(observed) in (bool, int) and observed == 0):
                raise RuntimeError(f'caption_proof_isolation_changed:{row["kind"]}:{row["track"]}')
        if any(active.GetIsTrackEnabled('video', i) is not True for i in overlay_tracks):
            raise RuntimeError('caption_proof_duplicate_overlay_disabled')
        if (int(duplicate.GetStartFrame()), int(duplicate.GetEndFrame())) != (int(source.GetStartFrame()), int(source.GetEndFrame())):
            raise RuntimeError('caption_proof_timeline_range_changed')
        isolated = dict(applied, derivative_timeline=duplicate_name, derivative_unique_id=dup_id)
        _export_proof(resolve, command, isolated, contract, evidence,
                      filename='captions_only_proof.mp4', export_audio=False)
    finally:
        # Do not switch/delete a timeline while its render is still active.
        if project.IsRenderingInProgress():
            evidence['cleanup'] = 'retained_render_in_progress'
        else:
            try:
                if project.SetCurrentTimeline(source) is not True:
                    raise RuntimeError('caption_proof_restore_failed')
                if project.GetMediaPool().DeleteTimelines([duplicate]) is not True:
                    raise RuntimeError('caption_proof_cleanup_failed')
                evidence['cleanup'] = 'temporary_timeline_deleted'
            except Exception as exc:
                evidence['cleanup_error'] = f'{type(exc).__name__}: {exc}'
    # Save the restored active timeline after removing the temporary copy.
    if evidence.get('cleanup') == 'temporary_timeline_deleted' and manager.SaveProject() is not True:
        evidence['cleanup_error'] = 'caption_proof_cleanup_save_failed'


def _caption_proof_result(resolve, command, applied, contract):
    evidence = {'ok': False, 'run_id': command['run_id']}
    try:
        _export_captions_only(resolve, command, applied, contract, evidence)
    except Exception as exc:
        evidence['ok'] = False
        evidence['error'] = f'{type(exc).__name__}: {exc}'
    return evidence


def _proof_only(resolve, command, context):
    root = Path(command['payload']['repository_root']).resolve()
    prior_path = (root / command['prior_report_path']).resolve()
    prior_path.relative_to(root)
    prior = json.loads(prior_path.read_text(encoding='utf-8-sig'))
    if (prior.get('run_id') != command['prior_run_id'] or prior.get('ok') is not True
            or prior.get('static_only') is not True or prior.get('proof_export', {}).get('ok') is not True
            or prior['proof_export'].get('timeline_unique_id') != prior.get('derivative_unique_id')):
        raise ValueError('caption_proof_prior_result_invalid')
    payload = command['phase6_command']['payload']
    phase6 = _load('vc_caption_proof_phase6', 'video_cloner_phase6_textplus_application.py')
    contract = phase6.load_phase5_contract(root, Path(payload['manifest_path']))
    for key in ('artifact_set_sha256', 'textplus_fingerprint', 'fcpxml_sha256', 'report_sha256'):
        if contract[key] != payload[key]:
            raise ValueError(f'caption_proof_prior_input_changed:{key}')
    if prior['proof_export']['project'] != payload['expected_project']:
        raise ValueError('caption_proof_prior_project_mismatch')
    manager = resolve.GetProjectManager()
    current = manager.GetCurrentProject()
    if current is not None and current.IsRenderingInProgress():
        raise RuntimeError('another_render_in_progress')
    if current is None or current.GetName() != payload['expected_project']:
        current = manager.LoadProject(payload['expected_project'])
    if current is None or current.GetName() != payload['expected_project']:
        raise RuntimeError('caption_proof_load_project_failed')
    proof = _caption_proof_result(resolve, command, prior, contract)
    return {'ok': proof['ok'], 'prior_run_id': prior['run_id'],
            'prior_report_path': command['prior_report_path'],
            'derivative_timeline': prior['derivative_timeline'],
            'derivative_unique_id': prior['derivative_unique_id'],
            'captions_only_export': proof}


def _queue_caption_proof(prior_run_id):
    """One-off proof of an existing completed result, without reapplying F09."""
    from datetime import datetime, timezone
    import re
    import uuid
    root = Path(__file__).resolve().parents[2]
    if Path.cwd().resolve() != root:
        raise SystemExit('Run from repository root.')
    if not re.fullmatch(r'\d{8}T\d{12}Z_[0-9a-f]{32}', prior_run_id):
        raise SystemExit('Invalid prior run ID.')
    queue = root / '.agent/commands'
    if any(p for state in ('pending', 'running') for p in (queue / state).glob('*.json')):
        raise SystemExit('Existing Bridge job pending/running.')
    old = json.loads((queue / 'completed' / f'{prior_run_id}.json').read_text(encoding='utf-8-sig'))
    if (old.get('run_id') != prior_run_id or old.get('task') != 'VC_FINAL_STATIC_V1'
            or old.get('mode') != 'phase6_then_f09_static'):
        raise SystemExit('Prior run must be a completed combined Final Static job.')
    prior_path = (root / old['report_path']).resolve()
    prior_path.relative_to(root)
    prior = json.loads(prior_path.read_text(encoding='utf-8-sig'))
    if prior.get('ok') is not True or prior.get('run_id') != prior_run_id or prior.get('proof_export', {}).get('ok') is not True:
        raise SystemExit('Prior run lacks a successful application and MP4 proof.')
    run_id = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ') + '_' + uuid.uuid4().hex
    folder = prior_path.parent.parent / run_id
    folder.mkdir(parents=True, exist_ok=False)
    command = dict(old, run_id=run_id, mode='caption_only_proof', prior_run_id=prior_run_id,
                   prior_report_path=str(prior_path.relative_to(root)))
    for key, name in (('report_path', 'bridge_report.json'), ('status_path', 'bridge_status.json'), ('log_path', 'bridge.log')):
        command[key] = str((folder / name).relative_to(root))
    pending = queue / 'pending'
    pending.mkdir(parents=True, exist_ok=True)
    path = pending / f'{run_id}.json'
    temp = pending / f'.{run_id}.tmp'
    temp.write_text(json.dumps(command, ensure_ascii=False, indent=2), encoding='utf-8')
    temp.replace(path)
    print(f'Queued: {path}')
    print(f'Report: {folder / "bridge_report.json"}')
    print('Open Resolve, then Workspace > Scripts > VC_Run_Agent_Task.')


def run(resolve, context):
    command = context['command']
    run_id = context['run_id']
    if command['task'] == 'VC_FINAL_STATIC_V1' and command['mode'] == 'caption_only_proof':
        return _proof_only(resolve, command, context)
    if command['task'] != 'VC_FINAL_STATIC_V1' or command['mode'] != 'phase6_then_f09_static':
        raise ValueError('final_static_command_identity')
    phase6_command = command['phase6_command']
    f09_command = command['f09_command']
    if f09_command['payload'].get('static_only') is not True:
        raise ValueError('final_static_requires_static_only')
    root = Path(command['payload']['repository_root']).resolve()
    phase6 = _load('vc_final_static_phase6', 'video_cloner_phase6_textplus_application.py')
    contract = phase6.load_phase5_contract(root, Path(phase6_command['payload']['manifest_path']))
    animations = contract['application_plan']['caption_animations']
    if animations.get('recipes') or animations.get('disposition') == 'apply':
        raise ValueError('caption_animations_must_be_deferred')
    if contract['fcpxml_sha256'] != f09_command['payload']['fcpxml_sha256']:
        raise ValueError('phase6_f09_fcpxml_mismatch')
    setup = {'ok': False, 'created': False, 'project': phase6_command['payload']['expected_project']}
    if phase6_command['payload'].get('create_project') is True:
        try:
            width, height, fps = _compiled_format(contract)
            setup['requested'] = {'width': width, 'height': height, 'fps': fps}
            _create_project(resolve, setup['project'], width, height, fps, setup)
        except Exception as exc:
            setup['error'] = f'{type(exc).__name__}: {exc}'
            return {'ok': False, 'failed_stage': 'project_setup', 'project_setup': setup}
    else:
        setup.update(ok=True, mode='existing_project')
    # The combined job already has owner-approved F09 selections. The normal
    # Phase6 post-import matcher would overwrite those exact reviewed inputs.
    phase6_command = dict(phase6_command, payload=dict(phase6_command['payload'], f09_preselected=True))
    result = phase6.run(resolve, {'run_id': run_id, 'command': phase6_command})
    report_path = root / phase6_command['report_path']
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding='utf-8')
    if result.get('ok') is not True:
        return {'ok': False, 'failed_stage': 'phase6', 'project_setup': setup, 'phase6': result}
    # Native transitions can create a differently named derivative. Use the actual
    # verified Phase6 target, not a guessed XML timeline name.
    source = result['target_timeline_name']
    f09_command['payload']['source_timeline_name'] = source
    f09 = _load('vc_final_static_f09', 'vc_f09_apply_selected.py')
    applied = f09.run(resolve, {'run_id': run_id, 'command': f09_command})
    applied['phase6'] = result
    applied['project_setup'] = setup
    applied['failed_stage'] = None if applied.get('ok') else 'f09_static'
    # Preserve the application result even when proof export fails.
    if applied.get('ok') is True and 'proof_ffprobe' in phase6_command['payload']:
        proof = {'ok': False, 'run_id': run_id}
        try:
            _export_proof(resolve, command, applied, contract, proof)
        except Exception as exc:
            proof['error'] = f'{type(exc).__name__}: {exc}'
        applied['proof_export'] = proof
        applied['captions_only_export'] = _caption_proof_result(resolve, command, applied, contract)
    return applied


if __name__ == '__main__':
    import argparse
    parser = argparse.ArgumentParser(description='Queue a captions-only proof from an existing completed run.')
    parser.add_argument('--captions-only-run', required=True)
    _queue_caption_proof(parser.parse_args().captions_only_run)
