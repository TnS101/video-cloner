"""Bind supported observed static patterns to a new timed transcript.

The exact-source template remains immutable. No source text, ID or absolute
frame is emitted as a target caption. Source samples describe role usage only.
"""
from __future__ import annotations

import copy
import math
import re
from collections import Counter
from functools import lru_cache

# Small English grammatical-role heuristic, not a semantic/intent classifier.
FUNCTION = set("a an the i you he she it we they me him her us them my your his its our their is am are was were be been being have has had do does did to of in on at for from with and or but as that this these those who what which where when not can could will would should".split())


SEMANTIC_CATEGORIES = ('common', 'accent', 'detail')


def _categories(pattern):
    values = pattern.get('semantic_categories', [])
    if not isinstance(values, list) or any(v not in SEMANTIC_CATEGORIES for v in values) or len(set(values)) != len(values):
        raise ValueError(f"invalid semantic categories for {pattern.get('id')}")
    return tuple(v for v in SEMANTIC_CATEGORIES if v in values)


def with_semantic_categories(doc, draft):
    """Apply semantic and explicit temporal metadata to an already promoted template.

    Any visual, grouping or source identity edit requires the existing
    full promotion workflow, not this metadata-only path.
    """
    original = doc['static_smart_template']['editor_draft']
    def without_categories(value):
        value = copy.deepcopy(value)
        value.pop('reviewId', None)  # regenerated editor workspace identifier
        def visit(p):
            _categories(p)
            p.pop('semantic_categories', None)
            p.pop('temporalDecisions', None)
            for part in p.get('parts', []): visit(part)
        for p in value['patterns']: visit(p)
        return value
    if without_categories(original) != without_categories(draft):
        raise ValueError('semantic draft differs beyond categories; use normal promotion for visual/structural edits')
    result = copy.deepcopy(doc)
    def transfer(dst, src):
        labels = _categories(src)
        if labels: dst['semantic_categories'] = list(labels)
        else: dst.pop('semantic_categories', None)
        if 'temporalDecisions' in src:dst['temporalDecisions']=copy.deepcopy(src['temporalDecisions'])
        else:dst.pop('temporalDecisions',None)
        for a,b in zip(dst.get('parts', []), src.get('parts', [])): transfer(a,b)
    for a,b in zip(result['static_smart_template']['editor_draft']['patterns'], draft['patterns']): transfer(a,b)
    if any(p.get('temporalDecisions') for p in original['patterns']+draft['patterns']):
        from video_cloner.static_template import attach_temporal_decisions
        st=result['static_smart_template']
        # Recompute metadata rather than retaining stale decisions from an earlier save.
        for occ in st['source_occurrences']:
            occ.pop('editor_temporal_decision',None);occ.pop('resolved_temporal_states',None);occ.pop('portable_timing',None)
        st['unresolved_application']=[u for u in st['unresolved_application'] if u.get('reason')!='exact_source_temporal_native_apply_not_yet_supported']
        attach_temporal_decisions(st)
    return result


def _intent_labels(intent, words, target_hash, transcript_hash, start, end):
    if (intent.get('schema') != 'vc.target_semantic_intent.v1'
        or intent.get('target_sha256') != target_hash
        or intent.get('transcript_sha256') != transcript_hash
        or intent.get('source_interval_seconds') != [start,end]):
        raise ValueError('semantic intent input identity mismatch')
    labels = intent.get('word_categories')
    if not isinstance(labels, dict) or set(labels) != {str(w['word_index']) for w in words}:
        raise ValueError('semantic intent must cover the exact target word inventory')
    if any(v not in SEMANTIC_CATEGORIES for v in labels.values()):
        raise ValueError('invalid target semantic category')
    return labels


def _tokens(text):
    return re.findall(r"[\w]+(?:['’][\w]+)*", text.casefold())


def _kind(text):
    return all(w in FUNCTION for w in _tokens(text))


def _luma(color):
    r, g, b = (int(color[i:i+2], 16)/255 for i in (1, 3, 5))
    return .2126*r + .7152*g + .0722*b


