"""Apply a content-bound static plan on a fresh target project.

Uses the accepted native graph/writer/effects/export mechanisms. Never calls
exact-source replay on a different video or mutates a reference timeline.
"""
from pathlib import Path
import copy
import math
import sys
import traceback


MODULE_DIR=Path(__file__).resolve().parent


def _measure_glyph_pair(text, op, frame, W, H, seed, native, f09, writer):
    """Measure both texts at one seed. Retry invalid DoD once, not the font.

    Use the centered probe size already used by F09's native font resolver.
    Never reuse a previous caption's bounds or mix measurements across seeds.
    """
    target=op['resolved_text']; sample=op['reference_sample_text']
    a=op['resolved_appearance']; attempts=[]
    probe=min(seed*.75,.02,.8/max(1,len(target),len(sample)))
    for i,size in enumerate((seed,probe)):
        row={'size':size,'frame':frame,'attempt':i+1,'stage':'target'}
        attempts.append(row)
        if i:
            # Re-materialize the exact approved face at a safe centered size.
            writer(text,{'StyledText':target,'Center':[.5,.5],'Size':size,
                         'Font':a['font'],'Style':op['native_face']})
        try:
            target_bounds=f09._native_text_rect(text,frame,W,H)
            row['target_bounds_lbrt']=list(target_bounds)
            row['stage']='reference_sample'
            try:
                writer(text,{'StyledText':sample})
                sample_bounds=f09._native_text_rect(text,frame,W,H)
                row['reference_bounds_lbrt']=list(sample_bounds)
            finally:
                writer(text,{'StyledText':target})
        except ValueError as exc:
            if str(exc) not in ('empty_full_frame_or_invalid_native_bounds','unexpected_native_bounds'):
                raise
            row['error']=str(exc)
            if i:
                raise RuntimeError(f"native glyph measurement failed for caption {op['ordinal']} "
                                   f"{target!r}, {a['font']} / {op['native_face']}: {attempts!r}") from exc
            continue
        row['stage']='measured'
        tw,th=native._extent(target_bounds); rw,rh=native._extent(sample_bounds)
        return size,tw,th,rw,rh,attempts


