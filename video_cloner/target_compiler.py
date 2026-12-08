"""Local target adaptation baseline. No agent, network, or reference mutation.

Input video is the exact CFR target interval used by native application.
Face evidence is sampled; absence of a detection is NOT proof of free space.
"""
from __future__ import annotations
import math,re
from collections import Counter
from pathlib import Path


def _overlap(a,b):
    return max(0,min(a[2],b[2])-max(a[0],b[0]))*max(0,min(a[3],b[3])-max(a[1],b[1]))


def _face_boxes(frame,frontal,profile,cv):
    h,w=frame.shape[:2]; gray=cv.equalizeHist(cv.cvtColor(frame,cv.COLOR_BGR2GRAY))
    m=max(20,round(min(h,w)*.075)); out=[]
    boxes=frontal.detectMultiScale(gray,1.1,5,minSize=(m,m))
    # Profile recovery only when frontal detection misses. Not a person mask.
    if len(boxes)==0:
        boxes=list(profile.detectMultiScale(gray,1.1,5,minSize=(m,m)))
        boxes+= [(w-x-bw,y,bw,bh) for x,y,bw,bh in profile.detectMultiScale(cv.flip(gray,1),1.1,5,minSize=(m,m))]
    for x,y,bw,bh in boxes:
        out.append([float(x/w),float(y/h),float((x+bw)/w),float((y+bh)/h)])
    return sorted(out)


def _supported_faces(samples):
    # Reject isolated false positives when a shot has enough independent samples.
    # Keep persistent secondary faces, not just the largest face.
    all_boxes=[b for row in samples for b in row['faces']]; n=len(samples)
    minimum=max(1,math.ceil(n*.35))
    supported=[]
    for b in all_boxes:
        hits=sum(any(_overlap(a,b)/max(1e-9,min((a[2]-a[0])*(a[3]-a[1]),(b[2]-b[0])*(b[3]-b[1])))>.35 for a in s['faces']) for s in samples)
        if hits>=minimum:
            dx=(b[2]-b[0])*.13;dy=(b[3]-b[1])*.16
            supported.append([max(0,b[0]-dx),max(0,b[1]-dy),min(1,b[2]+dx),min(1,b[3]+dy)])
    return supported


def _zones():
    # Fixed generic candidate grid, not a plan for a particular clip.
    return [[.16,.65,.84,.93],[.09,.72,.91,.94],[.20,.76,.80,.95],
            [.05,.58,.47,.94],[.53,.58,.95,.94],[.05,.10,.39,.61],
            [.61,.10,.95,.61],[.12,.06,.88,.29],[.15,.42,.85,.67]]


def _accent_words(words):
    from video_cloner.cross_source_template import FUNCTION
    stop=FUNCTION|set('a an also very really just simply now then even only so much more most some any all such every still again there here how than too because if about into out up down over under through very'.split())
    lex=[re.sub(r'[^\w]+','',str(w['word']).casefold()) for w in words]; freq=Counter(lex)
    ranked=[]
    for w,t in zip(words,lex):
        if not t or t in stop or len(t)<3:continue
        duration=float(w['end'])-float(w['start'])
        score=min(len(t),12)*.15+min(duration,.8)*2.0+(.6 if t.isdigit() else 0)+(.25 if freq[t]==1 else 0)
        ranked.append((-score,w['word_index'],float(w['start'])))
    limit=max(1,round(len(words)*.18)); chosen=[]
    for score,idx,ts in sorted(ranked):
        if len(chosen)>=limit:break
        if all(abs(ts-t)>=.65 for _,t in chosen):chosen.append((idx,ts))
    return sorted(i for i,_ in chosen)