def _box(a, width_over_height):
    # Preserve glyph aspect in pixel space, not normalized width across aspects.
    w = a['w'] * width_over_height
    return (a['x']-w/2, a['y']-a['h']/2, a['x']+w/2, a['y']+a['h']/2)


def _intersects(a,b):
    return min(a[2],b[2])-max(a[0],b[0]) > .003 and min(a[3],b[3])-max(a[1],b[1]) > .003


def _multi_state_rows(role, bound):
    """Expand observed text states without double-consuming cumulative words.

    Same visual identity, disjoint time windows and prefix evidence are required
    for a growing role. Ordinary disjoint successive states are also supported.
    No inferred word ownership or reused source absolute timing.
    """
    states=sorted(bound['states'],key=lambda t:(t['start_frame'],t['ordinal']))
    identity=states[0].get('visual_identity')
    if not identity or any(t.get('visual_identity')!=identity for t in states):
        return None
    if any(a['end_frame']>b['start_frame'] for a,b in zip(states,states[1:])):
        return None
    rows=[]; previous_ids=[]; previous_tokens=[]; consumed=set()
    for t in states:
        sample=t['source_text']; tokens=_tokens(sample); ids=t.get('semantic_ids',[])
        if (not ids or len(ids)!=len(tokens) or len(set(ids))!=len(ids)
            or not all(re.fullmatch(r'sub_\d+',v) for v in ids)):
            return None
        if t['resolved_appearance']['hidden'] or not t['resolved_text']:
            return None
        # A local text correction is not a target script; it must not change
        # the evidence used to count newly spoken words.
        grows=bool(previous_ids and ids[:len(previous_ids)]==previous_ids
                   and tokens[:len(previous_tokens)]==previous_tokens
                   and len(ids)>len(previous_ids))
        if grows:
            new_ids=ids[len(previous_ids):]; new_sample=' '.join(tokens[len(previous_tokens):])
        else:
            new_ids=ids;new_sample=sample
        if not new_ids or consumed.intersection(new_ids):return None
        consumed.update(new_ids)
        # Shared overrides already appear in the reusable role recipe; retain
        # observed per-state appearance while excluding occurrence-only edits.
        appearance={**t['source_appearance'],**{k:v for k,v in role.get('editor_shared_overrides',{}).items() if k in t['source_appearance']}}
        if appearance['hidden']:return None
        if 'fontSize' in t['resolved_appearance']:
            appearance=copy.deepcopy(t['resolved_appearance'])
        else:
            appearance.update({k:t['resolved_appearance'][k] for k in ('blurPx','facingX','facingY') if k in t['resolved_appearance']})
        recipe={**role,'appearance':appearance,'sample_text_only':sample}
        if 'fontSize' in appearance:recipe['reference_glyph_text']=t['resolved_text']
        rows.append(dict(role=recipe,state=t,ids=[int(v.split('_')[-1]) for v in new_ids],
                         count=len(new_ids),allocation_sample=new_sample,role_sequence=True,
                         cumulative=grows))
        previous_ids=ids;previous_tokens=tokens
    return rows


