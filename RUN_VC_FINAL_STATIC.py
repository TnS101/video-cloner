"""Run the existing offline pipeline, F09 HTML review, and queue one live task."""
from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
import time
import uuid
import webbrowser
from pathlib import Path

from video_cloner import pipeline
from video_cloner.analysis.pipeline import AnalysisOrchestrator
from video_cloner.config import RuntimeConfig
from video_cloner.resolve import queue
import RUN_F09_STATIC_APPLICATION as f09_apply


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--url', required=True)
    resume = parser.add_mutually_exclusive_group()
    resume.add_argument('--resume-selection', action='store_true',
                        help='Reuse the existing compiled timeline and saved HTML choices without re-analysis')
    resume.add_argument('--resume-phase6-run',
                        help='Run ID of a successful Phase6 import; review current F09 candidates and queue only F09')
    parser.add_argument('--project', help='Use an existing project explicitly; default creates a new project from the compiled format')
    parser.add_argument('--ocr-device', choices=('auto', 'cpu', 'gpu'))
    parser.add_argument('--ocr-gpu-id', type=int)
    parser.add_argument('--downloads', type=Path, default=Path.home() / 'Downloads')
    args = parser.parse_args()
    root = Path(__file__).resolve().parent
    if Path.cwd().resolve() != root:
        raise SystemExit('Run from repository root.')
    config = RuntimeConfig.load(root, overrides={'ocr_device': args.ocr_device, 'ocr_gpu_id': args.ocr_gpu_id})
    if config.data_root != root / 'data' or config.state_root != root / '.agent':
        raise SystemExit('Existing F09 expects the repository data and .agent directories.')
    if args.project is not None and not args.project.strip():
        raise SystemExit('Resolve project name cannot be empty.')
    if args.resume_phase6_run and not args.project:
        raise SystemExit('--resume-phase6-run requires the existing --project.')
    if any(p for state in ('pending', 'running') for p in (root / '.agent/commands' / state).glob('*.json')):
        raise SystemExit('Existing Bridge job pending/running. Resolve it before starting.')
    run = pipeline.context(args.url, config)
    reel = run.video_id
    create_project = args.project is None
    if create_project:
        args.project = f'VIDEO_CLONER_{reel}_{uuid.uuid4().hex[:12]}'
    ffmpeg = shutil.which(config.ffmpeg)
    probe = None
    if ffmpeg:
        probe = shutil.which(str(Path(ffmpeg).with_name('ffprobe' + Path(ffmpeg).suffix)))
    probe = probe or shutil.which('ffprobe')
    if probe:
        probe = str(Path(probe).resolve())
    if not args.resume_phase6_run:
        print(f'Resolve project: {args.project} (create new: {create_project})', flush=True)
    analysis = run.analysis_dir
    fcpxml = run.davinci_dir / f'{reel}_mvp_timeline.fcpxml'
    compiler_report = run.davinci_dir / f'{reel}_mvp_timeline_report.json'
    source_timeline_name = None
    previous_review = None
    if not args.resume_selection:
        sys.path.insert(0, str(root / 'resolve_workspace' / 'modules'))
        from vc_f09_editor_review import read_previous_review
        previous_review = read_previous_review(root, reel, fcpxml)
    if args.resume_phase6_run:
        # Resume the actual imported derivative from the successful Phase6 report.
        # Do not repeat import, transitions, motion or analysis.
        run_id = args.resume_phase6_run
        if not run_id or Path(run_id).name != run_id or run_id in ('.', '..'):
            raise SystemExit('Invalid Phase6 run ID.')
        phase_report = queue.read_json(
            run.video_data_root / 'review/f09_static_apply' / run_id / 'phase6/report.json',
            'Phase6 report')
        if (phase_report.get('ok') is not True
                or phase_report.get('run_id') != run_id
                or phase_report.get('project_name') != args.project
                or phase_report.get('fcpxml_sha256') != queue.sha256(fcpxml)
                or not phase_report.get('target_timeline_name')
                or (phase_report.get('layers') or {}).get('caption_animations', {}).get('accepted_recipe_count') != 0):
            raise SystemExit('Phase6 report does not match the current project, compiled source or static-only scope.')
        source_timeline_name = phase_report['target_timeline_name']
        timeline = queue.read_json(compiler_report, 'compiler report')['output']['timeline_name']
        token = uuid.uuid4().hex[:8]
        print(f'Resuming F09 only on existing Phase6 timeline: {source_timeline_name}', flush=True)
    elif args.resume_selection:
        report = queue.read_json(compiler_report, 'compiler report')
        timeline = report['output']['timeline_name']
        selection = run.video_data_root / 'review/f09_editor_review/editor_selections.json'
        if report.get('video_id') != reel or not timeline or not selection.is_file():
            raise SystemExit('Existing compiler report or saved HTML selection is missing or belongs to another Reel.')
        print(f'Resuming existing compiled timeline: {timeline}', flush=True)
    else:
        # A fresh timeline name avoids accidentally reusing an existing live timeline.
        token = uuid.uuid4().hex[:8]
        timeline = f'VIDEO_CLONER_{reel}_FINAL_STATIC_{token}'
        library = root / 'data' / 'reference_library'
        if not library.is_dir():
            raise SystemExit(f'F09 reference library missing: {library}')
        downloads = args.downloads.expanduser().resolve()
        if not downloads.is_dir():
            raise SystemExit(f'Browser download directory missing: {downloads}')
        modules = root / 'resolve_workspace' / 'modules'
        sys.path.insert(0, str(modules))
        from vc_f09_animation_top3_bridge import (build_animation_top3, catalog_from_locations,
                                                  discover_library, write_animation_top3)
        print(f'\n[1/4] Canonical offline analysis and compile: {reel}', flush=True)
        pipeline.run_offline(run, target_timeline=timeline)
        print('\n[2/4] F09 Top 3 using final compiler caption authority', flush=True)
        # Reuse the current production font detector invocation and environment;
        # the post-compile pass is what establishes final F09 group identities.
        orchestrator = AnalysisOrchestrator(run)
        from video_cloner.analysis.pipeline import ANALYZER_BY_NAME
        command = orchestrator._command(ANALYZER_BY_NAME['font_candidates'])
        static_path = analysis / f'{reel}_f09_bridge_top3.json'
        command[command.index('--output') + 1] = str(static_path)
        command += ['--compiler-report', str(compiler_report), '--review-fcpxml', str(fcpxml)]
        subprocess.run(command, cwd=root, check=True)
        static_doc = json.loads(static_path.read_text(encoding='utf-8-sig'))
        # Existing static review contract requires an animation candidate document.
        # No fresh motion ranking/animation application is authorized in Final Static.
        assets = catalog_from_locations(discover_library(root))
        anim = build_animation_top3(static_doc, None, assets)
        write_animation_top3(analysis / f'{reel}_f09_animation_top3.json', anim)
    if not args.resume_selection:
        # In recovery the Phase6 hook already generated fresh Top 3 files.
        # Rebuild only the existing HTML, not the matcher.
        downloads = args.downloads.expanduser().resolve()
        if not downloads.is_dir():
            raise SystemExit(f'Browser download directory missing: {downloads}')
        sys.path.insert(0, str(root / 'resolve_workspace' / 'modules'))
        from vc_f09_editor_review import build_editor_review
        review = build_editor_review(root, reel, fcpxml, previous=previous_review)
        if review['status'] != 'ready':
            raise SystemExit(f'F09 review incomplete: {review}')
        # Reuse the existing HTML export. Only change the suggested filename so a
        # previous Downloads file cannot satisfy this run, and clarify the message.
        html_path = Path(review['output_path'])
        download_name = f'{reel}_{token}_editor_selections.json'
        html = html_path.read_text(encoding='utf-8')
        marker = "a.download=input.reel_id+'_editor_selections.json';"
        if html.count(marker) != 1:
            raise SystemExit('F09 HTML export changed; integration needs review.')
        html = html.replace(marker, 'a.download=' + json.dumps(download_name) + ';')
        html = html.replace('Selections downloaded. Import the JSON and run the existing static application.',
                            'Selections downloaded. The running pipeline will continue automatically.')
        html_path.write_text(html, encoding='utf-8')
        download = downloads / download_name
        print(f'\n[3/4] Review prefilled styles/fallbacks, change only when needed, and click Download editor selections.\n'
              f'Waiting for: {download}\nReview: {html_path}\nCtrl+C cancels before any Resolve job is queued.', flush=True)
        webbrowser.open(html_path.as_uri())
        while True:
            if download.is_file():
                try:
                    exported = json.loads(download.read_text(encoding='utf-8-sig'))
                    break
                except (OSError, ValueError):
                    pass  # Browser may still be writing the download.
            time.sleep(1)
        if exported.get('reel_id') != reel or exported.get('selection_provenance') != 'human_editor_selected_in_html':
            raise SystemExit('Downloaded selection identity is invalid.')
        shutil.copyfile(download, html_path.parent / 'editor_selections.json')
    if source_timeline_name is not None:
        print('Queue F09 only on the already imported Phase6 timeline', flush=True)
        f09_apply.main([reel, args.project], source_timeline_name=source_timeline_name)
        return
    print('\n[4/4] Prepare existing Phase6 package and one combined Bridge job', flush=True)
    manifest_path, contract = queue.build_package(
        root, run.planning_dir / f'{reel}_generic_edit_commands.json', run.proxy_path,
        analysis / f'{reel}_caption_style.json', run.wav_path, fcpxml, compiler_report,
        timeline, analysis / f'{reel}_editing_dna.json')
    # Apply the static-only scope to the existing application package, not the
    # source Editing DNA. Preserve all other Phase6 layer recipes unchanged.
    manifest = queue.read_json(manifest_path, 'manifest')
    animations = manifest['application_plan']['caption_animations']
    animations.update(disposition='deferred', recipes=[], accepted_recipe_count=0,
                      reason='Final Static: caption animation application deferred until owner ACCEPT')
    manifest.pop('artifact_set_sha256')
    manifest['artifact_set_sha256'] = queue._fingerprint(manifest)
    queue.write_json(manifest_path, manifest)
    contract = queue.load_phase5_contract(root, manifest_path)
    phase6_command = {
        'schema_version': 1, 'module': queue.MODULE, 'task': queue.TASK_ID, 'mode': queue.MODE,
        'payload': {
            'repository_root': str(root), 'manifest_path': str(manifest_path), 'selected_node': queue.NODE,
            **{k: contract[k] for k in ('artifact_set_sha256', 'textplus_fingerprint', 'fcpxml_sha256', 'report_sha256')},
            'expected_project': args.project, 'target_timeline_name': timeline, 'require_target_absent': True,
            'create_project': create_project, 'proof_ffprobe': probe,
            'proof_source_path': str(run.source_video_path),
            'import_permitted': True, 'replace_existing_timeline': False, 'save_project': True,
            'delete_permitted': False, 'relink_permitted': False, 'metadata_controller_permitted': False,
        },
    }
    # Existing publisher validates exact HTML fingerprints and all assignments
    # before it writes the single combined command. No second PowerShell step.
    f09_apply.main([reel, args.project], phase6_command=phase6_command)


if __name__ == '__main__':
    main()
