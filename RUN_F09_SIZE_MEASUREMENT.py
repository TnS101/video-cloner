"""One read-only native size measurement on the accepted static derivative.
Run from repository root; queue through the existing Resolve Bridge.
"""
from __future__ import annotations
import argparse
from collections import defaultdict
from datetime import datetime, timezone
import importlib.util
import json
from pathlib import Path
import shutil
from statistics import median
import uuid
import xml.etree.ElementTree as ET


def load(path):
    spec = importlib.util.spec_from_file_location('f09_size_local', path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def letters(text):
    return ''.join(c for c in text if c.isalnum())


def sample_plan(root, reel, apply_report):
    base = root / 'data' / reel
    module = load(root / 'resolve_workspace/modules/vc_f09_apply_selected.py')
    selection = module._json(base / 'review/f09_editor_review/editor_selections.json')
    xml = base / 'davinci' / f'{reel}_mvp_timeline.fcpxml'
    rows, counts = module.plan_titles(root, selection, xml, apply_report['confirmed_style_groups'])
    if counts != apply_report['mapping']:
        raise ValueError('Current inputs no longer match the accepted apply report mapping')
    fps = 1 / module._time(ET.parse(xml).find('./resources/format').get('frameDuration'))
    analysis = module._json(base / 'analysis' / f'{reel}_caption_style.json')
    frames = {f['frame_index']: f for f in analysis['frame_results']}
    available = defaultdict(list)
    for row in rows:
        if row['status'] != 'matched':
            continue
        start = row['start_frame'] / fps
        end = start + row['duration'] / fps
        observations = []
        for ev in analysis['caption_style_events']:
            if ev.get('style_profile_id') != row['style_id'] or module._norm(ev.get('text') or '') != module._norm(row['text']):
                continue
            for obs in ev.get('observations', []):
                text = obs.get('text') or ''
                bbox = obs.get('bbox')
                if not (start <= obs['timestamp'] < end and module._norm(text) == module._norm(row['text']) and bbox and len(bbox) == 4):
                    continue
                if not (0 <= bbox[0] < bbox[2] <= counts['width'] and 0 <= bbox[1] < bbox[3] <= counts['height']):
                    continue
                exact = text.strip() == row['text'].strip()
                same_case = letters(text) == letters(row['text'])
                observations.append((exact, same_case, obs, ev.get('event_id')))
        if not observations:
            continue
        # Prefer complete exact-case OCR; if unavailable expose mismatch rather than hiding it.
        exact, case, obs, event_id = max(observations, key=lambda x: (x[0], x[1], x[2].get('caption_score', 0), -abs(x[2]['timestamp']-(start+end)/2)))
        b = obs['bbox']
        matching_heights = [x[2]['bbox'][3]-x[2]['bbox'][1] for x in observations if x[:2] == (exact, case)]
        chosen = selection['groups'][row['style_id']]['static']['candidate']['selected_recipe_px']
        available[row['style_id']].append(dict(ordinal=row['ordinal'], text=row['text'], style_id=row['style_id'], source_observed_text=obs['text'], exact_text=exact, same_case_letters=case, source_timestamp=obs['timestamp'], source_frame_index=obs['frame_index'], source_frame_path=frames.get(obs['frame_index'], {}).get('frame_path'), source_event_id=event_id, source_ocr_bbox=b, source_ocr_width_px=b[2]-b[0], source_ocr_height_px=b[3]-b[1], source_ocr_height_median_px=median(matching_heights), source_ocr_height_range_px=[min(matching_heights),max(matching_heights)], source_ocr_confidence=obs.get('caption_score',0), source_fcpxml_size=row['source_fcp_font_size'], planned_old_fusion_size=row['native_style']['Size'], font=chosen['font_family'], face=chosen['font_face'], start_frame=row['start_frame'], duration=row['duration']))
    samples=[]
    for key in sorted(selection['groups']):
        pool=available[key]
        if not pool:
            continue
        first=max(pool,key=lambda x:(x['exact_text'],x['same_case_letters'],x['source_ocr_confidence']))
        samples.append(first)
        # One extra sample for a well-populated group at a materially different size.
        other=[x for x in pool if x['ordinal']!=first['ordinal'] and x['exact_text'] and abs(x['source_ocr_height_px']-first['source_ocr_height_px'])>=20]
        if len(pool)>=8 and other:
            samples.append(max(other,key=lambda x:(x['source_ocr_confidence'],abs(x['source_ocr_height_px']-first['source_ocr_height_px']))))
    return samples, {k:len(available[k]) for k in sorted(selection['groups'])}, counts, fps


def run(resolve, context):
    p=context['command']['payload']
    result={'ok':False,'timeline':p['timeline'],'samples':[],'failures':[],'read_only':True,'visual_fidelity_verified':False,'measurement':'Native TextPlus Output.GetDoD; bounds are not a verified alpha mask'}
    project=resolve.GetProjectManager().GetCurrentProject()
    if project is None or project.GetName()!=p['project']:
        raise ValueError('Open the expected Resolve project')
    timeline=project.GetCurrentTimeline()
    if timeline is None or timeline.GetName()!=p['timeline'] or str(timeline.GetUniqueId())!=p['timeline_id']:
        raise ValueError('Select the exact accepted static timeline in Edit before running')
    root=Path(p['repository_root'])
    flash=load(root/'resolve_workspace/modules/advanced_transition_flash_application_v1.py')
    by_name=defaultdict(list)
    for track in range(1,int(timeline.GetTrackCount('video'))+1):
        for item in timeline.GetItemListInTrack('video',track) or []:
            by_name[item.GetName()].append(item)
    for sample in p['samples']:
        row=dict(sample)
        result['samples'].append(row)
        try:
            name=f"VC_F09_CAP_{sample['ordinal']:03d}"
            items=by_name[name]
            if len(items)!=1: raise ValueError(f'{name}: expected one clip, got {len(items)}')
            item=items[0]
            if int(item.GetStart())-int(timeline.GetStartFrame())!=sample['start_frame'] or int(item.GetDuration())!=sample['duration']:
                raise ValueError('clip time differs from accepted plan')
            comp=item.GetFusionCompByIndex(1)
            if comp is None: raise ValueError('missing existing Fusion comp')
            tool=flash.find_tool(comp,'TextPlus')
            if tool is None: raise ValueError('missing TextPlus')
            attrs=comp.GetAttrs() or {}
            frame=int(attrs.get('COMPN_RenderStart',0))+sample['duration']//2
            row['comp_frame']=frame
            for key in ('StyledText','Font','Style','Size'):
                row['actual_'+key]=flash.read_input(tool,key,frame).get('value')
            if row['actual_StyledText']!=sample['text'] or row['actual_Font']!=sample['font'] or row['actual_Style']!=sample['face']:
                raise ValueError('native text/font/face differs from approved input')
            out=tool.FindMainOutput(1)
            if out is None: raise ValueError('TextPlus output missing')
            # Documented native output measurement. No SetInput, Lock, page switching or render job.
            bounds=out.GetDoD(frame)
            if isinstance(bounds,dict): bounds=[bounds[k] for k in (1,2,3,4)]
            if not isinstance(bounds,(list,tuple)) or len(bounds)!=4:
                raise ValueError(f'Unexpected GetDoD result: {bounds!r}')
            l,b,r,t=map(float,bounds)
            w,h=r-l,t-b
            row.update(native_dod_lbrt=[l,b,r,t],native_dod_width_px=w,native_dod_height_px=h)
            if not (0<w<p['width'] and 0<h<p['height']):
                raise ValueError('native bounds empty/full-frame/outside expected dimensions')
            row['ocr_to_native_height_ratio']=round(sample['source_ocr_height_px']/h,4)
            row['ocr_to_native_width_ratio']=round(sample['source_ocr_width_px']/w,4)
            row['status']='bounds_measured_not_glyph_mask_verified'
        except Exception as exc:
            row['status']='measurement_failed'
            row['error']=f'{type(exc).__name__}: {exc}'
            result['failures'].append(f"{sample['ordinal']}: {row['error']}")
            # Do not repeat a failing native method on the rest of the timeline.
            break
    result['ok']=len(result['samples'])==len(p['samples']) and not result['failures']
    return result


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('reel')
    parser.add_argument('project')
    parser.add_argument('--apply-report',required=True)
    args=parser.parse_args()
    root=Path.cwd().resolve()
    report=json.loads(Path(args.apply_report).read_text(encoding='utf-8-sig'))
    if not (report.get('ok') and report.get('static_only') and report.get('applied')==report['mapping']['total'] and report.get('original_timeline_untouched')):
        raise SystemExit('Expected successful static checkpoint report')
    samples,coverage,counts,fps=sample_plan(root,args.reel,report)
    if not samples: raise SystemExit('No usable representative observations')
    pending=root/'.agent/commands/pending'
    if any(pending.glob('*.json')) or any((root/'.agent/commands/running').glob('*.json')):
        raise SystemExit('Existing Bridge task pending/running')
    run_id=datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')+'_'+uuid.uuid4().hex
    folder=root/'data'/args.reel/'review/f09_size_measurement'/run_id
    folder.mkdir(parents=True)
    # Copy exact sampled analysis frames, not video frames inferred from OCR index.
    for sample in samples:
        source=sample.get('source_frame_path')
        if source and Path(source).is_file():
            dest=folder/f"source_{sample['ordinal']:03d}{Path(source).suffix}"
            shutil.copy2(source,dest)
            sample['source_frame_copy']=dest.name
        print(f"#{sample['ordinal']:03d} {sample['text']} | {sample['font']} | OCR {sample['source_ocr_height_px']} px | old Fusion Size {sample['planned_old_fusion_size']:.6f} | exact text {sample['exact_text']}")
    payload={'repository_root':str(root),'project':args.project,'timeline':report['derivative_timeline'],'timeline_id':report['derivative_unique_id'],'width':counts['width'],'height':counts['height'],'timeline_fps':fps,'samples':samples,'source_observation_coverage':coverage}
    command={'schema_version':1,'run_id':run_id,'module':str(Path(__file__).resolve().relative_to(root)),'task':'VC_F09_SIZE_MEASUREMENT','mode':'read_only','payload':payload,**{f'{k}_path':str((folder/v).relative_to(root)) for k,v in [('report','bridge_report.json'),('status','bridge_status.json'),('log','bridge.log')]}}
    (folder/'measurement_inputs.json').write_text(json.dumps(payload,ensure_ascii=False,indent=2),encoding='utf-8')
    pending.mkdir(parents=True,exist_ok=True)
    path=pending/f'{run_id}.json'
    tmp=pending/f'.{run_id}.tmp'
    tmp.write_text(json.dumps(command,ensure_ascii=False,indent=2),encoding='utf-8');tmp.replace(path)
    print(f'In Edit, select exactly: {payload["timeline"]}')
    print('Workspace > Scripts > VC_Run_Agent_Task')
    print(f'Output folder: {folder}')

if __name__=='__main__': main()