def _patterns(template, target_canvas, background):
    """Use complete, unambiguous single-state role sequences for first proof.

    Source overlap of one frame is a sequential handover. Material overlap
    becomes a hold on the corresponding new words, only for distinct layouts.
    """
    sw, sh = template['source_canvas']['width'], template['source_canvas']['height']
    scale = (sw/sh)/(target_canvas['width']/target_canvas['height'])
    candidates, deferred = [], []
    for p in template['patterns']:
        roles = {r['role_id']:r for r in p['roles']}
        eligible = []
        reason = 'no_supported_occurrence'
        for occurrence in template['source_occurrences']:
            if occurrence['pattern_id'] != p['pattern_id']:
                continue
            rows = []
            if occurrence.get('editor_timing_review_pending'):
                reason='editor_timing_review_pending';continue
            portable=occurrence.get('portable_timing')
            if portable is not None and portable.get('status')!='word_event_relative':
                reason='custom_timing_'+portable.get('reason','unsupported');continue
            expected_roles=set(roles)
            if set(roles) != {r['role_id'] for r in occurrence['roles']}:
                reason = 'incomplete_role_inventory'; continue
            for bound in occurrence['roles']:
                role = roles[bound['role_id']]
                a = role['appearance']
                sample = role.get('sample_text_only', '')
                if portable is not None:
                    if bound['states'] and all(t['resolved_appearance']['hidden'] or not t['resolved_text'] for t in bound['states']):
                        expected_roles.discard(bound['role_id']);continue
                    if not bound['states']:
                        if bound.get('pending_element',{}).get('appearance',{}).get('hidden'):
                            expected_roles.discard(bound['role_id']);continue
                        linked=next((op for op in template.get('added_operations',[]) if (op['pattern_id'],op['occurrence_id'],op['role_id'])==(p['pattern_id'],occurrence['occurrence_id'],bound['role_id']) and op.get('source_binding_caption_id')),None)
                        if linked is None:
                            reason='editor_added_role_needs_semantic_binding';break
                        role={**role,'origin':'source_proposal','appearance':linked['resolved_appearance'],'sample_text_only':linked['reference_source_text'],'reference_glyph_text':linked['resolved_text']}
                        a=role['appearance'];sample=role['sample_text_only']
                        bound={**bound,'states':[{**linked,'relative_start_frame':linked['start_frame']-occurrence['reference_frame'],'relative_end_frame':linked['end_frame']-occurrence['reference_frame']}]}
                if role['origin'] != 'source_proposal' or a['hidden'] or not bound['states']:
                    reason = 'hidden_added_or_multi_state_role'; break
                if len(bound['states'])>1:
                    expanded=_multi_state_rows(role,bound)
                    if expanded is None:
                        reason='ambiguous_multi_state_role';break
                    if background=='dark' and any(_luma(r['role']['appearance']['color'])<.42 and not r['role']['appearance'].get('outline') for r in expanded):
                        reason='dark_fill_on_dark_target';break
                    rows.extend(expanded);continue
                state = bound['states'][0]
                if 'fontSize' in state['resolved_appearance']:
                    role={**role,'appearance':copy.deepcopy(state['resolved_appearance']),'reference_glyph_text':state['resolved_text']}
                    a=role['appearance']
                elif any(k in state['resolved_appearance'] for k in ('blurPx','facingX','facingY')):
                    a={**a,**{k:state['resolved_appearance'][k] for k in ('blurPx','facingX','facingY') if k in state['resolved_appearance']}}
                    role={**role,'appearance':a}
                ids = state.get('semantic_ids', [])
                if not ids or not all(re.fullmatch(r'sub_\d+', s) for s in ids):
                    reason = 'unresolved_semantic_order'; break
                count = len(_tokens(sample))
                if not count or count != len(ids):
                    reason = 'role_word_count_uncertain'; break
                if background == 'dark' and _luma(a['color']) < .42 and not a.get('outline'):
                    reason = 'dark_fill_on_dark_target'; break
                rows.append(dict(role=role, state=state, ids=[int(s.split('_')[-1]) for s in ids], count=count))
            if {r['role']['role_id'] for r in rows}!=expected_roles: continue
            portable=occurrence.get('portable_timing')
            if portable is not None and portable.get('status')!='word_event_relative':
                reason='custom_timing_'+portable.get('reason','unsupported');continue
            rows.sort(key=lambda r:min(r['ids']))
            ids = [i for r in rows for i in r['ids']]
            if ids != list(range(min(ids), min(ids)+len(ids))):
                reason = 'ambiguous_or_nonconsecutive_semantic_roles'; continue
            behavior=occurrence.get('editor_temporal_decision',{}).get('mode')
            multi_state=any(r.get('role_sequence') for r in rows)
            if multi_state and behavior=='build':
                reason='whole_composition_build_with_multi_state_roles';continue
            starts = [r['state']['relative_start_frame'] for r in rows]
            # Explicit Persist authorizes simultaneous roles, not source onset
            # order as the new speech order. Consecutive semantic IDs above
            # are still mandatory; each role gets its own target word timing.
            if portable is None and behavior!='persist' and any(a>b+1 for a,b in zip(starts, starts[1:])):
                reason = 'ambiguous_visual_order'; continue
            holds = []
            for i, a in enumerate(rows):
                for j in range(i+1,len(rows)):
                    b=rows[j]
                    if a['role']['role_id']==b['role']['role_id']:continue
                    if behavior=='persist' and any(r['role']['role_id']==a['role']['role_id'] for r in rows[i+1:j]):
                        # This state is replaced before the later role appears.
                        continue
                    sa,sb=a['state'],b['state']
                    overlap=min(sa['relative_end_frame'],sb['relative_end_frame'])-max(sa['relative_start_frame'],sb['relative_start_frame'])
                    if behavior=='persist':overlap=2
                    elif behavior in ('replace','build'):overlap=0
                    if overlap>=2:
                        if _intersects(_box(a['role']['appearance'],scale),_box(b['role']['appearance'],scale)):
                            reason='overlapping_source_glyph_boxes'; holds=None; break
                        fraction=1. if behavior=='persist' else min(1., (sa['relative_end_frame']-sb['relative_start_frame'])/max(1,sb['relative_end_frame']-sb['relative_start_frame']))
                        holds.append((i,j,fraction))
                if holds is None:break
            if holds is None and portable is None:continue
            if portable is not None:holds=[]
            candidate=dict(pattern_id=p['pattern_id'],occurrence_id=occurrence['occurrence_id'],roles=rows,holds=holds,word_count=len(ids),frequency=p['occurrence_count'])
            if behavior in ('replace','persist','build'):
                candidate['temporal_behavior']=behavior
            if portable is not None:
                if portable['word_count']!=len(ids) or set(portable['states'])!={r['state']['caption_id'] for r in rows}:
                    reason='custom_timing_inventory_mismatch';continue
                candidate['portable_timing']=portable
                candidate['temporal_behavior']='custom'
            eligible.append(candidate)
        if eligible:
            # Canonical representative in stored order; frequencies are not quotas.
            candidates.append(next((c for c in eligible if c.get('temporal_behavior')),eligible[0]))
        else:
            deferred.append({'pattern_id':p['pattern_id'],'reason':reason})
    if not any(c['word_count']==1 for c in candidates):
        raise ValueError('no eligible one-word pattern for complete target coverage')
    return candidates,deferred


