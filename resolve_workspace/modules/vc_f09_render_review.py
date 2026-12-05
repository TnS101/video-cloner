"""Render the ALREADY-APPLIED F09 derivative for local, deterministic visual review.

Uses Resolve's documented Deliver API. Does not create timelines or change clips.
The existing VC_Agent_Bridge executes this module locally inside Resolve.
"""
from __future__ import annotations

import hashlib
import json
import time
import traceback
from pathlib import Path
from typing import Any

TASK = 'VC_F09_RENDER_FULL_REVIEW_V1'
MODE = 'vc_f09_render_full_review'


def _name(item: Any) -> str:
    try:
        getter = getattr(item, 'GetName', None)
        return str(getter() or '') if callable(getter) else ''
    except Exception:
        return ''


def _unique_id(item: Any) -> str:
    try:
        getter = getattr(item, 'GetUniqueId', None)
        return str(getter() or '') if callable(getter) else ''
    except Exception:
        return ''


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(block)
    return digest.hexdigest()


def _inside(root: Path, value: str) -> Path:
    path = (root / value).resolve()
    if not path.is_relative_to(root):
        raise ValueError('output_outside_repository')
    return path


def run(resolve: Any, context: dict) -> dict:
    result = {
        'ok': False,
        'task_id': TASK,
        'purpose': 'render_only_existing_f09_derivative',
        'f09_application_executed': False,
        'new_timeline_created': False,
        'caption_visibility_verified': False,
        'failures': [],
    }
    previous_timeline = None
    project = None
    try:
        command = context['command']
        if command.get('task') != TASK or command.get('mode') != MODE:
            raise ValueError('wrong_command_contract')
        payload = command['payload']
        root = Path(payload['repository_root']).resolve()
        if not (root / 'AGENTS.md').is_file():
            raise ValueError('repository_identity_missing')
        output = _inside(root, payload['output_dir'])
        if output.exists() and any(p.name != 'caption_sample_plan.json' for p in output.iterdir()):
            # A rerun should never overwrite render evidence.
            raise ValueError('nonempty_output_directory_no_overwrite')
        output.mkdir(parents=True, exist_ok=True)

        manager = resolve.GetProjectManager()
        project = manager.GetCurrentProject() if manager else None
        if project is None or _name(project) != payload['expected_project']:
            raise ValueError(f'project_mismatch:{_name(project)}')
        if project.IsRenderingInProgress():
            raise RuntimeError('other_render_already_in_progress')

        expected_name = payload['target_timeline_name']
        expected_id = payload['target_timeline_id']
        candidates = []
        for index in range(1, int(project.GetTimelineCount()) + 1):
            candidate = project.GetTimelineByIndex(index)
            if _name(candidate) == expected_name:
                candidates.append(candidate)
        if len(candidates) != 1:
            raise ValueError(f'target_timeline_count:{len(candidates)}')
        timeline = candidates[0]
        if _unique_id(timeline) != expected_id:
            raise ValueError(f'timeline_identity_changed:{_unique_id(timeline)}')
        previous_timeline = project.GetCurrentTimeline()
        if project.SetCurrentTimeline(timeline) is not True:
            raise RuntimeError('cannot_activate_target_timeline')
        result.update({'project': _name(project), 'target_timeline': expected_name,
                       'target_timeline_id': expected_id,
                       'expected_caption_targets': int(payload['expected_caption_targets'])})

        # Pin a known VIDEO preset. SetRenderSettings changes only specified keys;
        # without this, a previous Deliver "Audio Only" preset can silently win.
        preset = 'H.264 Master'
        if project.LoadRenderPreset(preset) is not True:
            raise RuntimeError(f'render_video_preset_load_failed:{preset}')
        if project.SetCurrentRenderMode(1) is not True:
            raise RuntimeError('cannot_switch_to_single_clip_render')
        if project.SetCurrentRenderFormatAndCodec('mp4', 'H264') is not True:
            available = project.GetRenderCodecs('mp4')
            raise RuntimeError(f'mp4_h264_unavailable:{available!r}')

        # Resolve 21 may reject an otherwise documented key/value inside a large
        # settings map. Isolate the exact failure before creating ANY render job.
        # Audio encoding is left to H.264 Master; this is a video proof task.
        settings = {
            'TargetDir': str(output),
            'CustomName': payload['output_basename'],
            'SelectAllFrames': True,
            'ExportVideo': True,
        }
        for setting_name, setting_value in settings.items():
            if project.SetRenderSettings({setting_name: setting_value}) is not True:
                raise RuntimeError(f'render_setting_rejected:{setting_name}={setting_value!r}')

        # Raster/frame rate are requested only if Resolve accepts them for this
        # codec and preset. The offline ffprobe step MUST reject wrong output.
        # Never claim the render has 1080x1920 / native fps from API settings alone.
        size_settings = {'FormatWidth': int(payload['width']),
                         'FormatHeight': int(payload['height'])}
        size_accepted = project.SetRenderSettings(size_settings) is True
        fps_accepted = project.SetRenderSettings({'FrameRate': float(payload['frame_rate'])}) is True
        result.update({'render_preset': preset,
                       'render_dimension_override_accepted': size_accepted,
                       'render_framerate_override_accepted': fps_accepted})
        job_id = project.AddRenderJob()
        if not job_id or not isinstance(job_id, str):
            raise RuntimeError(f'add_render_job_failed:{job_id!r}')
        result['render_job_id'] = job_id
        result['render_settings'] = settings
        if project.StartRendering([job_id], False) is not True:
            raise RuntimeError('start_rendering_job_failed')

        deadline = time.monotonic() + 45 * 60  # weak/CPU-only hardware may take longer
        last_status: Any = None
        inactive_since: float | None = None
        # The API starts Resolve's native renderer; polling does not switch UI pages.
        while time.monotonic() < deadline:
            last_status = project.GetRenderJobStatus(job_id)
            if isinstance(last_status, dict):
                state = str(last_status.get('JobStatus', '')).strip().lower()
                if state in ('complete', 'completed'):
                    break
                if state in ('failed', 'cancelled', 'canceled'):
                    raise RuntimeError(f'render_job_{state}:{last_status!r}')
            if not project.IsRenderingInProgress():
                # Resolve may need several seconds to launch the job on weak hardware.
                if inactive_since is None:
                    inactive_since = time.monotonic()
                if time.monotonic() - inactive_since > 15:
                    raise RuntimeError(f'render_stopped_without_completion:{last_status!r}')
            else:
                inactive_since = None
            time.sleep(2.0)
        else:
            raise RuntimeError('render_timeout_45min_manual_inspection_required')

        video_files = [p for p in output.glob(payload['output_basename'] + '*.mp4')
                       if p.is_file() and p.stat().st_size > 100 * 1024]
        if len(video_files) != 1:
            raise RuntimeError(f'expected_one_mp4_got:{len(video_files)}')
        file = video_files[0]
        result.update({
            'ok': True,
            'video_path': str(file),
            'video_bytes': file.stat().st_size,
            'video_sha256': _sha256(file),
            'render_job_status': last_status,
            'render_completed': True,
        })
    except BaseException as exc:
        result['failures'] = [f'{type(exc).__name__}: {exc}']
        result['traceback_tail'] = traceback.format_exc().splitlines()[-14:]
    finally:
        if project is not None and previous_timeline is not None:
            try:
                result['previous_timeline_restored'] = bool(project.SetCurrentTimeline(previous_timeline))
            except BaseException:
                result['previous_timeline_restored'] = False
        if result.get('ok') and result.get('previous_timeline_restored') is False:
            result['ok'] = False
            result['failures'].append('restore_previous_timeline_failed')
    return result
