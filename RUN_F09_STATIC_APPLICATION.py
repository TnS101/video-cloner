"""Consume HTML editor choices and queue the existing Resolve Bridge task."""
import argparse
from datetime import datetime, timezone
import importlib.util
import json
from pathlib import Path
import uuid
import xml.etree.ElementTree as ET


def main(argv=None, *, phase6_command=None, source_timeline_name=None):
    parser = argparse.ArgumentParser()
    parser.add_argument('reel')
    parser.add_argument('project')
    parser.add_argument('--fcpxml', type=Path, help='FCPXML of the imported source timeline')
    parser.add_argument('--compiler-report', type=Path, help='Compiler report for this exact FCPXML (default: sibling *_report.json)')
    parser.add_argument('--review-inputs-dir', type=Path, help='Previously reviewed selection and matching Top 3 inputs')
    args = parser.parse_args(argv)
    root = Path.cwd().resolve()
    if not (root / 'AGENTS.md').is_file():
        raise SystemExit('Run from repository root.')
    relative = 'resolve_workspace/modules/vc_f09_apply_selected.py'
    spec = importlib.util.spec_from_file_location('f09_apply', root / relative)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    reel = args.reel
    base = root / 'data' / reel
    paths = {'selection': base / 'review/f09_editor_review/editor_selections.json',
             'static': base / 'analysis' / f'{reel}_f09_bridge_top3.json',
             'animation': base / 'analysis' / f'{reel}_f09_animation_top3.json',
             'fcpxml': base / 'davinci' / f'{reel}_mvp_timeline.fcpxml'}
    if args.fcpxml:
        paths['fcpxml'] = args.fcpxml.resolve()
    compiler_report = args.compiler_report.resolve() if args.compiler_report else paths['fcpxml'].with_name(paths['fcpxml'].stem + '_report.json')
    if args.compiler_report or compiler_report.is_file():
        paths['compiler_report'] = compiler_report
    if args.review_inputs_dir:
        reviewed = args.review_inputs_dir.resolve()
        paths.update(selection=reviewed / 'editor_selections.json',
                     static=reviewed / f'{reel}_f09_bridge_top3.json',
                     animation=reviewed / f'{reel}_f09_animation_top3.json')
    if any(not p.resolve().is_relative_to(root) for p in paths.values()):
        raise SystemExit('Input paths must be inside repository.')
    selection = module._json(paths['selection'])
    groups = selection['groups']
    if selection['reel_id'] != reel:
        raise SystemExit('Selection belongs to another Reel.')
    if selection['f09_inputs_sha256'] != {'static_top3_sha256': module._sha(paths['static']),
                                         'animation_top3_sha256': module._sha(paths['animation'])}:
        raise SystemExit('Editor choices no longer match the F09 inputs.')
    for group in groups.values():
        if group['static']['decision'] != 'candidate':
            raise SystemExit('All style groups require an explicit static candidate first.')
    caption_style = base / 'analysis' / f'{reel}_caption_style.json'
    hashes = {f'{k}_sha256': module._sha(v) for k, v in paths.items()}
    style_hash = module._sha(caption_style)
    if 'compiler_report' in paths:
        module._compiler_layout_authority(paths['compiler_report'], hashes['fcpxml_sha256'], style_hash, reel)
    static_doc = module._json(paths['static'])
    rows, counts = module.plan_titles(root, selection, paths['fcpxml'], static_doc=static_doc)
    if (selection.get('selection_provenance') != 'human_editor_selected_in_html'
            or selection.get('fcpxml_sha256') != hashes['fcpxml_sha256']
            or selection.get('caption_style_sha256') != style_hash
            or not isinstance(selection.get('confirmed_style_groups'), dict)):
        raise SystemExit('Open the updated F09 HTML review for this FCPXML and export fresh selections.')
    proposed = {row['proposed_style_id'] for row in rows if row.get('proposed_style_id')}
    approvals = selection['confirmed_style_groups']
    if set(approvals) != proposed or any(v not in groups for v in approvals.values()):
        raise SystemExit('HTML fallback assignments incomplete or stale. Export fresh selections.')
    rows, counts = module.plan_titles(root, selection, paths['fcpxml'], approvals, static_doc)
    if counts['ready'] != counts['total']:
        raise SystemExit(f'Incomplete assignment: {counts}')
    print(f"\nReady: {counts['ready']}/{counts['total']}. Owner-confirmed fallback: {counts['owner_confirmed']}.")
    print('Static only: original timeline remains untouched; animation is not applied to the new derivative.')
    if phase6_command is None and source_timeline_name is None and input('Type APPLY to queue the Resolve task: ').strip().upper() != 'APPLY':
        raise SystemExit('Cancelled. Nothing queued.')
    if any(module._sha(v) != hashes[f'{k}_sha256'] for k, v in paths.items()) or module._sha(caption_style) != style_hash:
        raise SystemExit('Inputs changed during review. Restart this command.')
    pending = root / '.agent/commands/pending'
    running = root / '.agent/commands/running'
    if any(pending.glob('*.json')) or any(running.glob('*.json')):
        raise SystemExit('Existing Bridge job pending/running. Resolve it before queuing this task.')
    run_id = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ') + '_' + uuid.uuid4().hex
    source = source_timeline_name or ET.parse(paths['fcpxml']).find('./library/event/project').get('name')
    if not source:
        raise SystemExit('Source timeline name missing from FCPXML.')
    review = base / 'review/f09_static_apply' / run_id
    review.mkdir(parents=True)
    payload = {'repository_root': str(root), 'reel_id': reel, 'expected_project': args.project,
               'source_timeline_name': source, 'derivative_timeline_name': source + '_F09_STATIC_' + run_id[-8:],
               'static_only': True, 'confirmed_style_groups': approvals, 'caption_style_sha256': style_hash,
               **{f'{k}_path': str(v.relative_to(root)) for k, v in paths.items()}, **hashes}
    # Keep the existing command/task and module dispatch; no new Bridge route.
    command = {'schema_version': 1, 'run_id': run_id, 'module': relative,
               'task': module.TASK, 'mode': module.MODE, 'payload': payload,
               'report_path': str((review/'bridge_report.json').relative_to(root)),
               'status_path': str((review/'bridge_status.json').relative_to(root)),
               'log_path': str((review/'bridge.log').relative_to(root))}
    if phase6_command is not None:
        # The integrated launcher has already obtained explicit HTML approval.
        # Queue exactly one task; the Bridge runs Phase6 then the unchanged F09.
        phase6_command = dict(phase6_command, run_id=run_id,
                              report_path=(review/'phase6'/'report.json').relative_to(root).as_posix())
        command.update(module='resolve_workspace/modules/vc_final_static.py',
                       task='VC_FINAL_STATIC_V1', mode='phase6_then_f09_static',
                       phase6_command=phase6_command,
                       f09_command=dict(command))
    pending.mkdir(parents=True, exist_ok=True)
    path = pending / f'{run_id}.json'
    tmp = pending / f'.{run_id}.tmp'
    tmp.write_text(json.dumps(command, ensure_ascii=False, indent=2), encoding='utf-8')
    tmp.replace(path)
    print(f'Queued: {path}')
    if phase6_command is not None and phase6_command['payload'].get('create_project'):
        print(f'Open Resolve (any project), then Workspace > Scripts > VC_Run_Agent_Task. New project: {args.project}')
    else:
        print(f'Open Resolve project {args.project}, then Workspace > Scripts > VC_Run_Agent_Task.')
    print(f'Report: {review / "bridge_report.json"}')
    print(f'New timeline: {payload["derivative_timeline_name"]}')


if __name__ == '__main__':
    main()