def adaptation_regions(policy, start, end):
    shots=[s for s in policy['shots'] if s['start_frame']<end and start<s['end_frame']]
    if not shots:raise ValueError('target adaptation has no shot coverage')
    boxes=[s['safe_box'] for s in shots]
    box=[max(b[0] for b in boxes),max(b[1] for b in boxes),min(b[2] for b in boxes),min(b[3] for b in boxes)]
    if box[0]>=box[2] or box[1]>=box[3]:raise ValueError('no common safe zone across target cut')
    return box,shots


def _linear_luma(color):
    vals=[int(color[i:i+2],16)/255 for i in (1,3,5)]
    vals=[v/12.92 if v<=.04045 else ((v+.055)/1.055)**2.4 for v in vals]
    return sum(a*b for a,b in zip(vals,(.2126,.7152,.0722)))


def validate_adaptation(policy, target_sha256, template_sha256, transcript_sha256, canvas, start, end, words):
    if policy.get('schema')!='video_cloner.target_adaptation.v1' or policy.get('origin') not in ('agent_assisted','deterministic_local'):raise ValueError('unsupported target adaptation plan')
    for key,value in [('target_sha256',target_sha256),('template_sha256',template_sha256),('transcript_sha256',transcript_sha256),('canvas',canvas),('source_interval_seconds',[start,end])]:
        if policy.get(key)!=value:raise ValueError('target adaptation identity mismatch: '+key)
    accents=policy['accent_word_indices']
    if len(set(accents))!=len(accents) or not set(accents)<={w['word_index'] for w in words}:raise ValueError('invalid target emphasis inventory')
    cursor=0
    for shot in policy['shots']:
        a,b=shot['start_frame'],shot['end_frame']; box=shot['safe_box']
        if type(a)!=int or type(b)!=int or a!=cursor or not a<b<=canvas['frames']:raise ValueError('invalid shot partition')
        if len(box)!=4 or not all(math.isfinite(x) and .015<=x<=.985 for x in box) or not box[0]<box[2] or not box[1]<box[3]:raise ValueError('invalid target safe zone')
        if not 0<=shot['background_luma_p80']<=1:raise ValueError('invalid background evidence')
        if policy['origin']=='deterministic_local' and not 0<=shot['background_luma_p20']<=shot['background_luma_p80']:raise ValueError('invalid local contrast evidence')
        cursor=b
    if cursor!=canvas['frames']:raise ValueError('incomplete shot partition')
    if not .025<=policy['preferred_primary_height']<=.075:raise ValueError('invalid target glyph height preference')


