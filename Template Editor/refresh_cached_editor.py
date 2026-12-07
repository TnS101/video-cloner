"""Refresh an existing editor workspace without a regression ZIP or re-analysis."""
import hashlib
import json
from pathlib import Path
import sys

MARKER = '<script type="application/json" id="data">'

def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()

def read_json(path):
    return json.loads(path.read_text(encoding='utf-8-sig'))

def hydrate(model, root):
    """Use local lifecycle only when its exact compiler/run provenance matches."""
    states = [t for p in model['patterns'] for s in p['samples']
              for r in s['roles'] for t in (r.get('states') or [r])]
    if all('temporalEvidence' in t for t in states):
        return True
    identity = model['identity']
    reel, run = identity['reel'], identity['run']
    base = root / 'data' / reel
    compiler = base / 'davinci' / (reel + '_mvp_timeline_report.json')
    bridge = base / 'review' / 'f09_static_apply' / run / 'bridge_report.json'
    lifecycle = base / 'analysis' / (reel + '_caption_lifecycle_authority.json')
    try:
        comp = read_json(compiler)
        report = read_json(bridge)
        if (sha(bridge) != identity['bridgeReportSha256'] or report['run_id'] != run
            or comp['output']['sha256'] != identity['fcpxmlSha256']
            or report['phase6']['fcpxml_sha256'] != identity['fcpxmlSha256']
            or sha(lifecycle) != comp['inputs']['caption_lifecycle_sha256']):
            return False
        visual = {}
        for c in read_json(lifecycle)['visual_compositions']:
            for t in c.get('tokens', []):
                k, window = t.get('visual_event_identity'), t.get('window')
                if k and isinstance(window, list) and len(window) == 2:
                    visual.setdefault(k, []).append({'window': window, 'text': t.get('text'),
                        'composition': c.get('composition_id'), 'relation': c.get('relation', {}).get('mode'),
                        'provenance': t.get('observation_provenance', [])})
    except (OSError, ValueError, KeyError, TypeError):
        return False
    for t in states:
        if 'temporalEvidence' not in t:
            t['temporalEvidence'] = visual.get(t.get('visualIdentity'), [])
    return True

def verified_seed(root, model, source):
    """Use the exact original run, not the newest available DNA or selection."""
    from video_cloner.static_template import promote
    from video_cloner.resolve.queue import _fingerprint
    identity=model['identity']; reel,run=identity['reel'],identity['run']
    def require(ok,message):
        if not ok: raise ValueError(message)
    def inside(p):
        p=(root/p).resolve();p.relative_to(root.resolve());return p
    require(Path(reel).name==reel and Path(run).name==run,'invalid source/run')
    command=read_json(root/'.agent'/'commands'/'completed'/(run+'.json'))
    require(command['run_id']==run and command['task']=='VC_FINAL_STATIC_V1','not an exact combined static run')
    payload=command['payload'];phase=command['phase6_command']['payload']
    require(payload['reel_id']==reel and payload['fcpxml_sha256']==identity['fcpxmlSha256'],'source command mismatch')
    report_path=inside(command['report_path']);report=read_json(report_path)
    require(sha(report_path)==identity['bridgeReportSha256'] and report['run_id']==run and report['ok'] is True,'source run report mismatch')
    require(report['phase6']['fcpxml_sha256']==identity['fcpxmlSha256'],'source report XML mismatch')
    for key in ('fcpxml','compiler_report','selection','static','animation'):
        require(sha(inside(payload[key+'_path']))==payload[key+'_sha256'],'source '+key+' changed')
    manifest=read_json(inside(phase['manifest_path']))
    unsigned=dict(manifest);stamp=unsigned.pop('artifact_set_sha256')
    require(_fingerprint(unsigned)==stamp==phase['artifact_set_sha256']==report['phase6']['artifact_set_sha256'],'source manifest mismatch')
    dna_path=inside(manifest['inputs']['editing_dna']['path'])
    require(sha(dna_path)==manifest['inputs']['editing_dna']['sha256'],'source DNA changed')
    dna=read_json(dna_path);selection=read_json(inside(payload['selection_path']))
    require(dna['video_id']==reel and sha(source)==dna['source']['sha256'],'source video fingerprint mismatch')
    require(selection['fcpxml_sha256']==identity['fcpxmlSha256'] and selection['caption_style_sha256']==payload['caption_style_sha256'] and selection['f09_inputs_sha256']=={'static_top3_sha256':payload['static_sha256'],'animation_top3_sha256':payload['animation_sha256']},'source selections mismatch')
    # The cached model must account for the original compiler state inventory.
    rows=read_json(inside(payload['compiler_report_path']))['caption_authority']['execution']
    states=[t for p in model['patterns'] for example in p['samples'] for r in example['roles'] for t in (r.get('states') or [r])]
    require(len(rows)==len(states)==model['count'],'source state count mismatch')
    for r,t in zip(rows,sorted(states,key=lambda t:t['ordinal'])):
        require((r['id'],r['text'],r['start_frame'],r['end_frame'],r.get('semantic_reference_ids',[]),r.get('visual_event_identity'))==(t['id'],t['text'],t['start'],t['end'],t.get('semanticIds',[]),t.get('visualIdentity')),'source state identity mismatch')
    draft={'schema':'vc.visual_pattern_draft.v3','identity':identity,'reviewId':model.get('reviewId'),'scope':'editor_draft_not_native_applied','coordinateSpace':'normalized_top_left_center_and_size','patterns':[{'id':p['id'],'name':p['name'],'sampleIds':[s['id'] for s in p['samples']],'roleCount':len(p['samples'][0]['roles']),'overrides':{},'sampleText':{},'extra':[],'reviewed':False} for p in model['patterns']],'legacyDraft':None,'migrationWarnings':[]}
    return promote(dna,model,draft,selection)


