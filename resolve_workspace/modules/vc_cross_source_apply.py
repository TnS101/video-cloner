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


def _seed_measured_text(item, op, plan, native, flash, f09, canary):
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
    native._set_tracking(text,a,frame,flash,writer)
    seed,tw,th,rw,rh,measurement_attempts=_measure_glyph_pair(
        text,op,frame,W,H,seed,native,f09,writer)
    return op,text,seed,tw,th,rw,rh,measurement_attempts


def _reference_stretch(a,raw):
    # Legacy measured source recipes retain the old OCR uncertainty clamp.
    # Explicit V9.1 axis transforms are intentional and must not be flattened.
    if 'fontStretchY' in a:
        if not math.isfinite(raw) or not .04<=raw<=25:
            raise ValueError('explicit glyph axis transform outside native fit range')
        return raw
    return min(2.,max(.5,raw))


def _finish_measured_text(item, prepared, plan, native, flash, f09, canary, *, geometry_mode=None, composition=None):
    req=native._require; writer=canary._set_static_style
    canvas=plan['target']['canvas']; W,H=canvas['width'],canvas['height']
    source=plan['reference']['canvas']; SW,SH=source['width'],source['height']
    op,text,seed,tw,th,rw,rh,measurement_attempts=prepared
    a=op['resolved_appearance']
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
            if 'fontSize' in a:
                wanted_h*=th/rh; wanted_w*=th/rh
            fit=min(1.,2*min(a['x'],1-a['x'])*W*.97/wanted_w)
        req(fit>0 and wanted_w>0 and wanted_h>0,'invalid source temporal geometry')
    elif composition is not None:
        req(geometry_mode is None,'composition fit is cross-source only')
        raw_stretch=(a['w']*SW/(a['h']*SH))/(rw/rh)
        stretch=composition.get('horizontal_stretch',_reference_stretch(a,raw_stretch))
        wanted_w,wanted_h=composition['width_px'],composition['height_px']
        fit=composition['uniform_fit']
        a['x'],a['y']=composition['center_normalized']
    else:
        req(geometry_mode is None,'unknown caption geometry mode')
        raw_stretch=(a['w']*SW/(a['h']*SH))/(rw/rh)
        stretch=_reference_stretch(a,raw_stretch)
        wanted_h=a['h']*H*(th/rh if 'fontSize' in a else 1.); wanted_w=wanted_h*(tw/th)*stretch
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
    if composition is not None:op['editor_changes'].update(x=a['x'],y=a['y'])
    factor=math.sqrt((a['w']*W/tw)*(a['h']*H/th))
    writer(text,{'Size':seed*factor})
    # Blur expressed in reference source pixels; transfer relative to frame height.
    if a.get('blurPx',0)>0 and H!=SH:
        a['blurPx']=float(a['blurPx'])*H/SH
        op['editor_changes']['blurPx']=a['blurPx']
    result=native._apply_one(item,op,canvas,flash,f09,writer,canary)
    result['target_fit']={'reference_sample_native_px':[rw,rh],'target_glyph_native_px':[tw,th],
                          'reference_stretch':raw_stretch,'applied_stretch':stretch,
                          'measurement_attempts':measurement_attempts,
                          'uniform_fit':fit,'resolved_appearance':a,
                          'reference_pattern_id':op['pattern_id'],'target_word_ids':op['target_word_ids']}
    if composition is not None:result['target_fit']['composition']=composition
    return result


def _new_measured_text(item, op, plan, native, flash, f09, canary, *, geometry_mode=None):
    # Exact-source V4 and independent cross-source captions retain their
    # original geometry policy. Only co-visible / growing groups use reflow.
    prepared=_seed_measured_text(item,op,plan,native,flash,f09,canary)
    return _finish_measured_text(item,prepared,plan,native,flash,f09,canary,geometry_mode=geometry_mode)


def _overlap_time(a,b):
    return a['start_frame']<b['end_frame'] and b['start_frame']<a['end_frame']


def _needs_group_layout(ops):
    return (any(_overlap_time(a,b) for i,a in enumerate(ops) for b in ops[i+1:])
            or any(len(o.get('visible_target_word_ids',[]))>len(o['target_word_ids']) for o in ops))