def make_adaptation(doc,transcript,proof_source,*,target_sha256,template_sha256,transcript_sha256,target_canvas,start_seconds,end_seconds,lock_mode='simple',consistency_groups=None):
    import cv2 as cv
    import numpy as np
    from video_cloner.static_template import sha
    if lock_mode not in ('simple','off'):raise ValueError('unknown consistency mode')
    if consistency_groups:
        known={p['pattern_id'] for p in doc['static_smart_template']['patterns']}
        if len({g['id'] for g in consistency_groups})!=len(consistency_groups) or any(not set(g['pattern_ids'])<=known for g in consistency_groups):raise ValueError('unknown or duplicate consistency group identity')
    # CPU-only deterministic setup. Use installed OpenCV model files, never download.
    cv.setNumThreads(1);cv.ocl.setUseOpenCL(False)
    models=[Path(cv.data.haarcascades)/n for n in ('haarcascade_frontalface_default.xml','haarcascade_profileface.xml')]
    frontal,profile=[cv.CascadeClassifier(str(p)) for p in models]
    if frontal.empty() or profile.empty():raise RuntimeError('OpenCV bundled face cascades unavailable')
    W,H,fps,total=(target_canvas[k] for k in ('width','height','fps','frames'))
    cap=cv.VideoCapture(str(proof_source)); frames=[]; boundaries=[0]; prev=None
    # Same HSV content-change principle as existing local ContentDetector (27).
    # Deliberately retain short terminal cuts; no optional backend-dependent behavior.
    try:
        while True:
            ok,frame=cap.read()
            if not ok:break
            if frame.shape[:2]!=(H,W):raise ValueError('target proof canvas mismatch')
            small=cv.resize(frame,(max(1,round(W*min(1,640/max(W,H)))),max(1,round(H*min(1,640/max(W,H))))),interpolation=cv.INTER_AREA)
            hsv=cv.cvtColor(small,cv.COLOR_BGR2HSV).astype(np.int16)
            delta=float(np.abs(hsv-prev).mean()) if prev is not None else 0.;prev=hsv
            i=len(frames)
            if i and delta>=27 and i-boundaries[-1]>=2:boundaries.append(i)
            # Keep compact luminance evidence for every frame; face images sampled below.
            frames.append(cv.resize(small,(max(1,round(W*min(1,160/max(W,H)))),max(1,round(H*min(1,160/max(W,H))))),interpolation=cv.INTER_AREA))
        if len(frames)!=total:raise ValueError(f'target proof frame count {len(frames)} != {total}')
        boundaries.append(total)
        rgb=np.asarray(frames,dtype=np.float32)[...,::-1]/255
        lum=(np.where(rgb<=.04045,rgb/12.92,((rgb+.055)/1.055)**2.4)*np.array([.2126,.7152,.0722],dtype=np.float32)).sum(axis=-1)
        zones=_zones(); shots=[]
        for a,b in zip(boundaries,boundaries[1:]):
            ids=sorted(set([a,b-1,*range(a,b,max(1,round(fps/2)))]));samples=[]
            for i in ids:
                cap.set(cv.CAP_PROP_POS_FRAMES,i);ok,f=cap.read()
                if not ok:raise RuntimeError(f'face sample frame {i} unavailable')
                f=cv.resize(f,(max(1,round(W*min(1,640/max(W,H)))),max(1,round(H*min(1,640/max(W,H))))),interpolation=cv.INTER_AREA)
                samples.append({'frame':i,'faces':_face_boxes(f,frontal,profile,cv)})
            faces=_supported_faces(samples); rows=[];lh,lw=lum.shape[1:]
            for idx,z in enumerate(zones):
                x0,y0,x1,y1=z;crop=lum[a:b,int(y0*lh):max(int(y0*lh)+1,int(y1*lh)),int(x0*lw):max(int(x0*lw)+1,int(x1*lw))]
                lo,hi=np.percentile(crop,[20,80]);hit=max((_overlap(z,f)/((z[2]-z[0])*(z[3]-z[1])) for f in faces),default=0)
                # Prefer central lower third, then background readability, then space.
                contrast=max(1.05/(float(hi)+.05),(float(lo)+.05)/.05)
                score=(4.0 if idx==0 else 3.2 if idx in (1,2) else 1.0)+min(contrast,12)*.13+(x1-x0)*(y1-y0)-hit*80
                rows.append({'box':z,'face_overlap':round(hit,6),'p20':round(float(lo),6),'p80':round(float(hi),6),'score':round(score,6)})
            shots.append({'start_frame':a,'end_frame':b,'face_samples':samples,'supported_face_observations':len(faces),'face_evidence':'sampled' if faces else 'unknown_no_supported_face','candidates':rows})
        common=[i for i in range(len(zones)) if all(s['candidates'][i]['face_overlap']==0 for s in shots)]
        shared=max(common,key=lambda i:(sum((s['end_frame']-s['start_frame'])*s['candidates'][i]['score'] for s in shots),-i)) if common else None
        for s in shots:
            options=[i for i,r in enumerate(s['candidates']) if r['face_overlap']==0]
            idx=shared if shared is not None else max(options or list(range(len(zones))),key=lambda i:(s['candidates'][i]['score'],-i))
            r=s['candidates'][idx];s.update(safe_box=r['box'],background_luma_p20=r['p20'],background_luma_p80=r['p80'],selected_zone=idx,placement_uncertain=not bool(s['supported_face_observations']) or r['face_overlap']>0)
    finally:cap.release()
    words=[w for w in transcript['words'] if float(w['start'])>=start_seconds and float(w['end'])<=end_seconds]
    return dict(schema='video_cloner.target_adaptation.v1',origin='deterministic_local',target_sha256=target_sha256,template_sha256=template_sha256,transcript_sha256=transcript_sha256,proof_source_sha256=sha(proof_source),canvas=target_canvas,source_interval_seconds=[start_seconds,end_seconds],shots=shots,accent_word_indices=_accent_words(words),preferred_primary_height=.045,consistency={'mode':lock_mode,'groups':consistency_groups or []},detector={'backend':'opencv_cpu_haar','opencv_version':cv.__version__,'model_sha256':{p.name:sha(p) for p in models},'cut_method':'HSV mean abs delta >= 27; min gap 2 frames','cut_frames':boundaries[1:-1],'shared_zone':shared,'semantic_method':'English lexical duration/frequency heuristic, not semantic understanding','limitations':'sampled faces only; no person segmentation, mask, or proof of empty space'})


