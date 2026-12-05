"""Promote a V4 editor draft into the existing Editing DNA contract.

Keep reusable role recipes, source occurrence bindings and editor decisions separate.
No analysis, font guessing, cross-source assignment or Resolve dependencies.
"""
from __future__ import annotations
import copy
import hashlib
import json
import math
from pathlib import Path

EFFECTS = {'opacity':1., 'shadow':False, 'shadowColor':'#000000', 'shadowBlur':6., 'shadowX':3., 'shadowY':4., 'outline':False, 'outlineColor':'#000000', 'outlineWidth':3.}
FIELDS = ('font','face','color','x','y','w','h','angle','bold','italic','z','hidden',*EFFECTS)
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
    return {k:r.get(k,defaults.get(k)) for k in FIELDS}

def _validate(appearance):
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
            first=min((t['start'] for r in roles for t in _states(r)),default=s['frame'])
            for i,r in enumerate(roles):
                idx=str(i)
                rid=f'{pid}:role:{i+1}'
                shared=p.get('overrides',{}).get(idx,{})
                local=p.get('sampleOverrides',{}).get(sid,{}).get(idx,{})
                unknown=(set(shared)|set(local))-set(FIELDS)-set(TIMING)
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
                if states and any(k in merged for k in TIMING):raise ValueError('timing is editable only for new text')
                if not states:
                    resolved={**_appearance(r),**override}
                    _validate(resolved)
                    text=explicit_text.get(idx,r['text'])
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
                    # Empty text explicitly entered in editor is a suppressed output,
                    # not a deletion of source transcript or evidence.
                    changed={k:after[k] for k in override if after[k]!=before[k] or k in EFFECTS}
                    if text!=t['text']:changed['text']=text
                    binding={'caption_id':cid,'ordinal':t['ordinal'],'start_frame':t['start'],'end_frame':t['end'],
                             'relative_start_frame':t['start']-first,'relative_end_frame':t['end']-first,
                             'source_text':t['text'],'resolved_text':text,'source_appearance':before,
                             'resolved_appearance':after,'editor_changes':changed,
                             'visual_identity':t.get('visualIdentity'),'semantic_ids':t.get('semanticIds',[]),
                             'uncertainty':t.get('review',{}),'source_style_group':t.get('group')}
                    role_binding['states'].append(binding)
                    if changed:
                        op={'pattern_id':pid,'occurrence_id':sid,'role_id':rid,**binding}
                        operations.append(op)
                occurrence['roles'].append(role_binding)
            if role_defaults is None:role_defaults=defaults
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
    return out

def load_template(path):
    doc=load_json(path)
    if doc.get('schema')!='video_cloner.editing_dna' or doc.get('schema_version')!=1:
        raise ValueError('not Editing DNA')
    st=doc.get('static_smart_template')
    if not isinstance(st,dict) or st.get('schema_version')!=1:
        raise ValueError('not Static Smart Template v1')
    if st['source_identity']!=st['editor_draft']['identity'] or st['source_identity']['reel']!=doc['video_id']:
        raise ValueError('template source identity mismatch')
    return doc
