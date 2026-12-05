"""Display existing F09 source/candidate comparison PNGs and save editor choices.

No rendering, matching, or Resolve mutation. Static-only review; animation deferred.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import html
import json
import importlib.util
from pathlib import Path


def _read(path: Path) -> dict:
    return json.loads(path.read_text(encoding='utf-8-sig'))


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def read_previous_review(root: Path, video_id: str, fcpxml: Path) -> dict | None:
    """Only reuse a selection whose previous input identities are still valid."""
    base = root / 'data' / video_id
    static_path = base / 'analysis' / f'{video_id}_f09_bridge_top3.json'
    anim_path = base / 'analysis' / f'{video_id}_f09_animation_top3.json'
    style_path = base / 'analysis' / f'{video_id}_caption_style.json'
    try:
        selection = _read(base / 'review/f09_editor_review/editor_selections.json')
        if (selection.get('reel_id') != video_id
                or selection.get('selection_provenance') != 'human_editor_selected_in_html'
                or selection.get('f09_inputs_sha256') != {'static_top3_sha256': _sha(static_path), 'animation_top3_sha256': _sha(anim_path)}
                or selection.get('fcpxml_sha256') != _sha(fcpxml)
                or selection.get('caption_style_sha256') != _sha(style_path)):
            return None
        return {'static': _read(static_path), 'selection': selection}
    except (OSError, ValueError, KeyError):
        return None


def _compatible_previous_rank(previous, static, gid, candidates):
    if not previous:
        return None
    old = previous['static']
    if (old.get('f09_style_grouping') or {}).get('caption_style_sha256') != (static.get('f09_style_grouping') or {}).get('caption_style_sha256'):
        return None
    old_groups = previous['selection'].get('groups') or {}
    def members(doc, group):
        return {eid for eid, value in (doc.get('f09_style_grouping') or {}).get('event_to_group', {}).items() if value == group}
    current = members(static, gid)
    if not current:
        return None
    # Group IDs are run-local: never reuse by ordinal alone. Exact member
    # identities plus identical recipe/effect/face are the conservative case.
    for old_gid, pair in old_groups.items():
        if members(old, old_gid) != current:
            continue
        selected = pair.get('static') or {}
        if selected.get('selected_from_style_id', old_gid) != old_gid:
            continue
        candidate = selected.get('candidate') or {}
        old_choices = (old.get('visual_proofs_by_profile') or {}).get(old_gid, {}).get('top_three_combinations') or []
        rank = selected.get('rank')
        if type(rank) is not int or not 1 <= rank <= len(old_choices) or candidate != old_choices[rank-1]:
            continue
        def compatible(a,b):
            return (a.get('selected_recipe_px') == b.get('selected_recipe_px')
                    and a.get('effect_presence_gate') == b.get('effect_presence_gate'))
        primary = next((r for r,c in candidates.items() if compatible(c,candidate)), None)
        if primary:
            old_backup = selected.get('fallback_rank')
            backup = next((r for r,c in candidates.items() if type(old_backup) is int and 1 <= old_backup <= len(old_choices)
                           and r != primary and compatible(c,old_choices[old_backup-1])), None)
            return primary, backup
    return None


def build_editor_review(root: Path, video_id: str, fcpxml: Path | None = None, previous: dict | None = None) -> dict:
    if not video_id or video_id in ('.', '..') or any(c in video_id for c in '/\\:'):
        raise ValueError('Invalid video ID')
    base = root / 'data' / video_id
    static_path = base / 'analysis' / f'{video_id}_f09_bridge_top3.json'
    anim_path = base / 'analysis' / f'{video_id}_f09_animation_top3.json'
    fcpxml = (fcpxml or base / 'davinci' / f'{video_id}_mvp_timeline.fcpxml').resolve()
    if not fcpxml.is_relative_to(root.resolve()) or not fcpxml.is_file():
        raise ValueError('Missing or invalid FCPXML for caption review')
    caption_style = base / 'analysis' / f'{video_id}_caption_style.json'
    static = _read(static_path)
    animation = _read(anim_path)
    profiles = static.get('visual_proofs_by_profile') or {}
    if not profiles:
        raise ValueError('No F09 static style groups')
    esc = html.escape
    groups, sections, counts = {}, [], {}
    unavailable = []
    compatible_reused = 0
    profile_metadata = {p["style_id"]: p for p in (static.get("f09_style_grouping") or {}).get("profiles", [])}
    for gid, profile in sorted(profiles.items()):
        anim = animation.get('style_groups', {}).get(gid, {})
        # Only the candidates actually rendered in the integrated comparison.
        candidates = {str(i): candidate for i, candidate in enumerate(
            profile.get('top_three_combinations') or [], 1)
            if candidate.get('integrated_status') == 'rendered_provisional_complete_candidate'
            and candidate.get('selected_recipe_px')}
        comparison = Path(str(profile.get('comparison_image') or ''))
        if not comparison.is_absolute():
            comparison = root / comparison
        proof_root = (base / 'analysis' / 'f09_visual_proofs').resolve()
        image_ok = (comparison.is_file() and comparison.suffix.lower() == '.png'
                    and comparison.resolve().is_relative_to(proof_root))
        if not image_ok:
            candidates = {}
        counts[gid] = len(candidates)
        if not candidates:
            unavailable.append(gid)
            continue
        previous_ranks = _compatible_previous_rank(previous, static, gid, candidates)
        if previous_ranks:
            compatible_reused += 1
        default_rank, default_backup = previous_ranks or (next(iter(candidates)), None)
        groups[gid] = {
            'source_text': profile.get('source_text', ''),
            'mechanism_family': anim.get('mechanism_family', 'unknown'),
            'measured_animation_candidates': anim.get('measured_candidates_count', 0),
            'fallback_animation_candidates': anim.get('fallback_candidates_count', 0),
            'candidates': candidates,
            'prefilled_rank': default_rank,
            'prefill_basis': 'compatible_previous_choice' if previous_ranks else 'visual_rank_one_proposal',
            'optional_uncertain': bool(profile_metadata.get(gid, {}).get('optional_uncertain')),
        }
        choices = []
        backup_choices = ['<option value="">Other editor-selected groups (automatic native fallback)</option>']
        for rank, candidate in candidates.items():
            recipe = candidate['selected_recipe_px']
            label = f"#{rank} — {recipe['font_family']} / {recipe['font_face']}"
            if candidate.get("candidate_role") == "contextual_alternative":
                label += " · contextual alternative"
            source = candidate.get('font_source') or {}
            metrics = candidate.get('measured') or {}
            weight = source.get('weight_class')
            if weight is not None:
                label += f" · weight {weight}"
            # Installed font-file location is evidence, not native glyph proof.
            font_path = str(recipe.get('font_file') or '').replace('\\', '/').lower()
            installed = source.get('installed_on_windows')
            if installed is None:
                note = ' · reference library file; Resolve availability unverified' if '/reference_library/' in font_path else ' · Resolve availability checked at application'
            else:
                note = ' · installed file; native availability unverified' if installed else ' · local library file; native availability unverified'
            if 'group_visual_score' in metrics:
                note += (f" · group glyph score {float(metrics['group_visual_score']):.3f}"
                         f" · {metrics.get('group_samples_scored', 0)}/{metrics.get('group_samples_total', 0)} samples")
            checked = ' checked' if rank == default_rank else ''
            selected = ' selected' if rank == default_backup else ''
            choices.append(f'<label class="option"><input type="radio" name="{esc(gid)}" value="{rank}"{checked} required> {esc(label + note)}</label>')
            backup_choices.append(f'<option value="{rank}"{selected}>{esc(label)}</option>')
        choices.append(f'<label class="option"><input type="radio" name="{esc(gid)}" value="none" required> No suitable match (choose a fallback below or do not apply)</label>')
        image = ('<img alt="Original source followed by the rendered candidates in order" src="data:image/png;base64,'
                 + base64.b64encode(comparison.read_bytes()).decode('ascii') + '">') if image_ok else '<p class="notice">Visual proof missing — no candidate can be accepted.</p>'
        source = esc(str(profile.get('source_text') or ''))
        note = '<p class="notice">Fewer than three rendered candidates. No invented alternatives.</p>' if len(candidates) < 3 else ''
        if previous_ranks:
            note += '<p>Compatible previous choice restored.</p>'
        if groups[gid]['optional_uncertain']:
            note += '<p class="notice">Optional / weakly supported style evidence.</p>' 
        evidence = []
        for item in profile.get('group_samples') or []:
            path = Path(str(item.get('image') or ''))
            if not path.is_absolute():
                path = root / path
            if path.is_file() and path.suffix.lower() == '.png' and path.resolve().is_relative_to(proof_root):
                image_data = base64.b64encode(path.read_bytes()).decode('ascii')
                evidence.append(f'<figure><img alt="Actual OCR source crop" src="data:image/png;base64,{image_data}" loading="lazy"><figcaption>{esc(str(item.get("text", "")))} · frame {esc(str(item.get("source_frame", "?")))}</figcaption></figure>')
        evidence_html = ('<h3>Actual source samples used for this group</h3><div class="group-samples">' + ''.join(evidence) + '</div><p>Different-looking source crops indicate a potentially mixed style group; a group score is not proof of an exact font.</p>') if evidence else ''
        sections.append(f'<section id="group-{esc(gid)}"><h2>{esc(gid)} · {source}</h2><p>{len(candidates)} rendered candidates (Top 3 + up to 2) · source frame {esc(str(profile.get("source_frame", "?")))}</p>{note}{evidence_html}<div class="comparison">{image}</div><p>Source is the first panel; previews below it follow the candidate order. Gray margins, when present, are comparison padding, not source pixels.</p><div class="choices">{"".join(choices)}</div><p><label>Optional backup font (rendered candidates): <select name="backup:{esc(gid)}">{"".join(backup_choices)}</select></label></p><p><label>Uncertain/Fallback: <select name="reuse:{esc(gid)}" data-reuse="{esc(gid)}"><option value="">Use this group’s own candidate</option></select></label></p></section>')
    if not groups:
        raise ValueError('No rendered F09 candidates available for any group')
    if unavailable:
        sections.append('<p class="notice">No usable candidate preview for: ' + esc(', '.join(unavailable)) + '. These groups are routed to marked fallbacks; no candidates were invented.</p>')
    # Reuse the production title matcher. It depends on group identity and
    # candidate/none, not on the selected rank. These are proposals, not choices.
    spec = importlib.util.spec_from_file_location('f09_review_apply', Path(__file__).with_name('vc_f09_apply_selected.py'))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    provisional = {'reel_id': video_id, 'groups': {gid: {'static': {'decision': 'candidate'}} for gid in groups}}
    rows, counts_mapping = module.plan_titles(root, provisional, fcpxml, static_doc=static)
    uncertain = {}
    for row in rows:
        if row.get('proposed_style_id'):
            uncertain.setdefault(row['proposed_style_id'], []).append({
                k: row[k] for k in ('ordinal', 'text', 'start_frame', 'duration', 'status')})
    if uncertain:
        sections.append('<h1>Uncertain caption assignments</h1><p>Fallbacks are prefilled from compatible approved-style proposals. No source event is not a visual match. Review or change only when needed.</p>')
        for proposed, members in sorted(uncertain.items()):
            options = ['<option value="">Choose a style group</option>']
            default_group = proposed if proposed in groups else next(iter(groups))
            for gid, g in groups.items():
                if not g['candidates']:
                    continue
                selected = " selected" if gid == default_group else ""
                options.append(f'<option value="{esc(gid)}"{selected}>{esc(gid + " · " + str(g["source_text"]) + (" (suggested)" if gid == default_group else ""))}</option>')
            titles = ''.join(f'<li>#{r["ordinal"]} · frame {r["start_frame"]} · {esc(r["text"])} ({esc(r["status"])})</li>' for r in members)
            sections.append(f'<section><h2>{esc(proposed)} · {len(members)} uncertain captions</h2><ul>{titles}</ul><label>Reuse selected style: <select name="assign:{esc(proposed)}" required>{"".join(options)}</select></label><p class="assignment-preview" data-proposal="{esc(proposed)}"></p></section>')
    payload = {
        'schema': 'vc_f09.editor_selections.v1',
        'reel_id': video_id,
        'selection_provenance': 'human_editor_selected_in_html',
        'f09_inputs_sha256': {'static_top3_sha256': _sha(static_path),
                              'animation_top3_sha256': _sha(anim_path)},
        'fcpxml_sha256': _sha(fcpxml),
        'caption_style_sha256': _sha(caption_style),
        'uncertain_groups': uncertain,
        'apply_status': 'not_applied_to_resolve',
        'editing_dna_modified': False,
        'groups': groups,
    }
    # Data stays data, including OCR text containing HTML or script delimiters.
    data = json.dumps(payload, ensure_ascii=True).replace('<', '\\u003c')
    out = base / 'review' / 'f09_editor_review' / 'index.html'
    out.parent.mkdir(parents=True, exist_ok=True)
    document = '''<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1"><title>F09 Static Editor Review</title>
<style>body{font:16px system-ui,sans-serif;background:#15171b;color:#e8eaed;margin:0}main{max-width:1020px;margin:auto;padding:24px}h1{margin-bottom:6px}h2{font-size:20px;margin-top:0}section{background:#20232a;border:1px solid #444a55;border-radius:12px;padding:20px;margin:20px 0}p{line-height:1.5;color:#c6cad2}.notice{color:#ffd08a}.comparison{overflow:auto}img{display:block;max-width:100%;height:auto;border-radius:5px}.group-samples{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:10px}.group-samples figure{margin:0;background:#17191e;border-radius:6px;padding:8px}.group-samples img{width:100%;height:90px;object-fit:contain}.group-samples figcaption{font-size:12px;margin-top:6px;color:#c6cad2}.choices{display:grid;gap:8px}.option{padding:12px;border:1px solid #565d69;border-radius:8px;cursor:pointer}.option:has(input:checked){background:#2c4358;border-color:#8ac1ff}button{font:inherit;font-weight:600;padding:13px 20px;border:0;border-radius:8px;background:#b8d8ff;color:#101925;cursor:pointer}select{max-width:100%;font:inherit;background:#262c35;color:#e8eaed;border:1px solid #565d69;border-radius:6px;padding:8px}button:disabled{opacity:.45;cursor:not-allowed}.footer{position:sticky;bottom:0;background:#15171bf5;border-top:1px solid #444a55;padding:12px 0}#status{margin-left:12px}</style></head><body><main>
<h1>F09 · Static editor review</h1><p>Reel: __REEL__ · Visual rank one is prefilled; compatible previous choices are restored. Change only necessary choices, then confirm the review. These are existing F09 previews, not native Resolve renders. Animation is deferred. If Resolve cannot render a selected family/face, the approved backup, then other selected groups are tried with native glyph measurement. If none works, Arial Regular is tried as an explicitly reported emergency font.</p>
<form id="review">__SECTIONS__<div class="footer"><button id="save" type="submit" disabled>Download editor selections</button><span id="status" role="status"></span></div></form></main>
<script id="input-data" type="application/json">__DATA__</script><script>
const input = JSON.parse(document.getElementById('input-data').textContent);
const form = document.getElementById('review'), button = document.getElementById('save'), status = document.getElementById('status');
const entries = Object.entries(input.groups);
for(const el of form.querySelectorAll('select[data-reuse]')){
 for(const [id,g] of entries){if(id===el.dataset.reuse)continue;const opt=document.createElement('option');opt.value=id;opt.textContent=id+' · '+g.source_text;el.append(opt);}}
function collect(){const choices=new FormData(form);return entries.map(([id,g])=>{
 const target=choices.get('reuse:'+id)||id, rank=choices.get(target), source=input.groups[target];
 const candidate=source?.candidates?.[rank];
 const direct=target===id||!choices.get('reuse:'+target);
 return {id,g,target,rank,candidate,valid:!!candidate&&direct};});}
function assignments(){const choices=new FormData(form);return Object.fromEntries(Object.keys(input.uncertain_groups).map(id=>[id,choices.get('assign:'+id)]));}
function refresh(){const chosen=collect(), values=new FormData(form), byId=Object.fromEntries(chosen.map(c=>[c.id,c]));
 const valid=chosen.filter(c=>c.valid).length, assigned=assignments();
 const approved=Object.values(assigned).filter(id=>byId[id]?.valid).length;
 for(const el of document.querySelectorAll('.assignment-preview')){const c=byId[assigned[el.dataset.proposal]];el.replaceChildren();if(c?.valid){const r=c.candidate.selected_recipe_px;const a=document.createElement('a');a.href='#group-'+c.target;a.textContent='Fallback: '+r.font_family+' / '+r.font_face;el.append(a);}}
 const backupsValid=chosen.every(c=>{const b=values.get('backup:'+c.id);return c.target!==c.id||!b||(b!==c.rank&&Object.hasOwn(c.g.candidates,b));});
 button.disabled=valid!==entries.length||approved!==Object.keys(assigned).length||!backupsValid;
 status.textContent=`${valid}/${entries.length} style groups · ${approved}/${Object.keys(assigned).length} marked fallback groups`+(!backupsValid?' · Backup must differ from primary.':'')+(valid!==entries.length?' · Choose real candidates or a directly selected fallback; no fallback chains.':'');}
form.addEventListener('change',refresh);
form.addEventListener('submit',event=>{event.preventDefault();refresh();if(button.disabled)return;
const {uncertain_groups,...identity}=input;const output={...identity,groups:{},confirmed_style_groups:assignments()};const values=new FormData(form);
for(const c of collect()){const {id,g,target,rank,candidate}=c;const {candidates,prefilled_rank,prefill_basis,...metadata}=g;
 const backup=target===id?values.get('backup:'+id):null;
 output.groups[id]={...metadata,static:{decision:'candidate',rank:Number(rank),fallback_rank:backup?Number(backup):null,source:'f09_static_top3',candidate,selected_from_style_id:target,choice_provenance:target!==id?'editor_group_fallback':rank===prefilled_rank?prefill_basis:'editor_changed_candidate',renderer_verified:false,resolve_applied:false},
 animation:{decision:'none',rank:null,source:'deferred_static_only',candidate:null,source_similarity_verified:false,resolve_applied:false,verified_native_setting_path_at_selection:null}};}
const blob=new Blob([JSON.stringify(output,null,2)+'\\n'],{type:'application/json'});const url=URL.createObjectURL(blob);const a=document.createElement('a');a.href=url;a.download=input.reel_id+'_editor_selections.json';a.click();setTimeout(()=>URL.revokeObjectURL(url),1000);status.textContent='Selections downloaded. Import the JSON and run the existing static application.';});refresh();
</script></body></html>'''
    # Replace template placeholders in one pass; don't interpret source text as template syntax.
    import re
    replacements = {'__REEL__': esc(video_id), '__SECTIONS__': ''.join(sections), '__DATA__': data}
    document = re.sub(r'__REEL__|__SECTIONS__|__DATA__', lambda m: replacements[m.group()], document)
    out.write_text(document, encoding='utf-8')
    return {'status': 'ready', 'unavailable_groups': unavailable, 'compatible_choices_reused': compatible_reused,
            'output_path': str(out), 'selectable_counts_by_group': counts,
            'caption_mapping': counts_mapping, 'uncertain_caption_groups': len(uncertain),
            'selection_filename': f'{video_id}_editor_selections.json'}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('reel')
    parser.add_argument('--fcpxml', type=Path, help='Exact published FCPXML to review')
    args = parser.parse_args()
    print(json.dumps(build_editor_review(Path(__file__).resolve().parents[2], args.reel, args.fcpxml), indent=2))
