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
    attach_temporal_decisions(out['static_smart_template'])
    return out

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
    if not decisions:return
    total=template['source_canvas']['frames']
    matched=set()
    for occ in template['source_occurrences']:
        key=(occ['pattern_id'],occ['occurrence_id'])
        if key not in decisions:continue
        matched.add(key); d=decisions[key]
        if not isinstance(d,dict) or d.get('mode') not in ('observed','replace','persist','build') or set(d)-{'mode','endFrame'}:
            raise ValueError('invalid temporal decision')
        rows=sorted((dict(t,role_id=r['role_id']) for r in occ['roles'] for t in r['states']),key=lambda t:(t['start_frame'],t['ordinal']))
        mode=d['mode']; occ['editor_temporal_decision']=copy.deepcopy(d)
        if mode=='observed':continue
        if len(rows)<2:raise ValueError('temporal behavior requires multiple source states')
        end=d.get('endFrame')
        if type(end) is not int or not max(t['start_frame'] for t in rows)<end<=total:
            raise ValueError('invalid temporal visibility end')
        visible=[t for t in rows if not t['resolved_appearance']['hidden'] and t['resolved_text']]
        if not visible:raise ValueError('temporal correction has no visible text')
        if mode in ('replace','build') and len({t['start_frame'] for t in visible})!=len(visible):
            raise ValueError('simultaneous entries require persist or separate compositions')
        resolved=[]; accumulated=''; anchor=visible[0]
        for i,t in enumerate(visible):
            following=visible[i+1:]
            if mode=='persist':following=[q for q in following if q['role_id']==t['role_id']]
            stop=min(end,following[0]['start_frame'] if following else end)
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
