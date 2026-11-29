"""Choose proposed fallback groups, then queue the existing Resolve Bridge task."""
import argparse
from collections import defaultdict
from datetime import datetime, timezone
import importlib.util
import json
from pathlib import Path
import uuid
import xml.etree.ElementTree as ET


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('reel')
    parser.add_argument('project')
    parser.add_argument('--fcpxml', type=Path, help='FCPXML of the imported source timeline')
    parser.add_argument('--review-inputs-dir', type=Path, help='Previously reviewed selection and matching Top 3 inputs')
    args = parser.parse_args()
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
    rows, counts = module.plan_titles(root, selection, paths['fcpxml'])
    proposed = defaultdict(list)
    for row in rows:
        if row.get('proposed_style_id'):
            proposed[row['proposed_style_id']].append(row)
    print(f"\nExisting assignments: {counts['matched']}/{counts['total']}; pending: {counts['skipped']}")
    keys = sorted(groups)
    for i, key in enumerate(keys, 1):
        chosen = groups[key]['static']['candidate']['selected_recipe_px']
        print(f"  {i}: {key} | {chosen['font_family']} {chosen['font_face']} | sample: {groups[key].get('source_text', '')}")
    approvals = {}
    for key, members in sorted(proposed.items()):
        default = str(keys.index(key)+1) if key in keys else None
        print(f"\nUncertain group: {key} ({len(members)} captions). Proposal only, not a verified match.")
        for row in members:
            print(f"  #{row['ordinal']}  frame {row['start_frame']}  {row['text']} [{row['status']}]")
        while True:
            prompt = f'Choose group number (Enter = {default}, Q = cancel): ' if default else 'Choose group number (Q = cancel): '
            answer = input(prompt).strip().lower() or default
            if answer == 'q':
                raise SystemExit('Cancelled. Nothing queued.')
            if answer and answer.isdigit() and 1 <= int(answer) <= len(keys):
                approvals[key] = keys[int(answer)-1]
                break
            print('Invalid group number.')
    rows, counts = module.plan_titles(root, selection, paths['fcpxml'], approvals)
    if counts['ready'] != counts['total']:
        raise SystemExit(f'Incomplete assignment: {counts}')
    print(f"\nReady: {counts['ready']}/{counts['total']}. Owner-confirmed fallback: {counts['owner_confirmed']}.")
    print('Static only: original timeline remains untouched; animation is not applied to the new derivative.')
    if input('Type APPLY to queue the Resolve task: ').strip().upper() != 'APPLY':
        raise SystemExit('Cancelled. Nothing queued.')
    if any(module._sha(v) != hashes[f'{k}_sha256'] for k, v in paths.items()) or module._sha(caption_style) != style_hash:
        raise SystemExit('Inputs changed during review. Restart this command.')
    pending = root / '.agent/commands/pending'
    running = root / '.agent/commands/running'
    if any(pending.glob('*.json')) or any(running.glob('*.json')):
        raise SystemExit('Existing Bridge job pending/running. Resolve it before queuing this task.')
    run_id = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ') + '_' + uuid.uuid4().hex
    source = ET.parse(paths['fcpxml']).find('./library/event/project').get('name')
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
    pending.mkdir(parents=True, exist_ok=True)
    path = pending / f'{run_id}.json'
    tmp = pending / f'.{run_id}.tmp'
    tmp.write_text(json.dumps(command, ensure_ascii=False, indent=2), encoding='utf-8')
    tmp.replace(path)
    print(f'Queued: {path}')
    print(f'Open Resolve project {args.project}, then Workspace > Scripts > VC_Run_Agent_Task.')
    print(f'Report: {review / "bridge_report.json"}')
    print(f'New timeline: {payload["derivative_timeline_name"]}')


if __name__ == '__main__':
    main()