def _outer_extent(w,h,angle):
    c=abs(math.cos(math.radians(angle))); s=abs(math.sin(math.radians(angle)))
    return w*c+h*s,h*c+w*s


def _group_layout(ops, metrics, source, target):
    """Retarget one composition using measured native glyphs, in pixel space.

    Keep its reference anchor, relative alignment and physical gaps rather than
    copying independent normalized centers onto a differently shaped canvas.
    Reflow only evidence-backed, temporally co-visible separated roles. A slot
    reserves space for its longest visible state, and all states share one fit.
    No subject tracking, automatic occlusion, or creative repositioning.
    """
    W,H=target['width'],target['height']; SW,SH=source['width'],source['height']
    scale=H/SH
    rows={}; slots={}
    for op in ops:
        n=op['ordinal']; a=op['resolved_appearance']; tw,th,rw,rh=metrics[n]
        if not all(math.isfinite(v) and v>0 for v in (tw,th,rw,rh,a['w'],a['h'])):
            raise ValueError(f'invalid composition glyph metrics: {n}')
        stretch=_reference_stretch(a,(a['w']*SW/(a['h']*SH))/(rw/rh))
        h=a['h']*H*(th/rh if 'fontSize' in a else 1.); w=h*(tw/th)*stretch
        ref=_outer_extent(a['w']*SW*scale,a['h']*H,a['angle'])
        outer=_outer_extent(w,h,a['angle'])
        r={'op':op,'role':op['role_id'],'reference_center':[a['x']*SW*scale,a['y']*H],
           'reference_extent':ref,'extent':outer,'glyph':[w,h]}
        rows[n]=r;slots.setdefault(r['role'],[]).append(r)
    def bounds(entries,center,extent,axis):
        return (min(r[center][axis]-r[extent][axis]/2 for r in entries),
                max(r[center][axis]+r[extent][axis]/2 for r in entries))
    all_rows=list(rows.values())
    ref_bounds=[bounds(all_rows,'reference_center','reference_extent',axis) for axis in (0,1)]
    anchor=[sum(ref_bounds[0])/2/(SW*scale)*W,sum(ref_bounds[1])/2]
    # Within each visual slot, retain the observed stable center/leading/trailing
    # edge if the source states align. Otherwise keep their individual offsets.
    # A two-pixel source rounding allowance (or 0.5% of the source short edge)
    # is only for identifying alignment, not an acceptance threshold.
    tolerance=max(2.,.005*min(SW,SH))*scale
    origins={}; slot_ref={}; alignment={}
    for rid, states in slots.items():
        origins[rid]=[];slot_ref[rid]=[];alignment[rid]=[]
        for axis in (0,1):
            lo,hi=bounds(states,'reference_center','reference_extent',axis)
            origin=(lo+hi)/2;slot_ref[rid].append(origin);origins[rid].append(origin)
            # Center preferred on ties: don't guess a left/right anchor from
            # a single state or from equally sized samples.
            candidates=[]
            for k in (0.,-.5,.5):
                values=[r['reference_center'][axis]+k*r['reference_extent'][axis] for r in states]
                candidates.append((max(values)-min(values),k,sum(values)/len(values)))
            spread,k,common=min(candidates,key=lambda v:v[0])
            use_common=len(states)>1 and spread<=tolerance
            alignment[rid].append(('center' if k==0 else 'leading' if k<0 else 'trailing') if use_common else 'observed')
            for r in states:
                c=r['reference_center'][axis]
                if use_common:c=common-k*r['extent'][axis]
                r.setdefault('offset',[]).append(c-origin)
    edges=[{},{}]; relations=[]
    for i,a in enumerate(all_rows):
        for b in all_rows[i+1:]:
            if not _overlap_time(a['op'],b['op']):continue
            if a['role']==b['role']:
                raise ValueError('simultaneous states of one visual slot are unsupported')
            gaps=[abs(a['reference_center'][axis]-b['reference_center'][axis])-(a['reference_extent'][axis]+b['reference_extent'][axis])/2 for axis in (0,1)]
            # The physical source boxes, including rotation, must provide a
            # separating direction. No inference of intended overlapping art.
            axis=max(range(2),key=lambda j:gaps[j])
            if gaps[axis]<-1e-6:
                raise ValueError(f"ambiguous reference overlap: {a['op']['ordinal']}/{b['op']['ordinal']}")
            first,second=sorted((a,b),key=lambda r:r['reference_center'][axis])
            key=first['role'],second['role']
            gap=max(0.,gaps[axis])
            distance=first['offset'][axis]-second['offset'][axis]+(first['extent'][axis]+second['extent'][axis])/2+gap
            edges[axis][key]=max(edges[axis].get(key,-math.inf),distance)
            relations.append((axis,first,second,gap))
    # For A / B / C on one row, A-C's observed gap includes the old width
    # of B. Preserving that gap as well as both adjacent gaps would leave
    # unnecessary space when B becomes shorter. Keep direct non-overlap,
    # but preserve the actual gap only for adjacent edges of the ordering.
    def intermediate_path(axis,first,second):
        pending=[b for a,b in edges[axis] if a==first and b!=second]
        seen=set()
        while pending:
            rid=pending.pop()
            if rid==second:return True
            if rid in seen:continue
            seen.add(rid);pending.extend(b for a,b in edges[axis] if a==rid)
        return False
    gaps=[{},{}]; checks=[]
    for axis,first,second,gap in relations:
        key=first['role'],second['role']
        required=0. if intermediate_path(axis,*key) else gap
        distance=first['offset'][axis]-second['offset'][axis]+(first['extent'][axis]+second['extent'][axis])/2+required
        gaps[axis][key]=max(gaps[axis].get(key,-math.inf),distance)
        checks.append((axis,first,second,gap,required))
    edges=gaps
    # A small directed set of measured separation constraints is sufficient
    # for the supported horizontal/vertical/diagonal compositions. Preserve
    # each connected row/column's center while reflowing its edges.
    for axis,constraints in enumerate(edges):
        remaining={v for edge in constraints for v in edge}
        while remaining:
            comp={min(remaining)}
            while True:
                connected=comp|{v for edge in constraints if comp.intersection(edge) for v in edge}
                if connected==comp:break
                comp=connected
            remaining-=comp
            positions={}
            while len(positions)<len(comp):
                ready=[rid for rid in sorted(comp) if rid not in positions and all(a in positions for a,b in constraints if b==rid)]
                if not ready:raise ValueError('conflicting reference role separation')
                for rid in ready:
                    parents=[positions[a]+d for (a,b),d in constraints.items() if b==rid]
                    positions[rid]=max(parents) if parents else slot_ref[rid][axis]
            source_rows=[r for rid in comp for r in slots[rid]]
            ref_lo,ref_hi=bounds(source_rows,'reference_center','reference_extent',axis)
            lo=min(positions[r['role']]+r['offset'][axis]-r['extent'][axis]/2 for r in source_rows)
            hi=max(positions[r['role']]+r['offset'][axis]+r['extent'][axis]/2 for r in source_rows)
            shift=(ref_lo+ref_hi-lo-hi)/2
            for rid in comp:origins[rid][axis]=positions[rid]+shift
    for r in all_rows:r['center']=[origins[r['role']][axis]+r['offset'][axis] for axis in (0,1)]
    target_bounds=[bounds(all_rows,'center','extent',axis) for axis in (0,1)]
    center=[sum(b)/2 for b in target_bounds]
    size=[hi-lo for lo,hi in target_bounds]
    # On a reflowed axis preserve the composition envelope anchor; on an
    # unconstrained axis retain the main reference glyph's alignment. A
    # centered headline should not drift sideways just because a smaller
    # off-center detail becomes shorter. For a growing slot, preserve the
    # observed leading/trailing edge when that is the stable alignment.
    primary=max(all_rows,key=lambda r:r['reference_extent'][0]*r['reference_extent'][1])
    anchor_kind=[]
    for axis in (0,1):
        if edges[axis]:
            anchor_kind.append('composition_envelope')
            continue
        align=alignment[primary['role']][axis]
        k={'leading':-.5,'trailing':.5}.get(align,0.)
        original=primary['reference_center'][axis]+k*primary['reference_extent'][axis]
        anchor[axis]=original*W/(SW*scale) if axis==0 else original
        center[axis]=primary['center'][axis]+k*primary['extent'][axis]
        anchor_kind.append('primary_'+(align if align in ('leading','trailing') else 'center'))
    # Common scale for the entire composition (and every progressive state).
    # Translate only as much as necessary to stay within the existing margin.
    fit=min(1.,W*.97/size[0],H*.97/size[1])
    if not math.isfinite(fit) or fit<.35:raise ValueError('target composition cannot fit readably')
    placed=[min(dim*.985-(hi-c)*fit,max(dim*.015-(lo-c)*fit,a))
            for dim,(lo,hi),c,a in zip((W,H),target_bounds,center,anchor)]
    for r in all_rows:r['final_center']=[placed[axis]+(r['center'][axis]-center[axis])*fit for axis in (0,1)]
    evidence=[]
    for axis,a,b,gap,required in checks:
        actual=b['final_center'][axis]-a['final_center'][axis]-(a['extent'][axis]+b['extent'][axis])*fit/2
        if actual+1e-6<required*fit:raise ValueError('composition separation constraint not satisfied')
        evidence.append({'ordinals':[a['op']['ordinal'],b['op']['ordinal']],'axis':'x' if axis==0 else 'y',
                         'reference_gap_target_px':gap,'required_gap_px':required*fit,'resolved_gap_px':actual})
    result={n:{'center_normalized':[r['final_center'][0]/W,r['final_center'][1]/H],
               'width_px':r['glyph'][0],'height_px':r['glyph'][1],'uniform_fit':fit,
               'slot_alignment':alignment[r['role']]}
            for n,r in rows.items()}
    report={'group_id':ops[0]['target_group_id'],'ordinals':list(rows),'reference_anchor_normalized':[anchor[0]/W,anchor[1]/H],
            'resolved_anchor_normalized':[placed[0]/W,placed[1]/H],'anchor_kind':anchor_kind,'uniform_fit':fit,'separation':evidence,'layout':result}
    return result,report