def simple_consistency(plan,policy):
    """Optional target-only groups. Tags alone never merge distinct recipes."""
    pref=policy.get('consistency',{});mode=pref.get('mode','off')
    if mode=='off':return []
    if mode!='simple':raise ValueError('invalid consistency mode')
    explicit=pref.get('groups',[]); assigned={}
    for g in explicit:
        if not g['id'] or not g['pattern_ids']:raise ValueError('empty consistency group')
        for p in g['pattern_ids']:
            if p in assigned:raise ValueError('duplicate consistency pattern')
            assigned[p]=g['id']
    by={o['ordinal']:o for o in plan['operations']};acc=set(policy['accent_word_indices']);wi={w['word_id']:w['word_index'] for w in plan['target_words']}; groups={}
    for row in plan['assignments']:
        if len(row['ordinals'])!=1 or row['simultaneous_holds']:continue
        o=by[row['ordinals'][0]];a=o['resolved_appearance'];p=o['pattern_id']
        if any(a.get(k,0) for k in ('blurPx','facingX','facingY')):continue
        if o.get('temporal_behavior') in ('persist','build') or a['angle'] or '\n' in o['reference_sample_text'] or '\n' in o['resolved_text']:continue
        # Accents and highly stylized one-offs stay independent unless separately designed later.
        if any(wi[w] in acc for w in o['target_word_ids']):continue
        if explicit and p not in assigned:continue
        if not explicit and (a['h']>.045 or o['reference_sample_text'].isupper() and len(o['reference_sample_text'])>1):continue
        # Explicit editor axis transforms or custom tracking are visual recipes,
        # not automatic simple-caption normalization candidates.
        if not explicit and ('fontStretchY' in a and (abs(a['fontStretchY']-1)>.01 or abs(a.get('fontStretch',1)-1)>.01) or abs(a.get('tracking',1)-1)>.01):continue
        # Default is per pattern. Explicit grouping permits only same native face and color/appearance recipe.
        key=(assigned.get(p,p),a['font'],a['face'],a.get('bold'),a.get('italic'),a['color'],a.get('outline'),a.get('outlineColor'),a.get('outlineWidth'),a.get('shadow'),a.get('shadowColor'),a.get('shadowBlur'),a.get('shadowX'),a.get('shadowY'),a.get('opacity'),a.get('fontStretchY'),a.get('tracking'),a.get('fontStretch') if 'fontStretchY' in a else None)
        groups.setdefault(key,[]).append(o['ordinal'])
    return [dict(id=f'consistency_{i:03d}',requested_group=k[0],ordinals=ns,lock_position=True,lock_typographic_scale=True,scope='target_sequence_or_safe_zone') for i,(k,ns) in enumerate(sorted(groups.items(),key=lambda x:repr(x[0])),1) if len(ns)>1]
