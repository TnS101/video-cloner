"""Promote a V4 editor draft into the existing Editing DNA contract.

Keep reusable role recipes, source occurrence bindings and editor decisions separate.
No analysis, font guessing, cross-source assignment or Resolve dependencies.
"""
from __future__ import annotations
import copy
import hashlib
import json
import math
import re
from pathlib import Path

EFFECTS = {'opacity':1., 'shadow':False, 'shadowColor':'#000000', 'shadowBlur':6., 'shadowX':3., 'shadowY':4., 'outline':False, 'outlineColor':'#000000', 'outlineWidth':3.}
TYPOGRAPHY = ('fontSize','fontStretch','fontStretchY','areaW','areaH','tracking')
SURFACE = ('blurPx','facingX','facingY')
FIELDS = ('font','face','color','x','y','w','h','angle','bold','italic','z','hidden',*EFFECTS,*TYPOGRAPHY,*SURFACE)
TIMING = ('timingStart','timingEnd')
GEOMETRY = ('x','y','w','h','angle')

def load_json(path):
    return json.loads(Path(path).read_text(encoding='utf-8-sig'))

def sha(path):
    h = hashlib.sha256()
    with Path(path).open('rb') as f:
        for chunk in iter(lambda: f.read(1024*1024), b''):
            h.update(chunk)
    return h.hexdigest()

def write_json(path, value):
    path = Path(path)
    if path.exists():
        raise FileExistsError(path)
    path.parent.mkdir(parents=True,exist_ok=True)
    tmp = path.with_suffix(path.suffix+'.tmp')
    tmp.write_text(json.dumps(value,ensure_ascii=False,indent=2,allow_nan=False)+'\n',encoding='utf-8')
    tmp.replace(path)

def _states(r):
    return r.get('states') or ([r] if isinstance(r.get('start'),int) and isinstance(r.get('end'),int) and r['end']>r['start'] else [])

def _appearance(r):
    defaults={'angle':0,'bold':False,'italic':False,'hidden':False,'z':r.get('lane',1),**EFFECTS}
    return {k:r.get(k,defaults.get(k)) for k in FIELDS if k not in TYPOGRAPHY+SURFACE or k in r}

def _validate(appearance):
    for k in SURFACE:
        if k not in appearance:continue
        v=appearance[k];lo,hi=(0,100) if k=='blurPx' else (-85,85)
        if type(v) not in (int,float) or not math.isfinite(v) or not lo<=v<=hi:
            raise ValueError(f'invalid surface {k}')
    for k in TYPOGRAPHY:
        if k not in appearance:continue
        v=appearance[k]
        if type(v) not in (int,float) or not math.isfinite(v) or not 0<v<=(20 if k in ('fontStretch','fontStretchY') else 2 if k=='tracking' else 10) or (k=='tracking' and v<.5):
            raise ValueError(f'invalid explicit typography {k}')
    if 'fontSize' in appearance and 'fontStretch' not in appearance:
        raise ValueError('explicit type size requires glyph aspect authority')
    for k in GEOMETRY+('z',):
        v=appearance[k]
        if type(v) not in (int,float) or not math.isfinite(v):
            raise ValueError(f'invalid {k}: {v!r}')
    if min(appearance['w'],appearance['h'])<=0:
        raise ValueError('nonpositive box')
    for k in ('font','face'):
        if not isinstance(appearance[k],str) or not appearance[k].strip():
            raise ValueError('missing font or face')
    c=appearance['color']
    if not isinstance(c,str) or len(c)!=7 or c[0]!='#':
        raise ValueError('invalid fill')
    int(c[1:],16)
    for k in ('bold','italic','hidden'):
        if type(appearance[k]) is not bool:raise ValueError(f'invalid {k}')

    for k,default in EFFECTS.items():
        v=appearance[k]
        if isinstance(default,bool):
            if type(v) is not bool:raise ValueError(f'invalid {k}')
        elif isinstance(default,str):
            if not isinstance(v,str) or len(v)!=7 or not v.startswith('#'):raise ValueError(f'invalid {k}')
            int(v[1:],16)
        else:
            if type(v) not in (int,float) or not math.isfinite(v):raise ValueError(f'invalid {k}')
            lo,hi={'opacity':(0,1),'shadowBlur':(0,100),'shadowX':(-100,100),'shadowY':(-100,100),'outlineWidth':(0,50)}[k]
            if not lo<=v<=hi:raise ValueError(f'out of range {k}')