def _target_placement(ops, metrics, plan):
    """Apply one target-only safe zone and uniform composition transform.

    The native glyph measurements and V6 layout still determine role geometry.
    No per-word hardcoded offsets, font substitution, or masks.
    """
    from video_cloner.cross_source_template import adaptation_regions
    policy=plan['target_adaptation']; source=plan['reference']['canvas'];target=plan['target']['canvas']
    W,H=target['width'],target['height'];SW,SH=source['width'],source['height']
    box,shots=adaptation_regions(policy,min(o['start_frame'] for o in ops),max(o['end_frame'] for o in ops))
    x0,y0,x1,y1=box; anchor=[(x0+x1)/2,(y0+y1)/2]
    if _needs_group_layout(ops):
        layout,report=_group_layout(ops,metrics,source,target)
    else:
        layout={};report={'group_id':ops[0]['target_group_id'],'ordinals':[o['ordinal'] for o in ops],'separation':[],'anchor_kind':['target_center','target_center']}
        # Sequential captions share one target anchor, not arbitrary source
        # absolute positions. Relative glyph heights still retain the recipe.
        for o in ops:
            n=o['ordinal'];a=o['resolved_appearance'];tw,th,rw,rh=metrics[n]
            stretch=_reference_stretch(a,(a['w']*SW/(a['h']*SH))/(rw/rh))
            h=a['h']*H*(th/rh if 'fontSize' in a else 1.);w=h*tw/th*stretch
            layout[n]={'center_normalized':[.5,.5],'width_px':w,'height_px':h,'uniform_fit':1.,'slot_alignment':['center','center']}
    extents=[]
    for o in ops:
        r=layout[o['ordinal']]; x,y=r['center_normalized']; w,h=_outer_extent(r['width_px']*r['uniform_fit'],r['height_px']*r['uniform_fit'],o['resolved_appearance']['angle'])
        extents.append((x*W-w/2,y*H-h/2,x*W+w/2,y*H+h/2))
    bounds=[min(v[0] for v in extents),min(v[1] for v in extents),max(v[2] for v in extents),max(v[3] for v in extents)]
    cx=(bounds[0]+bounds[2])/2;cy=(bounds[1]+bounds[3])/2
    primary=max(r['height_px']*r['uniform_fit'] for r in layout.values())
    # One common scale across the plan preserves accent size hierarchy.
    # Use the median source height of non-highlight roles, not per-group
    # normalization (which would make the strongest and weakest styles equal).
    import statistics
    accents=set(policy['accent_word_indices'])
    word_indices={w['word_id']:w['word_index'] for w in plan['target_words']}
    common=[o['resolved_appearance']['h'] for o in plan['operations'] if not any(word_indices[w] in accents for w in o['target_word_ids'])]
    base_height=statistics.median(common or [o['resolved_appearance']['h'] for o in plan['operations']])
    desired=min(1.65,max(.8,policy['preferred_primary_height']/base_height),.075*H/primary)
    # Padding leaves room for source-supported effects, not a claim of exact
    # effect bounds. Every visible role/state fits the same measured envelope.
    factor=min(desired,(x1-x0)*W*.90/(bounds[2]-bounds[0]),(y1-y0)*H*.90/(bounds[3]-bounds[1]))
    if not math.isfinite(factor) or factor<.5:raise ValueError('target composition cannot fit safe zone readably')
    for r in layout.values():
        x,y=r['center_normalized'];r['center_normalized']=[anchor[0]+(x*W-cx)*factor/W,anchor[1]+(y*H-cy)*factor/H];r['uniform_fit']*=factor
    for gap in report['separation']:
        for k in ('required_gap_px','resolved_gap_px'):gap[k]*=factor
    report.update(layout=layout,resolved_anchor_normalized=anchor,target_safe_box=box,target_shot_ranges=[[s['start_frame'],s['end_frame']] for s in shots],target_uniform_scale=factor,primary_height_px=primary*factor,origin=policy['origin'])
    return layout,report