def _adaptation_cost(candidate, group, policy, source, target):
    # Agent intent identifies meaningful words; recipes supply visual salience.
    # This is a soft matching cost, not a semantic classifier.
    if not policy:return 0.
    try:box,shots=adaptation_regions(policy,group[0]['start_frame'],group[-1]['end_frame'])
    except ValueError:return None
    if len(shots)>1 and len(group)>1:return None
    cost=.25; offset=0; accent=set(policy['accent_word_indices'])
    for r in candidate['roles']:
        a=r['role']['appearance']; chunk=group[offset:offset+r['count']];offset+=r['count']
        rgb=[int(a['color'][i:i+2],16)/255 for i in (1,3,5)]
        sample=r['role']['sample_text_only']; emph=(max(rgb)-min(rgb)>.22 or a['h']>=.045 or (len(sample)>1 and sample.isupper()))
        wanted=any(w['word_index'] in accent for w in chunk)
        cost+=3.0*bool(emph and not wanted)+1.6*bool(wanted and not emph)
        # Prefer observed colors readable on the sampled safe zone. A dark
        # fill is not made white; select a compatible existing recipe instead.
        fg=_linear_luma(a['color']); bg=max(s['background_luma_p80'] for s in shots)
        contrast=(max(fg,bg)+.05)/(min(fg,bg)+.05)
        if policy.get('origin')=='deterministic_local':
            lo=min(s['background_luma_p20'] for s in shots)
            contrast=max((fg+.05)/(bg+.05),(lo+.05)/(fg+.05))
        if contrast<3 and not a.get('outline'):return None
        if contrast<4.5:cost+=.7
        if wanted and fg<.5:cost+=.6
    # Conservative geometry screening of actual co-visible roles. Native
    # measured glyph fit remains the authority, not the length approximation.
    if candidate['holds']:
        apps=[r['role']['appearance'] for r in candidate['roles']]
        height=max(a['y']+a['h']/2 for a in apps)-min(a['y']-a['h']/2 for a in apps)
        if height*.65>box[3]-box[1]:return None
    return cost