def _resolved_glyph_box(p,sid,idx,state_id,appearance,text):
    """Derived browser measurement, never substitute for the original source box."""
    if 'fontSize' not in appearance or not text:return appearance
    box=p.get('glyphBoxes',{}).get(sid,{}).get(idx,{}).get(state_id)
    if not isinstance(box,dict) or set(box)!={'w','h'}:
        raise ValueError('explicit typography requires saved measured glyph box; open and save in current editor')
    if any(type(v) not in (int,float) or not math.isfinite(v) or not 0<v<=10 for v in box.values()):
        raise ValueError('invalid measured glyph box')
    return {**appearance,**box}


def promote(dna, model, draft, selection):
    if (dna.get('schema')!='video_cloner.editing_dna' or dna.get('schema_version')!=1
        or draft.get('schema')!='vc.visual_pattern_draft.v3'
        or draft.get('coordinateSpace')!='normalized_top_left_center_and_size'
        or model['identity']!=draft['identity'] or dna['video_id']!=draft['identity']['reel']
        or selection['reel_id']!=dna['video_id']):
        raise ValueError('incompatible source/draft/DNA identities')
    examples={s['id']:s for p in model['patterns'] for s in p['samples']}
    known={t['id']:t for s in examples.values() for r in s['roles'] for t in _states(r)}
    if len(known)!=model['count']:raise ValueError('incomplete source model')
    seen=set()
    used_examples=set()
    pattern_ids=set()
    recipes=[]
    bindings=[]
    operations=[]
    pending=[]
    added=[]
    def raw_roles(p,s):return s['roles']+p.get('extra',[])+p.get('sampleExtra',{}).get(s['id'],[])
    def sample_for(p,sid):
        if p.get('parts'):
            if len(p['sampleIds'])!=1 or sid!=p['id']:raise ValueError('invalid merged occurrence')
            ss=[sample_for(q,q['sampleIds'][0]) for q in p['parts']]
            return {'id':sid,'frame':p['manualFrame'],'roles':[r for q,s in zip(p['parts'],ss) for r in raw_roles(q,s)]}
        if sid in examples:
            if sid in used_examples:raise ValueError('duplicate original example')
            used_examples.add(sid)
            return examples[sid]
        if sid==p['id'] and isinstance(p.get('manualFrame'),int):
            return {'id':sid,'frame':p['manualFrame'],'roles':[]}
        raise ValueError(f'unknown example {sid}')
    for p in draft['patterns']:
        pid=p['id']
        if pid in pattern_ids:raise ValueError('duplicate pattern')
        pattern_ids.add(pid)
        if not p['sampleIds']:raise ValueError('empty pattern')
        occurrences=[]
        role_defaults=None
        for sid in p['sampleIds']:
            s=sample_for(p,sid)
            if len(s['roles'])!=p['roleCount']:raise ValueError(f'role count mismatch {pid}')
            roles=raw_roles(p,s)
            defaults=[]
            occurrence={'pattern_id':pid,'occurrence_id':sid,'reference_frame':s['frame'],'roles':[]}
            if p.get('timingReviewPending',{}).get(sid):
                occurrence['editor_timing_review_pending']=True
                pending.append({'pattern_id':pid,'occurrence_id':sid,'reason':'editor_timing_review_pending'})
            first=min((t['start'] for r in roles for t in _states(r)),default=s['frame'])
            for i,r in enumerate(roles):
                idx=str(i)
                rid=f'{pid}:role:{i+1}'
                shared=p.get('overrides',{}).get(idx,{})
                local=p.get('sampleOverrides',{}).get(sid,{}).get(idx,{})
                unknown=(set(shared)|set(local))-set(FIELDS)-set(TIMING)-{'sourceBinding'}
                if unknown:raise ValueError(f'unsupported override keys {unknown}')
                merged={**local,**shared}  # exactly editor precedence
                override={k:v for k,v in merged.items() if k in FIELDS}
                recipe={**_appearance(r),**{k:v for k,v in shared.items() if k in FIELDS}}
                _validate(recipe)
                defaults.append({'role_id':rid,'appearance':recipe,'editor_shared_overrides':shared,
                                 'origin':'source_proposal' if _states(r) else 'editor_added',
                                 'sample_text_only':r['text']})
                role_binding={'role_id':rid,'states':[],'editor_occurrence_overrides':local}
                explicit_text=p.get('sampleText',{}).get(sid,{})
                states=_states(r)
                link=merged.get('sourceBinding')
                if link and (states or not isinstance(link,str)):
                    raise ValueError('only added elements may explicitly replace a source role')
                if link:role_binding['editor_source_binding']=link
                if states and any(k in merged for k in TIMING):
                    a,b=(merged.get(k) for k in TIMING)
                    if type(a) is not int or type(b) is not int or not 0<=a<b<=model['total']:
                        raise ValueError(f'invalid detected role timing {rid}: {a},{b}')
                    ordered=sorted(states,key=lambda t:(t['start'],t['ordinal']))
                    if len(ordered)>1 and (a>=ordered[0]['end'] or b<=ordered[-1]['start']):
                        raise ValueError(f'role timing would remove an internal state {rid}')
                    role_binding['editor_timing_override']={'start_frame':a,'end_frame':b}
                if not states:
                    resolved={**_appearance(r),**override}
                    _validate(resolved)
                    text=explicit_text.get(idx,r['text'])
                    resolved=_resolved_glyph_box(p,sid,idx,r['id'],resolved,text)
                    _validate(resolved)
                    if 'fontSize' in resolved: defaults[-1]['appearance']=copy.deepcopy(resolved)
                    role_binding['pending_element']={'text':text,'appearance':resolved,
                                                      'timing':'unknown','editor_element_id':r['id']}
                    if not resolved['hidden'] and text:
                        a,b=(merged.get(k,r.get(k)) for k in TIMING)
                        if a is None and b is None:
                            pending.append({'pattern_id':pid,'occurrence_id':sid,'role_id':rid,
                                            'reason':'editor_added_timing_not_defined','element':role_binding['pending_element']})
                        else:
                            if type(a) is not int or type(b) is not int or not 0<=a<b<=model['total']:
                                raise ValueError(f'invalid added element timing {rid}: {a},{b}')
                            # Keep source ledger intact; manual elements have distinct ordinals.
                            role_binding['pending_element']['timing']={'start_frame':a,'end_frame':b}
                            added.append({'caption_id':f'{rid}:{sid}:{r["id"]}', 'ordinal':model['count']+len(added)+1,
                                          'pattern_id':pid,'occurrence_id':sid,'role_id':rid,'role_index':i,
                                          'start_frame':a,'end_frame':b,'source_text':text,'resolved_text':text,
                                          'source_appearance':resolved,'resolved_appearance':resolved,
                                          'editor_changes':{**resolved,'text':text}})
                for t in states:
                    cid=t['id']
                    if cid in seen or cid not in known or t!=known[cid]:
                        raise ValueError(f'invalid or duplicate source state {cid}')
                    seen.add(cid)
                    before=_appearance(t)
                    after={**before,**override}
                    _validate(after)
                    text=explicit_text.get(idx,p.get('stateText',{}).get(cid,t['text']))
                    if not isinstance(text,str):raise ValueError('invalid text')
                    after=_resolved_glyph_box(p,sid,idx,cid,after,text)
                    _validate(after)
                    # Empty text explicitly entered in editor is a suppressed output,
                    # not a deletion of source transcript or evidence.
                    changed={k:after[k] for k in override if after[k]!=before.get(k) or k in EFFECTS}
                    if 'fontSize' in after and text:
                        changed.update({k:after[k] for k in ('w','h') if after[k]!=before[k]})
                    if text!=t['text']:changed['text']=text
                    binding={'caption_id':cid,'ordinal':t['ordinal'],'start_frame':t['start'],'end_frame':t['end'],
                             'relative_start_frame':t['start']-first,'relative_end_frame':t['end']-first,
                             'source_text':t['text'],'resolved_text':text,'source_appearance':before,
                             'resolved_appearance':after,'editor_changes':changed,
                             'visual_identity':t.get('visualIdentity'),'semantic_ids':t.get('semanticIds',[]),
                             'uncertainty':t.get('review',{}),'source_style_group':t.get('group')}
                    role_binding['states'].append(binding)
                    if 'fontSize' in after and text and (len(states)==1 or cid==r.get('representativeId')):
                        defaults[-1]['appearance']=copy.deepcopy(after)
                        defaults[-1]['reference_glyph_text']=text
                    if changed:
                        op={'pattern_id':pid,'occurrence_id':sid,'role_id':rid,**binding}
                        operations.append(op)
                occurrence['roles'].append(role_binding)
            # Explicit editor-selected replacement, never inferred from text similarity.
            by_source={t['caption_id']:t for rb in occurrence['roles'] for t in rb['states']}
            claimed=set()
            for rb in occurrence['roles']:
                link=rb.get('editor_source_binding')
                if not link:continue
                original=by_source.get(link)
                if not original or not original['resolved_appearance']['hidden'] or not original.get('semantic_ids') or link in claimed:
                    raise ValueError('replacement must link to a unique hidden source state with semantic ownership')
                claimed.add(link)
                for op in added:
                    if (op['pattern_id'],op['occurrence_id'],op['role_id'])==(pid,sid,rb['role_id']):
                        op['source_binding_caption_id']=link
                        op['semantic_ids']=copy.deepcopy(original['semantic_ids'])
                        op['reference_source_text']=original['source_text']
            if role_defaults is None:role_defaults=defaults
            evidence=[{'caption_id':t['id'],'visual_identity':t.get('visualIdentity'),'evidence':copy.deepcopy(t['temporalEvidence'])} for r in roles for t in _states(r) if t.get('temporalEvidence')]
            if evidence:occurrence['temporal_observations']=evidence
            occurrences.append(occurrence)
        recipes.append({'pattern_id':pid,'name':p['name'],'reviewed':bool(p.get('reviewed')),
                        'roles':role_defaults,'occurrence_count':len(occurrences)})
        bindings.extend(occurrences)
    if set(known)!=seen or set(examples)!=used_examples:
        raise ValueError('template lost original source states or examples')
    out=copy.deepcopy(dna)
    if 'static_smart_template' in out:raise ValueError('expected unmodified source DNA')
    out['static_smart_template']={
        'schema_version':1,'coordinate_space':'normalized_top_left_center_and_size',
        'source_identity':model['identity'],'source_canvas':{'width':model['width'],'height':model['height'],'fps':model['fps'],'frames':model['total']},
        'patterns':recipes,'source_occurrences':bindings,'editor_draft':copy.deepcopy(draft),
        'f09_editor_selections':copy.deepcopy(selection),
        'explicit_operations':operations,'added_operations':added,'unresolved_application':pending,
        'source_state_count':len(seen),'approval':'editor_draft_decisions_not_final_static_accept',
        'apply_scope':'exact_source_replay_only; reusable role definitions are not automatic new-source bindings'
    }
    # Explicit timing decisions are occurrence-local. Source bindings and exact
    # replay operations remain unchanged; a separate resolved plan preserves provenance.
    if any(r.get('editor_timing_override') or r.get('editor_source_binding') for o in bindings for r in o['roles']):
        out['static_smart_template']['timing_word_evidence']=_timing_word_evidence(dna,model['fps'])
    attach_temporal_decisions(out['static_smart_template'])
    return out

