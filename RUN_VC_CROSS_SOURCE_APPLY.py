"""Prepare one new-source static plan, queue a single existing Bridge job, collect proof."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import shutil
import subprocess
import time
import zipfile

from video_cloner.config import RuntimeConfig
from video_cloner.cross_source_template import bind, with_semantic_categories
from video_cloner.resolve import queue
from video_cloner.resolve.fcpxml import build_full_timeline_fcpxml
from video_cloner.static_template import load_json, load_template, sha, write_json, promote, repromote


def require(ok, reason):
    if not ok: raise RuntimeError(reason)


def promote_editor_draft(doc, draft, model_path):
    """Use the exact original model for structural edits, not a forged binding."""
    if model_path.suffix.lower()=='.html':
        html=model_path.read_text(encoding='utf-8-sig')
        marker='<script type="application/json" id="data">'
        require(html.count(marker)==1,'editor model unavailable')
        model=json.loads(html.split(marker,1)[1].split('</script>',1)[0])
    else:
        model=load_json(model_path)
    return repromote(doc,model,draft)


def probe_video(probe, path):
    value=json.loads(subprocess.check_output([probe,'-v','error','-select_streams','v:0','-show_entries','stream=width,height,avg_frame_rate,nb_frames,duration','-of','json',str(path)],text=True))
    return value['streams'][0]


def prepare(root, folder, args, config, run_id):
    ffmpeg=shutil.which(config.ffmpeg)
    require(ffmpeg,'configured FFmpeg unavailable')
    probe=shutil.which(str(Path(ffmpeg).with_name('ffprobe'+Path(ffmpeg).suffix))) or shutil.which('ffprobe')
    require(probe,'FFprobe unavailable')
    probe=str(Path(probe).resolve())
    with zipfile.ZipFile(args.input_zip) as z:
        names=z.namelist()
        require(len(names)==len(set(names)),'duplicate input archive entries')
        raw_names=[n for n in names if Path(n).name==n and Path(n).stem=='Target_Raw' and Path(n).suffix.lower() in ('.mp4','.mov','.mkv','.m4v')]
        require(len(raw_names)==1,'one Target_Raw video required')
        required=['Input_Identity.json','Static_Smart_Template.json','Target_Transcript.json',raw_names[0]]
        for name in required:
            with z.open(name) as src,(folder/name).open('xb') as dst:shutil.copyfileobj(src,dst)
    source_identity=load_json(folder/'Input_Identity.json')
    template_path=folder/'Static_Smart_Template.json'; raw=folder/raw_names[0]; transcript_path=folder/'Target_Transcript.json'
    require(source_identity.get('status')=='ready','input transcription not ready')
    for key,path in [('template_sha256',template_path),('target_sha256',raw),('transcript_sha256',transcript_path)]:
        require(sha(path)==source_identity.get(key),f'input {key} mismatch')
    doc=load_template(template_path); transcript=load_json(transcript_path)
    require(source_identity['reference_video_id']==doc['video_id'] and source_identity['reference_source_sha256']==doc['source']['sha256'],'reference identity mismatch')
    require(source_identity['word_count']==len(transcript['words']),'target transcript count mismatch')
    require(sha(raw)!=doc['source']['sha256'],'target is reference video')
    if getattr(args,'template',None):
        # The target transcript belongs to the raw video, not to the reference.
        # Verify the original input ZIP first, then explicitly replace its reference.
        replacement_sha=sha(args.template)
        replacement=load_template(args.template)
        require(replacement['source']['sha256']!=sha(raw),'target is replacement reference video')
        template_path.rename(folder/'Input_Zip_Static_Smart_Template.json')
        shutil.copy2(args.template,folder/'Selected_Template.json')
        require(sha(folder/'Selected_Template.json')==replacement_sha,'selected template changed during preparation')
        doc=load_template(folder/'Selected_Template.json')
        require(doc['source']['sha256']!=sha(raw),'target is replacement reference video')
        # Queue canonical v1 so existing consumers always see the current edits.
        write_json(template_path,doc)
    intent_path=None
    if args.semantic_draft:
        require(args.intent, 'semantic draft requires target intent')
        draft_path=folder/'Semantic_Editor_Draft.json'
        shutil.copy2(args.semantic_draft,draft_path)
        doc=promote_editor_draft(doc,load_json(draft_path),args.editor_model) if args.editor_model else with_semantic_categories(doc,load_json(draft_path))
        # Preserve the verified original template and its original Input_Identity.
        template_path.rename(folder/'Original_Static_Smart_Template.json')
        write_json(template_path,doc)
    if args.intent:
        intent_path=folder/'Target_Intent.json'
        shutil.copy2(args.intent,intent_path)
    info=probe_video(probe,raw); W,H=info['width'],info['height']; fps=args.fps
    require(0<=args.start<args.end<=float(info['duration'])+1e-6,'target interval outside source')
    require(abs(args.start*fps-round(args.start*fps))<1e-6 and abs(args.end*fps-round(args.end*fps))<1e-6,'proof interval must align with target timeline frames')
    total=round((args.end-args.start)*fps)
    canvas={'width':W,'height':H,'fps':fps,'frames':total}
    plan_path=folder/'Target_Application_Plan.json'
    if not getattr(args,'target_adapt',False):
        plan=bind(doc,transcript,target_sha256=sha(raw),template_sha256=sha(template_path),transcript_sha256=sha(transcript_path),target_canvas=canvas,start_seconds=args.start,end_seconds=args.end,background=args.background,intent=load_json(intent_path) if intent_path else None,intent_sha256=sha(intent_path) if intent_path else None)
        write_json(plan_path,plan)
        print(f'Bound {len(plan["target_words"])} words to {len(plan["operations"])} captions across {len(plan["assignments"])} groups.',flush=True)
    proof_source=folder/'Target_Proof_Source.mp4'; video=folder/'Target_Video.mp4'; audio=folder/'Target_Audio.wav'
    # Exact selected interval; do not mutate the source or rerun Whisper on an
    # already fingerprinted transcript. Same CFR conversion as current compiler.
    subprocess.run([ffmpeg,'-hide_banner','-loglevel','error','-nostdin','-n','-ss',str(args.start),'-i',str(raw),'-t',str(total/fps),'-map','0:v:0','-map','0:a:0','-vf',f'fps={fps}','-c:v','libx264','-preset','veryfast','-crf','18','-c:a','aac','-ar','48000','-ac','2','-movflags','+faststart',str(proof_source)],check=True)
    subprocess.run([ffmpeg,'-hide_banner','-loglevel','error','-nostdin','-n','-i',str(proof_source),'-map','0:v:0','-c','copy','-an',str(video)],check=True)
    subprocess.run([ffmpeg,'-hide_banner','-loglevel','error','-nostdin','-n','-i',str(proof_source),'-vn','-ar','48000','-ac','2','-c:a','pcm_s16le','-t',str(total/fps),str(audio)],check=True)
    for media in (proof_source,video):
        v=probe_video(probe,media)
        require((v['width'],v['height'])==(W,H) and v['avg_frame_rate']==f'{fps}/1' and int(v['nb_frames'])==total,f'proof media format mismatch {v}')
    adaptation_path=None
    if getattr(args,'target_adapt',False):
        from video_cloner.target_compiler import make_adaptation
        if args.intent:raise ValueError('explicit semantic intent and local target adaptation are separate modes')
        preferences=load_json(args.consistency_groups) if args.consistency_groups else None
        policy=make_adaptation(doc,transcript,proof_source,target_sha256=sha(raw),template_sha256=sha(template_path),transcript_sha256=sha(transcript_path),target_canvas=canvas,start_seconds=args.start,end_seconds=args.end,lock_mode=args.consistency,consistency_groups=preferences)
        adaptation_path=folder/'Target_Adaptation.json';write_json(adaptation_path,policy)
        plan=bind(doc,transcript,target_sha256=sha(raw),template_sha256=sha(template_path),transcript_sha256=sha(transcript_path),target_canvas=canvas,start_seconds=args.start,end_seconds=args.end,background=args.background,adaptation=policy)
        write_json(plan_path,plan)
        print(f'Local adaptation: {len(policy["shots"])} shots, {len(plan["operations"])} captions, {len(plan["consistency_groups"])} locked visual groups.',flush=True)
    name='VC_CROSS_SOURCE_'+run_id[-12:]
    timeline=name+'_STATIC'; fcpxml=folder/'Target_Timeline.fcpxml'
    # Reuse the current compiler for V1/A1; no dummy source captions or F09
    # reference matcher. The bridge validates the imported base directly.
    xml=build_full_timeline_fcpxml(cues=[],video_clips=[{'name':'VC Target Footage','timeline_start_frame':0,'timeline_end_frame':total,'timeline_duration_frames':total,'source_start_frame':0}],style={},cue_styles=None,fps=fps,width=W,height=H,timeline_name=timeline,title_prefix='VC Target',fcpxml_version='1.10',effect_uid='.../Titles.localized/Bumper:Opener.localized/Basic Title.localized/Basic Title.moti',title_lane=1,position_mode='center',position_x=.5,position_y=.5,video_path=str(video),audio_path=str(audio),include_audio=True,transition_mode='none')
    fcpxml.write_text(xml,encoding='utf-8')
    files={label:{'path':path.relative_to(root).as_posix(),'sha256':sha(path)} for label,path in [('template',template_path),('raw',raw),('transcript',transcript_path),('plan',plan_path),('proof_source',proof_source),('video',video),('audio',audio),('fcpxml',fcpxml)]}
    if adaptation_path:files['adaptation']={'path':adaptation_path.relative_to(root).as_posix(),'sha256':sha(adaptation_path)}
    if intent_path: files['intent']={'path':intent_path.relative_to(root).as_posix(),'sha256':sha(intent_path)}
    # Exporters consume the established combined job's field names; this is
    # merely their target context, not a Phase6/F09 reconstruction command.
    p=folder.relative_to(root).as_posix()
    command={'schema_version':1,'run_id':run_id,'task':'VC_CROSS_SOURCE_STATIC_V1','mode':'cross_source_static_apply','module':'resolve_workspace/modules/vc_cross_source_apply.py','payload':{'repository_root':str(root),'expected_project':name,'target_timeline_name':timeline,'files':files},'phase6_command':{'payload':{'expected_project':name,'proof_ffprobe':probe,'proof_source_path':str(proof_source)}},'report_path':f'{p}/bridge_report.json','status_path':f'{p}/bridge_status.json','log_path':f'{p}/bridge.log'}
    write_json(folder/'Queued_Command.json',command)
    return command


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--input-zip',required=True,type=Path)
    parser.add_argument('--start',type=float,required=True)
    parser.add_argument('--end',type=float,required=True)
    parser.add_argument('--fps',type=int,default=24)
    parser.add_argument('--background',choices=('dark','unknown'),default='unknown')
    parser.add_argument('--semantic-draft',type=Path,help='Editor draft (semantic/temporal metadata; structural edits require --editor-model)')
    parser.add_argument('--editor-model',type=Path,help='Exact editor index.html or source model JSON for merge/split promotion')
    parser.add_argument('--template',type=Path,help='Explicit saved Smart Template; portable or canonical v1')
    parser.add_argument('--intent',type=Path,help='Exact transcript-bound semantic intent JSON')
    parser.add_argument('--offline-only',action='store_true',help='Compile actual inputs; do not queue or open Resolve')
    parser.add_argument('--target-adapt',action='store_true',help='Generate target-aware Editing Plan locally from actual target footage')
    parser.add_argument('--consistency',choices=('simple','off'),default='simple')
    parser.add_argument('--consistency-groups',type=Path,help='Optional JSON list of explicitly selected visual group ids and pattern_ids')
    args=parser.parse_args()
    require(not args.consistency_groups or args.target_adapt,'consistency groups require local target adaptation')
    require(not args.editor_model or args.semantic_draft,'editor model requires a draft')
    root=Path(__file__).resolve().parent
    require(Path.cwd().resolve()==root,'run from repository root')
    require(1<=args.fps<=120,'unsupported target timebase')
    config=RuntimeConfig.load(root)
    require(config.data_root==root/'data' and config.state_root==root/'.agent','existing Bridge repository layout required')
    state=root/'.agent/commands'
    for name in ('pending','running','completed','failed'):(state/name).mkdir(parents=True,exist_ok=True)
    def idle():return not any(p for name in ('pending','running') for p in (state/name).glob('*.json'))
    if not args.offline_only:require(idle(),'existing Bridge job pending/running')
    run_id=queue.allocate_run_id(); folder=root/'data'/'_cross_source'/run_id; folder.mkdir(parents=True,exist_ok=False)
    filename=f'VC_CROSS_SOURCE_STATIC_V1_{run_id}.json'
    try:
        command=prepare(root,folder,args,config,run_id)
        if args.offline_only:
            print('Offline input/plan/FCPXML ready:',folder,flush=True)
            return 0
        require(idle(),'existing Bridge job pending/running')
        queue.write_json(state/'pending'/filename,command)
        print(f'Queued: {run_id}\nIn Resolve: Workspace > Scripts > VC_Run_Agent_Task (once).',flush=True)
        deadline=time.monotonic()+7200
        terminal=None
        while time.monotonic()<deadline:
            for name in ('completed','failed'):
                path=state/name/filename
                if path.is_file():terminal=path;break
            if terminal:break
            time.sleep(1)
        require(terminal is not None,f'exact Bridge run has not terminated: {run_id}')
        shutil.copy2(terminal,folder/'Terminal_Command.json')
        report=load_json(folder/'bridge_report.json')
        require(report['run_id']==run_id,'Bridge report identity mismatch')
        print('Bridge result:',report.get('ok'),'failed stage:',report.get('failed_stage'),flush=True)
        return 0 if report.get('ok') else 1
    except BaseException as exc:
        write_json(folder/'Runner_Error.json',{'run_id':run_id,'error':f'{type(exc).__name__}: {exc}'})
        print(f'Runner error: {exc}',flush=True)
        return 1
    finally:
        if not args.offline_only:
            dest=Path.home()/'Downloads'/f'VC_CROSS_SOURCE_RESULT_{run_id}.zip'
            require(not dest.exists(),'result archive already exists')
            with zipfile.ZipFile(dest,'x',compression=zipfile.ZIP_DEFLATED,compresslevel=1) as z:
                for path in sorted(folder.iterdir()):
                    if path.is_file() and path.name not in ('Target_Video.mp4','Target_Audio.wav'):
                        z.write(path,path.name)
            print('UPLOAD THIS ZIP:',dest,flush=True)


if __name__=='__main__':raise SystemExit(main())