def _new_measured_text(item, op, plan, native, flash, f09, canary, *, geometry_mode=None):
    """The accepted _new_text seed, with a target-content glyph measurement.

    Do not copy the reference word's width onto a differently sized word.
    Only the width/height binding differs from the accepted native seed.
    """
    req=native._require; writer=canary._set_static_style
    canvas=plan['target']['canvas']; W,H=canvas['width'],canvas['height']
    source=plan['reference']['canvas']; SW,SH=source['width'],source['height']
    op=copy.deepcopy(op); a=op['resolved_appearance']
    comp,_=flash.get_or_create_comp(item)
    req(comp is not None,'new caption comp unavailable')
    out=flash.find_tool(comp,'MediaOut')
    bg=flash.safe_call(comp,'AddTool','Background',-32768,-32768,default=None)
    text=flash.safe_call(comp,'AddTool','TextPlus',-32768,-32768,default=None)
    merge=flash.safe_call(comp,'AddTool','Merge',-32768,-32768,default=None)
    req(all(x is not None for x in (out,bg,text,merge)),'new caption tools unavailable')
    for src,dst,inp in ((bg,merge,'Background'),(text,merge,'Foreground'),(merge,out,'Input')):
        req(flash.connect_tool(src,dst,inp).get('ok') is True,'new caption connection failed')
    writer(bg,{'UseFrameFormatSettings':1,'TopLeftAlpha':0.})
    seed=min(.035,.65/max(1,len(op['reference_sample_text']),len(op['resolved_text'])))
    writer(text,{'StyledText':op['resolved_text'],'Font':a['font'],'Style':op['native_face'],
                 'UseFrameFormatSettings':1,'Center':[.5,.5],'Size':seed,'Enabled1':1.,'Alpha1':1.,'Enabled2':0.,'Enabled3':0.,**native._rgb(a['color'],1)})
    writer(merge,{'Blend':1.,'Size':1.})
    if op.get('synthetic_italic'):
        writer(text,{'CharacterShearX':.25})
    frame=int((comp.GetAttrs() or {}).get('COMPN_RenderStart',0))+(op['end_frame']-op['start_frame'])//2
    seed,tw,th,rw,rh,measurement_attempts=_measure_glyph_pair(
        text,op,frame,W,H,seed,native,f09,writer)
    # The reference aspect is measured against its actual sample glyph ratio.
    # Guard against uncertain OCR or source-region boxes implying extreme stretch.
    if geometry_mode in ('source_box','source_build'):
        # Same-source correction: preserve the editor's exact box. For a
        # growing phrase, use the same measured ratio and width cap as Canvas.
        req((W,H)==(SW,SH),'exact-source geometry canvas mismatch')
        raw_stretch=(a['w']*SW/(a['h']*SH))/(rw/rh)
        stretch=raw_stretch
        wanted_h=a['h']*H
        wanted_w=a['w']*W
        fit=1.
        if geometry_mode=='source_build':
            wanted_w*= (tw/th)/(rw/rh)
            fit=min(1.,2*min(a['x'],1-a['x'])*W*.97/wanted_w)
        req(fit>0 and wanted_w>0 and wanted_h>0,'invalid source temporal geometry')
    else:
        req(geometry_mode is None,'unknown caption geometry mode')
        raw_stretch=(a['w']*SW/(a['h']*SH))/(rw/rh)
        stretch=min(2.,max(.5,raw_stretch))
        wanted_h=a['h']*H; wanted_w=wanted_h*(tw/th)*stretch
        limit_w=2*min(a['x']-.015,.985-a['x'])*W
        limit_h=2*min(a['y']-.015,.985-a['y'])*H
        for other in plan['operations']:
            if other['ordinal']==op['ordinal'] or other['start_frame']>=op['end_frame'] or op['start_frame']>=other['end_frame']:continue
            b=other['resolved_appearance']
            if abs(a['y']-b['y']) < (a['h']+b['h'])/2+.006:
                limit_w=min(limit_w,(abs(a['x']-b['x'])-.008)*W)
        req(min(limit_w,limit_h)>0,'insufficient target composition space')
        # Uniformly scale down if necessary, never squeeze a long word into the
        # original short word's rectangle. Account for the rotated outer box.
        angle=math.radians(a['angle']); c,s=abs(math.cos(angle)),abs(math.sin(angle))
        fit=min(1.,limit_w/(wanted_w*c+wanted_h*s),limit_h/(wanted_h*c+wanted_w*s))
        req(fit>=.35,'target phrase cannot fit the observed composition readably')
    a['w']=wanted_w*fit/W; a['h']=wanted_h*fit/H
    op['editor_changes'].update(w=a['w'],h=a['h'])
    factor=math.sqrt((a['w']*W/tw)*(a['h']*H/th))
    writer(text,{'Size':seed*factor})
    result=native._apply_one(item,op,canvas,flash,f09,writer,canary)
    result['target_fit']={'reference_sample_native_px':[rw,rh],'target_glyph_native_px':[tw,th],
                          'reference_stretch':raw_stretch,'applied_stretch':stretch,
                          'measurement_attempts':measurement_attempts,
                          'uniform_fit':fit,'resolved_appearance':a,
                          'reference_pattern_id':op['pattern_id'],'target_word_ids':op['target_word_ids']}
    return result