def refresh(root, workspace):
    root=root.resolve()
    if str(root) not in sys.path:sys.path.insert(0,str(root))
    template = (Path(__file__).with_name('pattern_editor.html')).read_text(encoding='utf-8-sig')
    if template.count('__VC_DATA__') != 1:
        raise ValueError('Invalid editor HTML template')
    if not (workspace / 'index.html').is_file():
        raise ValueError('Cached editor workspace missing index.html')
    pages = sorted(workspace.glob('*/review_identity.json'))
    if not pages:
        raise ValueError('No cached review models found')
    pending = []
    for identity_path in pages:
        folder = identity_path.parent
        page = folder / 'index.html'
        html = page.read_text(encoding='utf-8-sig')
        if html.count(MARKER) != 1:
            raise ValueError('Cached model missing: ' + str(page))
        model = json.loads(html.split(MARKER, 1)[1].split('</script>', 1)[0])
        if (model['identity'] != read_json(identity_path) or model['identity']['reel'] != folder.name
            or not model['patterns'] or not all((folder / n).is_file() for n in ('original.mp4', 'black.mp4', 'applied.mp4'))):
            raise ValueError('Incomplete or mismatched cached review: ' + folder.name)
        if not hydrate(model, root):
            print('WARNING: ' + folder.name + ': exact lifecycle unavailable; timing suggestions use cached intervals, missing evidence stays unknown.')
        # Keep the accepted file:// workspace and existing media playback.
        # Embed only a verified canonical seed; otherwise keep draft Save As.
        prior_seed=model.pop('templateSeed',None);model.pop('templateSeedError',None)
        try:
            model['templateSeed']=verified_seed(root,model,folder/'original.mp4')
        except (OSError,ValueError,KeyError,TypeError) as exc:
            if prior_seed is not None:
                from video_cloner.static_template import repromote
                try:
                    repromote(prior_seed,model,prior_seed['static_smart_template']['editor_draft'])
                    model['templateSeed']=prior_seed
                except (ValueError,KeyError,TypeError):
                    pass
            model['templateSeedError']=str(exc)
            print('WARNING: '+folder.name+': portable template save needs matching source artifacts or a loaded canonical template: '+str(exc))
        new = template.replace('__VC_DATA__', json.dumps(model, ensure_ascii=True).replace('<', '\\u003c'))
        pending.append((page, html, new))
    for page, old, new in pending:
        if old != new:
            tmp = page.with_name('index.html.refresh.tmp')
            tmp.write_text(new, encoding='utf-8')
            tmp.replace(page)
    print('Cached workspace refreshed:', workspace)

if __name__ == '__main__':
    refresh(Path(sys.argv[1]), Path(sys.argv[2]))
