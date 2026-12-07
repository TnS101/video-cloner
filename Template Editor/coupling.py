"""Editor-only composition proposals. Keep compiler intervals and legacy mapping intact."""
from collections import defaultdict
import re

def couple(items, lifecycle, timeline, frames, fps, close):
    # Evidence is a separate editor proposal; never rewrite compiled states.
    visual = defaultdict(list)
    for comp in lifecycle.get('visual_compositions', []):
        for token in comp.get('tokens', []):
            identity = token.get('visual_event_identity')
            window = token.get('window')
            if identity and isinstance(window, list) and len(window) == 2:
                visual[identity].append({'window': window, 'text': token.get('text'),
                                         'composition': comp.get('composition_id'),
                                         'relation': comp.get('relation', {}).get('mode'),
                                         'provenance': token.get('observation_provenance', [])})
    items = [{**r, 'temporalEvidence': visual.get(r.get('visualIdentity'), [])} for r in items]
    by_identity=defaultdict(list)
    for r in items:
        if r['visualIdentity']: by_identity[r['visualIdentity']].append(r)
    def shot(r):
        return next((t['shot_id'] for t in timeline if t['timeline_start_frame']<=r['start']<t['timeline_end_frame']),None)
    claimed=set(); occurrences=[]
    def add(members, basis):
        if not members:return
        members=sorted(members,key=lambda r:(r['start'],r['ordinal']))
        for r in members:claimed.add(r['id'])
        # Identity-linked successive text states share one editable role, not two stacked copies.
        roles=[]
        for r in members:
            match=next((x for x in roles if r['visualIdentity'] and x['visualIdentity']==r['visualIdentity'] and x['states'][-1]['end']<=r['start']),None)
            if match:match['states'].append(r)
            else:roles.append({**r,'states':[r]})
        for r in roles:
            representative=max(r['states'],key=lambda x:(len(x['text']),x['end']-x['start'],x['start']))
            states=r['states']; r.update(representative);r['states']=states;r['representativeId']=representative['id'];r['id']=states[0]['id'];r['start']=min(x['start'] for x in states);r['end']=max(x['end'] for x in states)
        roles.sort(key=lambda r:(r['y'],r['x'],r['ordinal']))
        start=min(r['start'] for r in members);end=max(r['end'] for r in members)
        available=[f for f in frames if start<=f<end]
        score=lambda f:sum(r['start']<=f<r['end'] for r in members)
        best=max(available,key=lambda f:(score(f),f)) if available else (start+end-1)//2
        occurrences.append({'id':'composition-'+str(min(r['ordinal'] for r in members)), 'frame':best,'start':start,'end':end,'shot':shot(members[0]),'basis':basis,'roles':roles})
    # Use the existing lifecycle composition identity. Larger sets claim shared identities first;
    # ambiguity remains a proposal, never a new detector result.
    candidates=[]
    for c in lifecycle['visual_compositions']:
        ids={t.get('visual_event_identity') for t in c['tokens']}; members={r['id']:r for i in ids if i for r in by_identity[i]}
        grouped=defaultdict(list)
        for r in members.values():grouped[shot(r)].append(r)
        for s,rs in grouped.items():
            if len({r['visualIdentity'] for r in rs})>1:candidates.append((rs,c['composition_id'],s))
    for rs,cid,s in sorted(candidates,key=lambda x:(-len(x[0]),min(r['start'] for r in x[0]))):
        rs=[r for r in rs if r['id'] not in claimed]
        if len(rs)<2:continue
        # Consecutive transcript-only lead-ins touching the observed composition are editor
        # context, NOT asserted visual membership. Never cross a cut or a known visual event.
        lead=min(r['start'] for r in rs); lo=lead
        ordered=sorted(items,key=lambda r:(r['start'],r['ordinal']))
        tentative=[]
        while True:
            prev=next((r for r in reversed(ordered) if r['id'] not in claimed and r['id'] not in {x['id'] for x in rs+tentative} and not r['visualIdentity'] and shot(r)==s and r['start']<lo and lo-1<=r['end']<=lo+1 and lead-r['start']<=round(.5*fps)),None)
            if not prev:break
            tentative.append(prev);lo=prev['start']
        # Also capture fallback concurrent at the start if adjacent in semantic order.
        def sem(r):return {int(m.group()) for v in r.get('semanticIds',[]) if (m:=re.search(r'\d+$',v))}
        known=set().union(*(sem(r) for r in rs+tentative))
        for r in ordered:
            if r['id'] in claimed or r['visualIdentity'] or r in tentative or shot(r)!=s:continue
            if r['start']>=lo and r['end']<=max(x['end'] for x in rs) and any(abs(a-b)<=1 for a in sem(r) for b in known):tentative.append(r)
        add(rs+tentative, 'Lifecycle composition · review'+(' · includes unverified transcript context' if tentative else ''))
    for r in sorted(items,key=lambda r:r['ordinal']):
        if r['id'] in claimed:continue
        # Preserve text variants of the same visual identity where not already assigned.
        add([x for x in by_identity.get(r['visualIdentity'],[r]) if x['id'] not in claimed and shot(x)==shot(r)] if r['visualIdentity'] else [r], 'Single proposal')
    assert sorted(x['id'] for o in occurrences for r in o['roles'] for x in r['states'])==sorted(r['id'] for r in items)
    patterns=[]
    for o in sorted(occurrences,key=lambda x:x['start']):
        rs=o['roles']; found=next((p for p in patterns if len(p['samples'][0]['roles'])==len(rs) and all(close(a,b) for a,b in zip(p['samples'][0]['roles'],rs)) and all(len(a['states'])==len(b['states']) for a,b in zip(p['samples'][0]['roles'],rs))),None)
        if found:found['samples'].append(o)
        else:patterns.append({'id':f'v2p{len(patterns)+1:03}','name':('Single text' if len(rs)==1 else f'{len(rs)} elements')+' · '+' / '.join(r['text'] for r in rs[:5]),'samples':[o]})
    return patterns,occurrences