def _timing_word_evidence(dna,fps):
    """Only exact one-word semantic identities with source timing authority."""
    result={}
    if dna.get('retiming',{}).get('actionable') is True:return result
    tr=dna.get('captions',{}).get('transcript',{})
    for row in tr.get('subtitle_clips',[]):
        sid=row.get('id');words=row.get('words',[])
        if not isinstance(sid,str) or not re.fullmatch(r'sub_\d+',sid) or len(words)!=1:continue
        w=words[0];a,b=round(float(w['start'])*fps),round(float(w['end'])*fps)
        if 0<=a<b:
            key=str(int(sid.split('_')[-1]))
            if key in result:raise ValueError('duplicate normalized word timing identity')
            result[key]=[a,b]
    return result


def _portable_timing(template,occ,resolved):
    """Express corrected visibility through relative word-event anchors.

    Never assume duplicate semantic ownership or infer the meaning of added text.
    A nonportable occurrence still has valid exact-source timing.
    """
    def fail(reason):return {'status':'deferred','reason':reason}
    bound={t['caption_id']:t for r in occ['roles'] for t in r['states']}
    required={int(sid.split('_')[-1]) for t in bound.values() for sid in t.get('semantic_ids',[]) if re.fullmatch(r'sub_\d+',sid)}
    bound.update({t['caption_id']:t for t in template.get('added_operations',[]) if (t['pattern_id'],t['occurrence_id'])==(occ['pattern_id'],occ['occurrence_id']) and t.get('source_binding_caption_id')})
    if any(r['caption_id'] not in bound for r in resolved):return fail('editor_added_role_needs_semantic_binding')
    ids=[sid for r in resolved for sid in bound[r['caption_id']].get('semantic_ids',[])]
    if not ids or any(not re.fullmatch(r'sub_\d+',sid) for sid in ids) or len(set(ids))!=len(ids):return fail('ambiguous_semantic_ownership')
    ids=sorted(ids,key=lambda x:int(x.split('_')[-1]))
    numbers=[int(x.split('_')[-1]) for x in ids]
    if len(set(numbers))!=len(numbers) or set(numbers)!=required:return fail('incomplete_or_duplicate_semantic_ownership')
    if numbers!=list(range(numbers[0],numbers[0]+len(ids))):return fail('nonconsecutive_semantic_ownership')
    evidence=template.get('timing_word_evidence',{})
    if not all(str(n) in evidence for n in numbers):return fail('missing_source_word_timing')
    events=sorted((f,i,edge) for i,n in enumerate(numbers) for edge,f in zip(('start','end'),evidence[str(n)]))
    def anchor(f,kind):
        same=[e for e in events if e[0]==f]
        if same:
            q=next((e for e in same if e[2]==kind),same[0]);return {'left':[q[1],q[2]],'right':[q[1],q[2]],'fraction':0.}
        left=next((e for e in reversed(events) if e[0]<f),None);right=next((e for e in events if e[0]>f),None)
        if left is None or right is None:return None
        return {'left':[left[1],left[2]],'right':[right[1],right[2]],'fraction':(f-left[0])/(right[0]-left[0])}
    result={}
    for row in resolved:
        a=anchor(row['start_frame'],'start');b=anchor(row['end_frame'],'end')
        if a is None or b is None:return fail('visibility_outside_bound_speech_events')
        result[row['caption_id']]={'start':a,'end':b}
    return {'status':'word_event_relative','word_count':len(ids),'states':result}