def bind(doc, transcript, *, target_sha256, template_sha256, transcript_sha256, target_canvas, start_seconds, end_seconds, background='unknown', intent=None, intent_sha256=None, adaptation=None):
    """Bind one exact target interval. Retain the full transcript as provenance.

    Time is half-open and rebased to target frame zero. No retiming of speech.
    """
    template=doc['static_smart_template']
    if target_sha256==doc['source']['sha256']:
        raise ValueError('cross-source target is identical to reference')
    if transcript.get('success') is not True or not transcript.get('words'):
        raise ValueError('word-level transcript required')
    fps=target_canvas['fps']; total=target_canvas['frames']
    if abs((end_seconds-start_seconds)*fps-total)>1e-6:
        raise ValueError('target interval/frame count mismatch')
    words=[]
    all_words=transcript['words']
    for original in all_words:
        s,e=float(original['start']),float(original['end'])
        if not (math.isfinite(s) and math.isfinite(e) and 0<=s<e):
            raise ValueError('invalid transcript word timing')
        if e<=start_seconds or s>=end_seconds:continue
        if s<start_seconds or e>end_seconds:
            raise ValueError('target interval cuts a transcript word; choose a speech boundary')
        a=round((s-start_seconds)*fps); b=round((e-start_seconds)*fps)
        words.append(dict(word_id=f"target_word_{original['word_index']:04d}",word_index=original['word_index'],text=original['word'],source_start_seconds=s,source_end_seconds=e,start_frame=a,end_frame=max(a+1,b),segment_id=original['segment_id'],probability=original.get('probability')))
    if not words or len({w['word_id'] for w in words})!=len(words):raise ValueError('empty or duplicate target word inventory')
    for i,w in enumerate(words):
        if i+1<len(words):
            w['end_frame']=min(w['end_frame'],words[i+1]['start_frame'])
        if not 0<=w['start_frame']<w['end_frame']<=total:
            raise ValueError('unrepresentable overlapping words at chosen target timebase')
    if adaptation is not None:validate_adaptation(adaptation,target_sha256,template_sha256,transcript_sha256,target_canvas,start_seconds,end_seconds,words)
    candidates,deferred=_patterns(template,target_canvas,background)
    if (intent is None) != (intent_sha256 is None):
        raise ValueError('semantic intent and fingerprint required together')
    if intent is not None:
        labels = _intent_labels(intent, words, target_sha256, transcript_sha256, start_seconds, end_seconds)
        categories = {p['id']: _categories(p) for p in template['editor_draft']['patterns']}
        if set(categories) != {p['pattern_id'] for p in template['patterns']}:
            raise ValueError('semantic pattern identity mismatch')
        if not any(categories.values()):
            raise ValueError('semantic intent requires at least one categorized template pattern')
        for w in words: w['semantic_category'] = labels[str(w['word_index'])]
        for c in candidates: c['semantic_categories'] = categories[c['pattern_id']]

    def semantic_fit(candidate, group):
        if intent is None: return 0
        wanted = {w['semantic_category'] for w in group}
        # Pattern-level flags classify the whole span. Never use a mixed
        # category span as if all its words were accented. Mixed-role mapping
        # is deliberately not inferred from visual appearance here.
        if len(wanted) != 1: return None
        category = next(iter(wanted)); allowed = candidate['semantic_categories']
        if category in allowed: return 0
        if not allowed or 'common' in allowed: return len(group)
        return None  # never use explicitly incompatible accent/detail recipe

    # A group cannot cross a sentence, substantial pause, or segment boundary.
    def valid_group(group):
        return all(a['segment_id']==b['segment_id'] and not re.search(r'[.!?]$',a['text']) and b['source_start_seconds']-a['source_end_seconds']<=.30 for a,b in zip(group,group[1:])) and group[-1]['source_end_seconds']-group[0]['source_start_seconds']<=3.5
    def allocate(candidate, group):
        result=[]; pos=0; cost=0.
        for r in candidate['roles']:
            chunk=group[pos:pos+r['count']]; pos+=r['count']
            sample=r.get('allocation_sample',r['role']['sample_text_only']); text=' '.join(w['text'] for w in chunk)
            # Compare length and grammatical usage, not literal words. Case
            # styling is retained when the source explicitly uses all-caps.
            n=max(1,len(''.join(_tokens(text)))); m=max(1,len(''.join(_tokens(sample))))
            cost+=.65*abs(math.log(n/m))+.65*(_kind(text)!=_kind(sample))
            if r['count']>1:
                cost+=.45*sum((x in FUNCTION)!=(y in FUNCTION) for x,y in zip(_tokens(text),_tokens(sample)))
            style_sample=r['role']['sample_text_only']
            if any(ch.isalpha() for ch in style_sample) and style_sample.isupper() and len(style_sample)>1:
                text=text.upper()
            result.append(dict(r=r,chunk=chunk,text=text,start=chunk[0]['start_frame'],end=chunk[-1]['end_frame']))
        behavior=candidate.get('temporal_behavior')
        if behavior in ('replace','build'):
            for i,row in enumerate(result):
                row['end']=result[i+1]['start'] if i+1<len(result) else group[-1]['end_frame']
                if row['end']<=row['start']:return None
        if any(row['r'].get('role_sequence') for row in result):
            # Keep each role's own sequence. A cumulative state consumes only
            # its new words; the earlier words remain visible in that same slot.
            previous={}
            for row in result:
                r=row['r'];rid=r['role']['role_id'];prior=previous.get(rid)
                if r.get('cumulative'):
                    if prior is None:return None
                    visible=prior.get('visible_words',prior['chunk'])+row['chunk']
                    row['visible_words']=visible
                    row['visible_word_ids']=[w['word_id'] for w in visible]
                    row['text']=' '.join(w['text'] for w in visible)
                    sample=r['role']['sample_text_only']
                    if len(sample)>1 and sample.isupper():row['text']=row['text'].upper()
                previous[rid]=row
        if behavior=='build':
            anchor=result[0]['r']; accumulated=[]; visible=[]
            for row in result:
                accumulated.append(row['text']);visible.extend(w['word_id'] for w in row['chunk'])
                row['text']=' '.join(accumulated);row['r']=anchor;row['visible_word_ids']=visible.copy()
        for i,j,fraction in candidate['holds']:
            a,b=result[i],result[j]; a['end']=max(a['end'],b['start']+max(1,round((b['end']-b['start'])*fraction)))
        # A hold can never extend a state through the next state of its own
        # visual identity. A prefix-growing role is one slot, not stacked copies.
        for i,row in enumerate(result):
            if not row['r'].get('role_sequence'):continue
            next_state=next((v for v in result[i+1:] if v['r']['role']['role_id']==row['r']['role']['role_id']),None)
            if next_state:
                row['end']=min(row['end'],next_state['start'])
                if next_state['r'].get('cumulative'):row['end']=next_state['start']
            if row['end']<=row['start']:return None
        if candidate.get('portable_timing'):
            # Map relative source event relationships to the actual bound word intervals.
            # No source absolute frame offsets travel into target execution.
            def mapped(anchor):
                def event(spec):return group[spec[0]][spec[1]+'_frame']
                a,b=event(anchor['left']),event(anchor['right'])
                return round(a+(b-a)*anchor['fraction'])
            for row in result:
                recipe=candidate['portable_timing']['states'][row['r']['state']['caption_id']]
                row['start']=mapped(recipe['start']);row['end']=mapped(recipe['end'])
                if not group[0]['start_frame']<=row['start']<row['end']<=group[-1]['end_frame']:return None
            for i,a in enumerate(result):
                if any(a['r']['role']['role_id']==b['r']['role']['role_id'] and a['end']>b['start'] for b in result[i+1:]):return None
        if any(not 0<row['end']-row['start']<=240 for row in result):return None
        # Conservative width estimate ONLY to select viable patterns. Resolve
        # measures the actual glyphs later; this does not set native geometry.
        scale=(template['source_canvas']['width']/template['source_canvas']['height'])/(target_canvas['width']/target_canvas['height'])
        boxes=[]
        for row in result:
            a=copy.copy(row['r']['role']['appearance']); sample=row['r']['role']['sample_text_only']
            a['w']*=min(3.,max(.35,len(row['text'])/max(1,len(sample))))
            boxes.append(_box(a,scale))
        if any(result[i]['start']<result[j]['end'] and result[j]['start']<result[i]['end'] and _intersects(boxes[i],boxes[j]) for i in range(len(result)) for j in range(i+1,len(result))):return None
        # Small preference for observed complete compositions over assembling
        # unrelated singletons; frequency is a soft tie-breaker, not a quota.
        cost += .72 - .18*math.log1p(candidate['frequency'])
        return cost,result
    @lru_cache(None)
    def solve(pos):
        if pos==len(words):return (0,0.),[]
        best=None
        for candidate in candidates:
            end=pos+candidate['word_count']
            if end>len(words):continue
            group=words[pos:end]
            if not valid_group(group):continue
            fallback=semantic_fit(candidate,group)
            if fallback is None:continue
            adapt_cost=_adaptation_cost(candidate,group,adaptation,template['source_canvas'],target_canvas)
            if adapt_cost is None:continue
            allocated=allocate(candidate,group)
            if allocated is None:continue
            cost,rows=allocated; cost+=adapt_cost; tail=solve(end)
            if tail is None:continue
            value=((fallback+tail[0][0],cost+tail[0][1]),[(candidate,rows)]+tail[1])
            if best is None or value[0][0]<best[0][0] or (value[0][0]==best[0][0] and value[0][1]<best[0][1]-1e-9):best=value
        return best
    selected=solve(0)
    if selected is None:raise ValueError('cannot bind all target words')
    ops=[]; assignments=[]
    for group_index,(candidate,rows) in enumerate(selected[1],1):
        ids=[]
        for row in rows:
            r=row['r']['role']; n=len(ops)+1; a=copy.deepcopy(r['appearance']); a['hidden']=False
            op=dict(ordinal=n,caption_id=f'target_caption_{n:04d}',pattern_id=candidate['pattern_id'],reference_occurrence_id=candidate['occurrence_id'],role_id=r['role_id'],target_group_id=f'target_group_{group_index:04d}',source_text=row['text'],resolved_text=row['text'],start_frame=row['start'],end_frame=row['end'],resolved_appearance=a,editor_changes={k:v for k,v in a.items() if k!='hidden'},target_word_ids=[w['word_id'] for w in row['chunk']],reference_sample_text=r.get('reference_glyph_text',r['sample_text_only']))
            if candidate.get('temporal_behavior'):
                op['temporal_behavior']=candidate['temporal_behavior']
            if 'visible_word_ids' in row:op['visible_target_word_ids']=row['visible_word_ids']
            if intent is not None:
                category=row['chunk'][0]['semantic_category']
                allowed=candidate['semantic_categories']
                op.update(semantic_category=category, pattern_semantic_categories=list(allowed),
                          semantic_match='matched' if category in allowed else ('fallback_common' if 'common' in allowed else 'fallback_unassigned'))
            ops.append(op);ids.append(n)
        assignments.append(dict(group_id=f'target_group_{group_index:04d}',pattern_id=candidate['pattern_id'],ordinals=ids,simultaneous_holds=len(candidate['holds'])))
    # Track ranks are computed before native mutation. Non-overlap groups may
    # reuse tracks; every overlapping pair preserves the recipe's z ordering.
    for op in sorted(ops,key=lambda o:(o['resolved_appearance']['z'],o['ordinal'])):
        parents=[r for r in ops if 'rank' in r and r['start_frame']<op['end_frame'] and op['start_frame']<r['end_frame']]
        op['rank']=1+max((r['rank'] for r in parents),default=0)
    counts=Counter(w for op in ops for w in op['target_word_ids'])
    if counts!=Counter(w['word_id'] for w in words):raise RuntimeError('target semantic coverage mismatch')
    plan=dict(schema='video_cloner.cross_source_static_plan',schema_version=1,reference=dict(video_id=doc['video_id'],source_sha256=doc['source']['sha256'],template_sha256=template_sha256,source_identity=copy.deepcopy(template['source_identity']),canvas=copy.deepcopy(template['source_canvas'])),target=dict(source_sha256=target_sha256,transcript_sha256=transcript_sha256,canvas=target_canvas,source_interval_seconds=[start_seconds,end_seconds],background=background),target_words=words,excluded_outside_interval_word_ids=[w['word_index'] for w in all_words if w['word_index'] not in {v['word_index'] for v in words}],operations=ops,assignments=assignments,deferred_reference_patterns=deferred,unresolved_reference_operations=copy.deepcopy(template['unresolved_application']),binding_policy='deterministic observed single-state patterns; lexical/length heuristic, not semantic intent; native glyph fit required')
    if intent is not None:
        plan['target']['semantic_intent_sha256']=intent_sha256
        plan['semantic_summary']={
            'target_word_counts':dict(Counter(w['semantic_category'] for w in words)),
            'matched_words':sum(len(o['target_word_ids']) for o in ops if o['semantic_match']=='matched'),
            'fallback_words':sum(len(o['target_word_ids']) for o in ops if o['semantic_match']!='matched'),
            'intent_origin':intent.get('origin','unspecified'),
        }
        plan['binding_policy']='explicit target semantic intent + editor pattern categories; category match before lexical fit; marked common/unassigned fallback; mixed-category compositions deferred'
    if adaptation is not None:
        plan['target_adaptation']=copy.deepcopy(adaptation)
        if adaptation.get('origin')=='deterministic_local':
            from video_cloner.target_compiler import simple_consistency
            plan['consistency_groups']=simple_consistency(plan,adaptation)
        plan['binding_policy']+='; target-aware shot/contrast/emphasis preference'
    return plan