def _locked_layout(group, states, prepared, plan):
    """One effective native typographic scale per selected visual group.

    Use seed DoD offsets from the native text layout origin, not equal ink
    heights. Fit the longest member once; do not resize each word separately.
    Keep the common position wherever a shared safe box exists.
    """
    import statistics
    from video_cloner.cross_source_template import adaptation_regions
    policy=plan['target_adaptation'];W,H=(plan['target']['canvas'][k] for k in ('width','height'));SW,SH=(plan['reference']['canvas'][k] for k in ('width','height'))
    ops=[states[n] for n in group['ordinals']];data={};sizes=[];stretches=[]
    for o in ops:
        n=o['ordinal'];a=o['resolved_appearance'];_,_,seed,tw,th,rw,rh,attempts=prepared[n]
        l,b,r,t=attempts[-1]['target_bounds_lbrt']
        sizes.append(a['h']*H*seed/rh)
        stretches.append(_reference_stretch(a,(a['w']*SW/(a['h']*SH))/(rw/rh)))
        box,shots=adaptation_regions(policy,o['start_frame'],o['end_frame'])
        data[n]=(seed,tw,th,((l+r)/2-W/2),(-((b+t)/2-H/2)),box,shots)
    nominal=statistics.median(sizes);stretch=statistics.median(stretches)
    accent=set(policy['accent_word_indices']);wi={w['word_id']:w['word_index'] for w in plan['target_words']}
    common=[o['resolved_appearance']['h'] for o in plan['operations'] if not any(wi[w] in accent for w in o['target_word_ids'])]
    desired=min(1.65,max(.8,policy['preferred_primary_height']/statistics.median(common or [o['resolved_appearance']['h'] for o in ops])))
    boxes=[d[5] for d in data.values()]; shared=[max(b[0] for b in boxes),max(b[1] for b in boxes),min(b[2] for b in boxes),min(b[3] for b in boxes)]
    if shared[0]>=shared[2] or shared[1]>=shared[3]:shared=None
    rows={};fit=desired
    for n,(seed,tw,th,dx,dy,box,shots) in data.items():
        place=shared or box;anchor=[(place[0]+place[2])/2,(place[1]+place[3])/2]
        w=tw/seed*nominal*stretch;h=th/seed*nominal;ox=dx/seed*nominal*stretch;oy=dy/seed*nominal
        # All members use the same fit, including the longest text, all shots.
        ex=w/2+abs(ox);ey=h/2+abs(oy)
        fit=min(fit,(place[2]-place[0])*W*.45/max(ex,1e-9),(place[3]-place[1])*H*.45/max(ey,1e-9),.075*H/h)
        rows[n]=(w,h,ox,oy,anchor,box,shots)
    if fit<.5 or not math.isfinite(fit):raise ValueError('locked visual group cannot fit readably; use compatible pattern or disable lock: '+group['id'])
    result={}
    for n,(w,h,ox,oy,anchor,box,shots) in rows.items():
        r={'center_normalized':[anchor[0]+ox*fit/W,anchor[1]+oy*fit/H],'width_px':w,'height_px':h,'uniform_fit':fit,'slot_alignment':['native_origin','native_origin'],'consistency_id':group['id'],'typographic_scale':nominal*fit,'horizontal_stretch':stretch,'layout_anchor_normalized':anchor}
        report={'group_id':states[n]['target_group_id'],'ordinals':[n],'separation':[],'anchor_kind':['locked_native_origin','locked_native_origin'],'layout':{n:r},'resolved_anchor_normalized':anchor,'target_safe_box':box,'target_shot_ranges':[[s['start_frame'],s['end_frame']] for s in shots],'target_uniform_scale':fit,'primary_height_px':h*fit,'origin':policy['origin'],'consistency_id':group['id']}
        result[n]=(r,report)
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
        expected=bind(doc,transcript,target_sha256=sha(files['raw']),template_sha256=sha(files['template']),transcript_sha256=sha(files['transcript']),target_canvas=canvas,start_seconds=target['source_interval_seconds'][0],end_seconds=target['source_interval_seconds'][1],background=target['background'],intent=load_json(files['intent']) if 'intent' in files else None,intent_sha256=sha(files['intent']) if 'intent' in files else None,adaptation=load_json(files['adaptation']) if 'adaptation' in files else None)
        req(plan==expected,'target plan does not match verified inputs')
        if 'target_adaptation' in plan:
            req(plan['target_adaptation']['proof_source_sha256']==sha(files['proof_source']),'adaptation footage evidence mismatch')
            result['target_adaptation']=plan['target_adaptation']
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
        def activate(op):
            n=op['ordinal']
            req(flash.item_track_index(timeline,items[n])==base+op['rank'],'target physical layer mismatch')
            result['active_caption']={'ordinal':n,'text':op['resolved_text'],'font':op['resolved_appearance']['font'],
                                      'face':op['native_face'],'start_frame':op['start_frame'],'end_frame':op['end_frame']}
        def finish(row,n):
            result['native_results'].append(row)
            req(row['status']=='applied',f'target caption {n} has unresolved native appearance')
        result['composition_layouts']=[]
        locked_prepared={}; locked_layouts={}
        for lock in plan.get('consistency_groups',[]):
            for n in lock['ordinals']:
                req(n not in locked_prepared,'duplicate locked caption')
                activate(states[n]);locked_prepared[n]=_seed_measured_text(items[n],states[n],plan,native,flash,f09,canary)
            locked_layouts.update(_locked_layout(lock,states,locked_prepared,plan))
        if 'consistency_groups' in plan:result['consistency_groups']=plan['consistency_groups']
        for group in plan['assignments']:
            ops=[states[n] for n in group['ordinals']]
            if len(ops)==1 and ops[0]['ordinal'] in locked_layouts:
                op=ops[0];n=op['ordinal'];activate(op)
                layout,report=locked_layouts[n];result['composition_layouts'].append(report)
                finish(_finish_measured_text(items[n],locked_prepared[n],plan,native,flash,f09,canary,composition=layout),n)
                continue
            if 'target_adaptation' not in plan and not _needs_group_layout(ops):
                for op in ops:
                    activate(op);n=op['ordinal']
                    finish(_new_measured_text(items[n],op,plan,native,flash,f09,canary),n)
                continue
            # Measure every state of this composition before choosing placement.
            # A single state never scales itself to fit a neighbor independently.
            prepared={}
            for op in ops:
                activate(op);n=op['ordinal']
                prepared[n]=_seed_measured_text(items[n],op,plan,native,flash,f09,canary)
            metrics={n:v[3:7] for n,v in prepared.items()}
            if 'target_adaptation' in plan:layout,report=_target_placement(ops,metrics,plan)
            else:layout,report=_group_layout(ops,metrics,plan['reference']['canvas'],canvas)
            result['composition_layouts'].append(report)
            for op in ops:
                activate(op);n=op['ordinal']
                finish(_finish_measured_text(items[n],prepared[n],plan,native,flash,f09,canary,composition=layout[n]),n)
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