def attach_temporal_decisions(template):
    """Store corrected visibility separately from observed source intervals.

    Do not silently run an unmodified exact-source timeline for a timing edit.
    """
    decisions={}
    for p in template['editor_draft']['patterns']:
        local=p.get('temporalDecisions', {})
        if not isinstance(local,dict) or set(local)-set(p['sampleIds']):
            raise ValueError('invalid temporal occurrence inventory')
        decisions.update({(p['id'],sid):d for sid,d in local.items()})
    custom_keys={(o['pattern_id'],o['occurrence_id']) for o in template['source_occurrences'] if any(r.get('editor_timing_override') or r.get('editor_source_binding') for r in o['roles'])}
    if not decisions and not custom_keys:return
    total=template['source_canvas']['frames']
    matched=set()
    for occ in template['source_occurrences']:
        key=(occ['pattern_id'],occ['occurrence_id'])
        if key not in decisions and key not in custom_keys:continue
        if key in decisions:matched.add(key)
        d=decisions.get(key,{'mode':'observed'});custom=key in custom_keys
        if not isinstance(d,dict) or d.get('mode') not in ('observed','replace','persist','build') or set(d)-{'mode','endFrame'}:
            raise ValueError('invalid temporal decision')
        rows=sorted((dict(t,role_id=r['role_id']) for r in occ['roles'] for t in r['states']),key=lambda t:(t['start_frame'],t['ordinal']))
        mode=d['mode']; occ['editor_temporal_decision']=copy.deepcopy(d)
        if mode=='observed' and not custom:continue
        if custom and mode=='build':raise ValueError('custom element timing is not compatible with whole-composition Build up')
        if mode!='observed' and len(rows)<2:raise ValueError('temporal behavior requires multiple source states')
        end=d.get('endFrame')
        if mode!='observed' and (type(end) is not int or not max(t['start_frame'] for t in rows)<end<=total):
            raise ValueError('invalid temporal visibility end')
        visible=[t for t in rows if not t['resolved_appearance']['hidden'] and t['resolved_text']]
        if not visible:raise ValueError('temporal correction has no visible text')
        if mode in ('replace','build') and len({t['start_frame'] for t in visible})!=len(visible):
            raise ValueError('simultaneous entries require persist or separate compositions')
        resolved=[]; accumulated=''; anchor=visible[0]
        for i,t in enumerate(visible):
            following=visible[i+1:]
            if mode=='persist':following=[q for q in following if q['role_id']==t['role_id']]
            stop=t['end_frame'] if mode=='observed' else min(end,following[0]['start_frame'] if following else end)
            if stop<=t['start_frame']:continue
            row={'caption_id':t['caption_id'],'ordinal':t['ordinal'],'role_id':t['role_id'],
                 'start_frame':t['start_frame'],'end_frame':stop,'text':t['resolved_text'],
                 'appearance':copy.deepcopy(t['resolved_appearance'])}
            if mode=='build':
                words=lambda x: re.findall(r"[\w]+(?:['’][\w]+)*",x.casefold())
                a,b=words(accumulated),words(t['resolved_text'])
                if not a or b[:len(a)]==a:accumulated=t['resolved_text']
                elif a!=b:accumulated+=' '+t['resolved_text']
                row.update(text=accumulated,appearance=copy.deepcopy(anchor['resolved_appearance']),style_anchor_caption_id=anchor['caption_id'])
            resolved.append(row)
        if not resolved:raise ValueError('empty corrected temporal plan')
        if custom:
            for role in occ['roles']:
                edit=role.get('editor_timing_override')
                if not edit:continue
                rr=sorted((t for t in resolved if t['role_id']==role['role_id']),key=lambda t:(t['start_frame'],t['ordinal']))
                if not rr:continue # hidden/suppressed role
                rr[0]['start_frame']=edit['start_frame'];rr[-1]['end_frame']=edit['end_frame']
                if any(not 0<=t['start_frame']<t['end_frame']<=total for t in rr) or any(a['end_frame']>b['start_frame'] for a,b in zip(rr,rr[1:])):
                    raise ValueError('element override would invalidate internal state timing')
        # Timed editor additions retain explicit individual intervals. Whole
        # composition Build up cannot infer how an added role joins the phrase.
        additions=[a for a in template.get('added_operations',[]) if (a['pattern_id'],a['occurrence_id'])==key]
        if additions and mode=='build':raise ValueError('Build up with timed added roles requires a separate compatible pattern')
        for a in additions:
            resolved.append({'caption_id':a['caption_id'],'ordinal':a['ordinal'],'role_id':a['role_id'],'start_frame':a['start_frame'],'end_frame':a['end_frame'],'text':a['resolved_text'],'appearance':copy.deepcopy(a['resolved_appearance'])})
        if custom:occ['portable_timing']=_portable_timing(template,occ,resolved)
        occ['resolved_temporal_states']=resolved
        template['unresolved_application'].append({'pattern_id':key[0],'occurrence_id':key[1],
            'reason':'exact_source_temporal_native_apply_not_yet_supported'})
    if matched!=set(decisions):raise ValueError('temporal decision does not match source binding')

