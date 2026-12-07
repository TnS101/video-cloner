"""Build local, offline pattern draft review from the exact successful regression.
No OCR, no Resolve mutation, no production template publication.
"""
import argparse, base64, hashlib, io, json, math, shutil, zipfile
from pathlib import Path
from collections import Counter

RUNS = {
    'DZsqH7auhjt':'20261204T140122413656Z_4f9c6e8196f3498a9e8940d99954ff25',
    'Df2FOWBhCrR':'20261204T142203095891Z_55ebd3605f484d4081b81f1d860633f6',
    'DdcjzkthTA7':'20261204T131555526828Z_d1b92df7f67342d28e68c16be167cd3c',
}

def sha(b): return hashlib.sha256(b).hexdigest()
def close(a,b):
    # Conservative *proposal*, not identity or an automatic rewrite.
    return (a['group']==b['group'] and a['font']==b['font'] and a['face']==b['face']
            and (a['status']=='Unverified size trial')==(b['status']=='Unverified size trial')
            and max(abs(int(a['color'][i:i+2],16)-int(b['color'][i:i+2],16)) for i in (1,3,5))<=24
            and abs(a['x']-b['x'])<=.08 and abs(a['y']-b['y'])<=.06
            and abs(math.log(a['h']/b['h']))<=.35)