def run(resolve,context):
    command=context['command']; run_id=context['run_id']; payload=command['payload']
    root=Path(payload['repository_root']).resolve()
    if str(root) not in sys.path:sys.path.insert(0,str(root))
    from video_cloner.static_template import load_template, load_json, sha
    from video_cloner.cross_source_template import bind
    from resolve_workspace.modules import vc_static_template_apply as native
    from resolve_workspace.modules import vc_final_static as final
    req=native._require
    req(command['task']=='VC_CROSS_SOURCE_STATIC_V1' and command['mode']=='cross_source_static_apply' and command['run_id']==run_id,'cross-source command identity')
    phase6=final._load('vc_cross_phase6','video_cloner_phase6_textplus_application.py')
    f09=final._load('vc_cross_f09','vc_f09_apply_selected.py')
    flash=final._load('vc_cross_flash','advanced_transition_flash_application_v1.py')
    canary=final._load('vc_cross_canary','oss002_sub008_production_canary.py')
    result={'ok':False,'run_id':run_id,'failed_stage':'input_identity','native_results':[],'static_only':True}
    try:
        files={}
        for label, identity in payload['files'].items():
            path=(root/identity['path']).resolve(); path.relative_to(root)
            req(path.is_file() and sha(path)==identity['sha256'],f'{label} changed after queue')
            files[label]=path
        doc=load_template(files['template']); transcript=load_json(files['transcript']); plan=load_json(files['plan'])
        target=plan['target']; canvas=target['canvas']; W,H,fps,total=(canvas[k] for k in ('width','height','fps','frames'))
        # Recompute the immutable target bindings from the exact template and
        # target transcript, independently of any saved reference occurrence IDs.
        expected=bind(doc,transcript,target_sha256=sha(files['raw']),template_sha256=sha(files['template']),transcript_sha256=sha(files['transcript']),target_canvas=canvas,start_seconds=target['source_interval_seconds'][0],end_seconds=target['source_interval_seconds'][1],background=target['background'],intent=load_json(files['intent']) if 'intent' in files else None,intent_sha256=sha(files['intent']) if 'intent' in files else None)
        req(plan==expected,'target plan does not match verified inputs')
        req(sha(files['proof_source'])!=doc['source']['sha256'],'target proof is reference source')
        result['reference']=plan['reference']; result['target']=target
        if 'semantic_summary' in plan: result['semantic_summary']=plan['semantic_summary']
        result['target_proof_sha256']=sha(files['proof_source'])
        result['deferred_reference_patterns']=plan['deferred_reference_patterns']
        result['unresolved_reference_operations']=plan['unresolved_reference_operations']
        states={o['ordinal']:copy.deepcopy(o) for o in plan['operations']}
        req(len(states)==len(plan['operations']) and states,'target caption identity collision')
        families={o['resolved_appearance']['font'] for o in states.values()}
        result['failed_stage']='font_preflight'
        inventory,source=native._live_font_inventory(resolve,{},families)
        result['font_inventory_source']=source; result['font_inventory']=inventory
        for op in states.values():
            a=op['resolved_appearance']; face,synthetic=native._format_resolution(a,inventory)
            req(face is not None and face in inventory.get(a['font'],{}),f'exact native family/face unavailable: {a["font"]} / {a["face"]}')
            op['native_face']=face
            if synthetic:op['synthetic_italic']=True
        result['failed_stage']='project_setup'
        setup={}; result['project_setup']=setup
        project_name=payload['expected_project']; timeline_name=payload['target_timeline_name']
        final._create_project(resolve,project_name,W,H,fps,setup)
        manager=resolve.GetProjectManager(); project=manager.GetCurrentProject(); pool=project.GetMediaPool()
        req(project.GetName()==project_name,'new project identity mismatch')
        req(resolve.OpenPage('edit') is not False,'edit page unavailable')
        result['failed_stage']='target_import'
        # Import the existing compiler's V1/A1-only output. Native carriers
        # replace the need for Basic Title placeholders on this new-source path.
        returned=pool.ImportTimelineFromFile(str(files['fcpxml']),{'timelineName':timeline_name})
        matches=[t for t in phase6._timelines(project) if t and t.GetName()==timeline_name]
        req(len(matches)==1,'target timeline import identity mismatch')
        timeline=matches[0]; uid=str(timeline.GetUniqueId())
        req(uid and (returned in (None,False,True) or phase6._same_timeline(returned,timeline)),'target import returned different timeline')
        req(project.SetCurrentTimeline(timeline) is True,'target timeline activation failed')
        final._require_format(timeline,W,H,fps)
        row={'timeline_start':0,'source_start':0,'duration':total}
        xml_contract={'timeline_name':timeline_name,'fps':fps,'duration_frames':total,'proxy':files['video'],'audio':files['audio'],'cuts':[dict(row,name='VC Target Footage')],'audio_rows':[dict(row,name='VC Source Audio')],'titles':[],'title_lanes':[],'flash_handoffs':[]}
        validation=phase6.validate_target(timeline,xml_contract)
        result['phase6']={'project_name':project_name,'target':validation}
        result.update(derivative_timeline=timeline_name,derivative_unique_id=uid)
        base=validation['snapshot']['video_track_count']; timeline_start=int(timeline.GetStartFrame())
        result['failed_stage']='native_carrier_insert'
        while int(timeline.GetTrackCount('video'))<base+max(o['rank'] for o in states.values()):
            req(timeline.AddTrack('video') is True,'target caption track creation failed')
        neutral=phase6._neutral_flash_carrier(pool,timeline,max(o['end_frame']-o['start_frame'] for o in states.values()))
        result['carrier_batches']=[]
        for rank in sorted({o['rank'] for o in states.values()}):
            batch=[{'name':f'VC_F09_CAP_{o["ordinal"]:03d}','start_frame':timeline_start+o['start_frame'],'duration_frames':o['end_frame']-o['start_frame'],'ordinal':o['ordinal']} for o in states.values() if o['rank']==rank]
            insertion=flash.append_flash_carriers(pool,timeline,neutral,batch,base+rank)
            result['carrier_batches'].append({k:v for k,v in insertion.items() if k!='assigned'})
            req(insertion.get('ok') is True,'target carrier insertion failed')
        items=native._carrier_map(timeline,flash,result,states)
        result['carrier_clips_inserted']=len(items)
        result['failed_stage']='native_caption_apply'
        for n,op in sorted(states.items()):
            req(flash.item_track_index(timeline,items[n])==base+op['rank'],'target physical layer mismatch')
            result['active_caption']={'ordinal':n,'text':op['resolved_text'],'font':op['resolved_appearance']['font'],
                                      'face':op['native_face'],'start_frame':op['start_frame'],'end_frame':op['end_frame']}
            row=_new_measured_text(items[n],op,plan,native,flash,f09,canary)
            result['native_results'].append(row)
            req(row['status']=='applied',f'target caption {n} has unresolved native appearance')
        result.pop('active_caption',None)
        native._carrier_map(timeline,flash,result,states)
        before=validation['snapshot']; after=phase6.timeline_snapshot(timeline)
        base_items=[i for i in after['items'] if i['track_type']=='audio' or i['track_index']<=base]
        req(base_items==before['items'] and after['unique_id']==before['unique_id'] and after['start_frame']==before['start_frame'] and after['end_frame']==before['end_frame'],'target base footage/timing changed during application')
        result['base_untouched']=True; result['applied']=len(items)
        result['semantic_words_bound']=len(plan['target_words'])
        req(manager.SaveProject() is True,'target project save failed')
        result['native_ok']=True
        result['failed_stage']='proof_export'
        contract={'fcpxml':files['fcpxml'],'xml':xml_contract}
        proof={'ok':False,'run_id':run_id}; result['proof_export']=proof
        try:final._export_proof(resolve,command,result,contract,proof)
        except Exception as exc:proof['error']=f'{type(exc).__name__}: {exc}'
        result['captions_only_export']=final._caption_proof_result(resolve,command,result,contract)
        isolated=result['captions_only_export']
        result['ok']=bool(proof['ok'] and isolated['ok'] and isolated.get('cleanup')=='temporary_timeline_deleted' and not isolated.get('cleanup_error'))
        if result['ok']:result['failed_stage']=None
        result['visual_acceptance']='owner review required; no pixel validation claim'
    except Exception as exc:
        result['error']=f'{type(exc).__name__}: {exc}'; result['traceback']=traceback.format_exc()
    finally:
        try:resolve.OpenPage('edit')
        except Exception:pass
    return result