PORTABLE_SCHEMA = 'vc.portable_static_template.v1'


def repromote(doc, model, draft):
    """Use the existing promotion authority and preserve exact source inventory."""
    original=doc['static_smart_template']
    if model['identity']!=original['source_identity']:
        raise ValueError('editor model does not match promoted source identity')
    dna={k:v for k,v in doc.items() if k!='static_smart_template'}
    result=promote(dna,model,draft,original['f09_editor_selections'])
    fields=('caption_id','ordinal','start_frame','end_frame','source_text',
            'source_appearance','visual_identity','semantic_ids','source_style_group')
    def inventory(st):
        rows=[t for o in st['source_occurrences'] for r in o['roles'] for t in r['states']]
        return sorted(tuple(t[k] for k in fields) for t in rows)
    if inventory(result['static_smart_template'])!=inventory(original):
        raise ValueError('editor model source states differ from reference')
    return result


def _canonical(doc):
    if doc.get('schema')!='video_cloner.editing_dna' or doc.get('schema_version')!=1:
        raise ValueError('not Editing DNA')
    st=doc.get('static_smart_template')
    if not isinstance(st,dict) or st.get('schema_version')!=1:
        raise ValueError('not Static Smart Template v1')
    if st['source_identity']!=st['editor_draft']['identity'] or st['source_identity']['reel']!=doc['video_id']:
        raise ValueError('template source identity mismatch')
    return doc


def load_template(path):
    """A portable offline-editor save resolves to the same canonical v1 DNA.

    Never treat its embedded, pre-edit source template as the current result.
    No dependency on the original machine, workspace or source media to bind.
    Native exact-source APPLY still performs its existing live identity checks.
    """
    doc=load_json(path)
    if doc.get('schema')==PORTABLE_SCHEMA:
        seed=_canonical(doc['source_template'])
        doc=repromote(seed,doc['source_model'],doc['editor_draft'])
    return _canonical(doc)