def build(z, lookup, reel, run, out, installed_fonts=None, *, direct=False):
    base=f'{reel}/data/{reel}'
    def raw(n): return Path(lookup[n]).read_bytes() if direct else z.read(lookup[n])
    def opened(n): return Path(lookup[n]).open('rb') if direct else z.open(lookup[n])
    def doc(n): return json.loads(raw(n).decode('utf-8-sig'))
    p=f'{base}/review/f09_static_apply/{run}'
    report=doc(p+'/bridge_report.json'); comp=doc(f'{base}/davinci/{reel}_mvp_timeline_report.json')
    fcpxml=raw(f'{base}/davinci/{reel}_mvp_timeline.fcpxml')
    if report['run_id']!=run or not report['ok'] or not report['proof_export']['ok'] or not report['captions_only_export']['ok']:
        raise ValueError(f'not a successful exact run: {reel}')
    if sha(fcpxml)!=comp['output']['sha256'] or sha(fcpxml)!=report['phase6']['fcpxml_sha256']:
        raise ValueError(f'compiler identity mismatch: {reel}')
    import xml.etree.ElementTree as ET
    from fractions import Fraction
    nodes=ET.fromstring(fcpxml).findall('./library/event/project/sequence/spine/title')
    fps=comp['output']['fps']; W,H=comp['output']['width'],comp['output']['height']; total=comp['structure']['timeline_duration_frames']
    rows=comp['caption_authority']['execution']
    fonts={v['ordinal']:v for v in report['font_fits']}; sizes={v['ordinal']:v for v in report['size_fits']}; colors={v['ordinal']:v for v in report['color_fits']}
    positions={v['ordinal']:v for v in report['position_fits']}
    layout={v['id']:v for v in comp['caption_authority'].get('layout_fallbacks',[])}
    if not (len(rows)==len(nodes)==len(fonts)==len(sizes)==len(colors)==len(positions)==report['applied']):raise ValueError('incomplete caption reports')
    top=doc(f'{base}/analysis/{reel}_f09_bridge_top3.json')
    candidates={}
    for gid, profile in top['visual_proofs_by_profile'].items():
        candidates[gid]=[{'font':c['selected_recipe_px']['font_family'],'face':c['selected_recipe_px']['font_face']} for c in profile.get('top_three_combinations',[]) if c.get('integrated_status')=='rendered_provisional_complete_candidate' and c.get('selected_recipe_px')]
    items=[]
    def frame(s):return round(float(Fraction(s[:-1]))*fps)
    for n,(r,node) in enumerate(zip(rows,nodes),1):
        a=frame(node.get('offset')); b=a+frame(node.get('duration')); t=next(v.text or '' for v in node.iter('text-style'))
        f,s,c,pos=fonts[n],sizes[n],colors[n],positions[n]
        if (a,b,int(node.get('lane')),t)!=(r['start_frame'],r['end_frame'],r['lane'],r['text']) or f['text']!=t or s['text']!=t or c['text']!=t or pos['text']!=t:raise ValueError(f'caption identity mismatch {reel} {n}')
        l,bot,rr,top_y=f['final_bounds_lbrt']; x=(l+rr)/2/W;y=1-(bot+top_y)/2/H;w=(rr-l)/W;h=(top_y-bot)/H
        stale=False
        after,before,ratio=s.get('native_after_px'),s.get('native_before_px'),s.get('measured_scale')
        if after and before and ratio and abs(math.log(ratio))>math.log(1.15) and all(abs(v-b)<=max(2,.03*b) for v,b in zip(after,before)):stale=True
        if stale:
            # Reported glyph bounds are stale; use the observed target only as
            # an editor proposal. The actual MP4 remains the reference.
            q=s.get('source_target') or {}; box=q.get('bbox_xyxy_px') or q.get('source_bbox_xyxy_px')
            if box:
                l,top_y,rr,bot=box;x=(l+rr)/2/W;y=(top_y+bot)/2/H;w=(rr-l)/W;h=(bot-top_y)/H
        if not (all(math.isfinite(v) for v in [x,y,w,h]) and w>0 and h>0):raise ValueError(f'invalid native bounds {reel} {n}')
        status='Unverified size trial' if stale or s.get('post_measurement_error') else 'Fallback / uncertain' if f.get('font_evidence_uncertain') or f.get('assignment_status')!='matched' else 'Matched (not visual ACCEPT)'
        # Review triage, not a recalibration of confidence or an assertion of visual fidelity.
        reasons=[]; unknown=[]
        if stale or s.get('post_measurement_error'): reasons.append('Unverified native size trial')
        ratios=[s.get(k) for k in ('width_ratio_after','height_ratio_after')]
        if any(isinstance(v,(int,float)) and (v<.65 or v>1.45) for v in ratios): reasons.append('Material source size mismatch')
        if (pos.get('error_after_px') or 0)>max(12,.25*h*H): reasons.append('Material source position mismatch')
        lf=layout.get(r['id'])
        if lf and (lf.get('scale',1)<.75 or math.hypot(*lf.get('shift_px',[0,0]))>.06*min(W,H)):
            reasons.append('Compiler layout fallback with substantial shift/scale')
        if not r.get('visual_event_identity'): unknown.append('No source visual event')
        if not pos.get('source_target'): unknown.append('No measured source position')
        if f.get('font_evidence_uncertain') or f.get('assignment_status')!='matched': unknown.append('Font evidence uncertain')
        # A missing region cannot by itself prove that a caption should be deleted.
        # Ordinary one-liners with no material defect are optional checks, not mandatory edits.
        review={'reasons':reasons,'uncertainties':unknown,
                'sourceRegion':bool(pos.get('source_target') or s.get('source_target')),
                'sourceEvent':bool(r.get('visual_event_identity'))}
        items.append({'id':r['id'],'ordinal':n,'text':t,'start':a,'end':b,'lane':r['lane'],'visualIdentity':r.get('visual_event_identity'),'semanticIds':r.get('semantic_reference_ids',[]),'group':f['style_id'],'font':f['effective_font'],'face':f['effective_face'],'color':'#'+''.join(f'{v:02x}' for v in c['applied_fill_rgb']),'x':round(x,6),'y':round(y,6),'w':round(w,6),'h':round(h,6),'status':status,'sizeBasis':s['basis'],'review':review})
    # Each title receives at least one co-visible sample, not a new inferred OCR event.
    # Start with largest actual simultaneous sets, then fill uncovered titles.
    # Reuse actual sampled timestamps from the previous regression contact sheets.
    # The midpoint of every compiled caption was included in that regression.
    if direct:
        # The existing browser MP4 seek path supplies reference frames.
        # Select actual compiled windows, not a required historic sheet archive.
        frames=sorted({f for r in items for f in (r['start'],(r['start']+r['end']-1)//2,r['end']-1)})
    else:
        sheetbase=f'CONTACT_SHEETS/{reel}'
        sheetindex=doc(sheetbase+'/sheet_index.json')
        if sheetindex['after_run_id']!=run or sheetindex['reel']!=reel:raise ValueError('contact sheet identity mismatch')
        frame_refs={}
        rows_per_page=3 if H>W else 4
        for category, entries in sheetindex['sheets'].items():
            for i,entry in enumerate(entries):
                t=entry['requested_sec']; f=round(t*fps)
                if abs(f/fps-t)>1e-6 or not 0<=f<total or any(entry['frames'][col] is None for col in (0,2,4)):continue
                frame_refs.setdefault(f,(category,i//rows_per_page+1,i%rows_per_page,entry))
        frames=sorted(frame_refs)
    sets={}
    for f in frames:
        active=tuple(sorted((r['ordinal'] for r in items if r['start']<=f<r['end'])))
        if active: sets.setdefault(active,[]).append(f)
    remaining={i['ordinal'] for i in items}; samples=[]
    for active, fs in sorted(sets.items(),key=lambda x:(-len(x[0]),x[1][0])):
        if not remaining.intersection(active):continue
        f=fs[len(fs)//2]; members=sorted((items[n-1] for n in active),key=lambda r:(r['y'],r['x'],r['lane'],r['ordinal']))
        samples.append({'id':f'sample-{f}','frame':f,'roles':members});remaining.difference_update(active)
    if remaining:raise ValueError('uncovered titles')
    samples.sort(key=lambda s:s['frame']); patterns=[]
    for s in samples:
        # Never auto-edit samples. Reuse proposals are grouped only for review;
        # the editor can split a sample or merge compatible role counts.
        found=next((p for p in patterns if len(p['samples'][0]['roles'])==len(s['roles']) and all(close(a,b) for a,b in zip(p['samples'][0]['roles'],s['roles']))),None)
        if found:found['samples'].append(s)
        else:patterns.append({'id':f'p{len(patterns)+1:03}','name':('Single' if len(s['roles'])==1 else f'{len(s["roles"])}-element')+' · '+s['roles'][0]['text'],'samples':[s]})
    for name,src in [('original.mp4',f'{reel}/input/{reel}.mp4'),('black.mp4',p+'/captions_only_proof.mp4'),('applied.mp4',p+'/final_static_proof.mp4')]:
        with opened(src) as inp, (out/name).open('wb') as dst:shutil.copyfileobj(inp,dst)
    # Crop the exact original/AFTER black/AFTER applied columns from the
    # previous contact sheets. No new OCR or decode pass. Verify the three
    # MP4 fingerprints against the sheet index before reusing the frames.
    refs={}
    if not direct:
        from PIL import Image
        refs={}; cw,ch=(360,640) if H>W else (560,316)
        preview_size=(270,480) if H>W else (480,round(480*H/W))
        for col,name in [(0,'original.mp4'),(2,'black.mp4'),(4,'applied.mp4')]:
            if sha((out/name).read_bytes())!=sheetindex['columns'][col]['sha256']:raise ValueError('contact sheet MP4 fingerprint mismatch')
        # Include all exact timeline-frame reference timestamps, including
        # source-only gaps, so a missing pattern can be added from a known frame.
        # Open a page only once.
        from collections import defaultdict
        page_refs=defaultdict(list)
        for frame,(cat,page,row,entry) in frame_refs.items():page_refs[(cat,page)].append((frame,row,entry))
        for (cat,page),entries in page_refs.items():
            with Image.open(io.BytesIO(raw(f'{sheetbase}/{cat}_{page:03}.jpg'))) as im:
                if im.width!=36+5*cw+32:raise ValueError('unexpected contact sheet geometry')
                for frame,row,entry in entries:
                    refs[str(frame)]={}
                    for kind,col in [('source',0),('black',2),('applied',4)]:
                        x=18+col*(cw+8);y=104+row*(ch+38)+25
                        if y+ch>im.height:raise ValueError('unexpected contact sheet row geometry')
                        tile=im.crop((x,y,x+cw,y+ch));tile.thumbnail(preview_size);buf=io.BytesIO();tile.save(buf,format='JPEG',quality=84)
                        meta=entry['frames'][col]
                        refs[str(frame)][kind]={'jpeg':'data:image/jpeg;base64,'+base64.b64encode(buf.getvalue()).decode('ascii'),'pts':meta['pts_sec'],'frame':meta['frame_index']}
    from coupling import couple
    legacy_patterns=patterns
    lifecycle_key=f'{base}/analysis/{reel}_caption_lifecycle_authority.json'
    timeline_key=f'{base}/planning/{reel}_generic_edit_commands.json'
    if direct and (sha(raw(lifecycle_key))!=comp['inputs']['caption_lifecycle_sha256'] or sha(raw(timeline_key))!=comp['inputs']['generic_sha256']):
        raise ValueError('exact lifecycle or timeline changed since compile')
    lifecycle=doc(lifecycle_key)
    timeline=doc(timeline_key)['timeline']
    patterns, occurrences=couple(items,lifecycle,timeline,frames,fps,close)
    # The existing candidate evidence supplies a real family/face inventory subset.
    inventory={k:set(v) for k,v in (installed_fonts or {}).items()}
    for r in items+[c for cs in candidates.values() for c in cs]:inventory.setdefault(r['font'],set()).add(r['face'])
    inventory={k:sorted(v) for k,v in sorted(inventory.items())}
    identity={'reel':reel,'run':run,'fcpxmlSha256':sha(fcpxml),'bridgeReportSha256':sha(raw(p+'/bridge_report.json'))}
    return {'identity':identity,'fps':fps,'width':W,'height':H,'total':total,'patterns':patterns,'legacyPatterns':legacy_patterns,'fontInventory':inventory,'installedFontFamilies':sorted(installed_fonts or {}),'installedFontFaces':{k:sorted(v) for k,v in (installed_fonts or {}).items()},'candidates':candidates,'count':len(items),'sampleCount':len(occurrences),'refs':refs}

def scan_installed(root, with_names=False):
    import os, sys
    if os.name!='nt':return ({},{}) if with_names else {}
    sys.path.insert(0,str(root/'scripts'/'analysis'))
    from detect_caption_font_candidates import enumerate_font_files, font_faces_from_path
    roots=[Path(os.environ['WINDIR'])/'Fonts']
    if os.environ.get('LOCALAPPDATA'):roots.append(Path(os.environ['LOCALAPPDATA'])/'Microsoft'/'Windows'/'Fonts')
    paths,_=enumerate_font_files(roots,0);inventory={};local_names={};ambiguous=set()
    for path in paths:
        for f in font_faces_from_path(path):
            if f.get('installed_on_windows'):
                family,face=f['family'],f['face'];inventory.setdefault(family,set()).add(face)
                names=list(dict.fromkeys(n for n in (f.get('postscript_name'),f.get('full_name')) if n))
                if names:
                    key=(family,face)
                    entry={'names':names,'weight':f.get('weight_class',400),'italic':bool(f.get('italic'))}
                    previous=local_names.setdefault(family,{}).get(face)
                    if previous is not None and previous!=entry:ambiguous.add(key)
                    local_names[family][face]=entry
    for family,face in ambiguous:local_names[family].pop(face,None)
    print('Local font families:',len(inventory))
    return (inventory,local_names) if with_names else inventory

def direct_artifacts(root,reel,run):
    """Existing completed run only; no latest-directory search or OCR."""
    from refresh_cached_editor import read_json
    if not reel or not run or Path(reel).name!=reel or Path(run).name!=run:
        raise ValueError('exact Reel and run ID required')
    command=read_json(root/'.agent'/'commands'/'completed'/(run+'.json'))
    if command['run_id']!=run or command['task']!='VC_FINAL_STATIC_V1' or command['payload']['reel_id']!=reel:
        raise ValueError('not the selected combined static run')
    base=root/'data'/reel; review=base/'review'/'f09_static_apply'/run
    report=read_json(review/'bridge_report.json')
    if report['run_id']!=run or not report['ok'] or report.get('static_template_application'):
        raise ValueError('source review needs an original successful combined static run')
    for key,name in [('proof_export','final_static_proof.mp4'),('captions_only_export','captions_only_proof.mp4')]:
        proof=report[key];file=review/name
        if not proof['ok'] or proof['run_id']!=run or (root/proof['path']).resolve()!=file.resolve() or file.stat().st_size!=proof['bytes']:
            raise ValueError('source proof export mismatch: '+name)
    if report['proof_export']['timeline_unique_id']!=report['captions_only_export']['source_timeline_unique_id']:
        raise ValueError('source full and captions-only exports refer to different timelines')
    # The archive and direct paths share the existing model builder.
    paths=[base/'analysis'/f'{reel}_f09_bridge_top3.json',base/'analysis'/f'{reel}_caption_lifecycle_authority.json',base/'planning'/f'{reel}_generic_edit_commands.json',base/'davinci'/f'{reel}_mvp_timeline.fcpxml',base/'davinci'/f'{reel}_mvp_timeline_report.json',review/'bridge_report.json',review/'final_static_proof.mp4',review/'captions_only_proof.mp4',root/'input'/f'{reel}.mp4']
    return {f'{reel}/'+p.relative_to(root).as_posix():p for p in paths}


def main():
    ap=argparse.ArgumentParser();ap.add_argument('--regression',type=Path);ap.add_argument('--reel');ap.add_argument('--run');ap.add_argument('--out',required=True,type=Path);ap.add_argument('--root',type=Path);a=ap.parse_args()
    direct=bool(a.reel or a.run)
    if direct and (not a.reel or not a.run or not a.root or a.regression) or not direct and not a.regression:
        ap.error('Use --regression or --root --reel --run')
    if a.root:
        import sys
        a.root=a.root.resolve();sys.path.insert(0,str(a.root))
    installed_fonts,local_names=scan_installed(a.root,with_names=True) if a.root else ({},{})
    a.out.mkdir(parents=True,exist_ok=False)
    template=Path(__file__).with_name('pattern_editor.html').read_text(encoding='utf-8')
    links=[]
    def emit(reel,run,z,lookup):
        out=a.out/reel;out.mkdir();data=build(z,lookup,reel,run,out,installed_fonts,direct=direct);data['reviewId']=a.out.name;data['localFontNames']=local_names
        if direct:
            from refresh_cached_editor import verified_seed
            data['templateSeed']=verified_seed(a.root,data,out/'original.mp4')
        (out/'index.html').write_text(template.replace('__VC_DATA__',json.dumps(data,ensure_ascii=True).replace('<','\\u003c')),encoding='utf-8')
        (out/'review_identity.json').write_text(json.dumps(data['identity'],indent=2),encoding='utf-8')
        links.append(f'<a href="{reel}/index.html">{reel} · {data["count"]} captions · {len(data["patterns"])} proposed patterns · {data["sampleCount"]} samples</a>')
        print(reel,data['count'],len(data['patterns']),data['sampleCount'],run)
    if direct:
        emit(a.reel,a.run,None,direct_artifacts(a.root,a.reel,a.run))
    else:
        with zipfile.ZipFile(a.regression) as z:
            lookup={n.replace('\\','/'):n for n in z.namelist()}
            for reel,run in RUNS.items():emit(reel,run,z,lookup)
    (a.out/'index.html').write_text('<!doctype html><meta charset="utf-8"><title>Video Cloner · Pattern Lab</title><style>body{background:#12151a;color:#eee;font:18px system-ui;max-width:780px;margin:80px auto}a{display:block;color:#a6d9cd;background:#242a32;padding:20px;margin:14px 0;border-radius:8px;text-decoration:none}p{color:#aab3c0}</style><h1>Visual Pattern Editor</h1><p>Exact source review · no Resolve mutation</p>'+''.join(links),encoding='utf-8')
if __name__=='__main__':main()
