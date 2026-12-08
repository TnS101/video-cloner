"""Apply a saved static Smart Template through the existing combined F09 pipeline.

Apply explicit editor properties, timed new elements, and requested caption layer order.
Keep source identities and accepted static geometry intact.
"""
from pathlib import Path
import copy
import importlib.util
import json
import math
import traceback

MODULE_DIR=Path(__file__).resolve().parent

def _load(name,path):
    spec=importlib.util.spec_from_file_location(name,path)
    module=importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module

def _require(ok,reason):
    if not ok:raise RuntimeError(reason)

def _one_tool(flash,comp,regid):
    tools=[t for t in flash.fusion_tools(comp) if flash.fusion_tool_regid(t)==regid]
    _require(len(tools)==1,f'expected one {regid}, got {len(tools)}')
    return tools[0]

def _carrier_map(timeline,flash,applied,states):
    base=int(applied['phase6']['target']['snapshot']['video_track_count'])
    count=int(timeline.GetTrackCount('video'))
    start=int(timeline.GetStartFrame())
    found={}
    for track in range(base+1,count+1):
        for item in timeline.GetItemListInTrack('video',track) or []:
            name=flash.item_name(item)
            _require(name.startswith('VC_F09_CAP_'),f'unexpected overlay {name}')
            ordinal=int(name[len('VC_F09_CAP_'):])
            _require(ordinal not in found and ordinal in states,f'unknown/duplicate carrier {ordinal}')
            r=states[ordinal]
            _require(flash.item_start(item)==start+r['start_frame'] and
                     flash.item_duration(item)==r['end_frame']-r['start_frame'],
                     f'carrier timing mismatch {ordinal}')
            found[ordinal]=item
    _require(set(found)==set(states),'carrier inventory mismatch')
    return found

def _all_states(template):
    rows=[t for o in template['source_occurrences'] for r in o['roles'] for t in r['states']]
    states={r['ordinal']:r for r in rows}
    _require(len(states)==len(rows)==template['source_state_count'],'template states mismatch')
    return states

def _face_weight(face):
    n=face.casefold().replace(' ','').replace('-','')
    for key,weight in (('black',900),('heavy',900),('extrabold',800),('ultrabold',800),('semibold',600),('demibold',600),('bold',700),('medium',500),('extralight',200),('ultralight',200),('thin',100),('light',300)):
        if key in n:return weight
    return 400

def _face_italic(face):
    return 'italic' in face.casefold() or 'oblique' in face.casefold()

def native_face(a,inventory):
    """Same-family native face only. Match the editor's additive B/I toggles."""
    family,face=a['font'],a['face']
    base=inventory.get(family,{}).get(face,{})
    weight=int(base.get('weight') or _face_weight(face))
    italic=bool(base.get('italic',_face_italic(face)))
    target_weight=max(700,weight) if a['bold'] else weight
    target_italic=italic or a['italic']
    if (weight,italic)==(target_weight,target_italic):return face
    options=[]
    for name,meta in inventory.get(family,{}).items():
        w=int(meta.get('weight') or _face_weight(name))
        i=bool(meta.get('italic',_face_italic(name)))
        if i!=target_italic or (a['bold'] and w<700):continue
        options.append((abs(w-target_weight),name.casefold(),name))
    return min(options)[2] if options else None

def _format_resolution(a,inventory):
    """Prefer a real same-family face; only synthetic italic is a fallback."""
    face=native_face(a,inventory)
    if face is not None:return face,False
    if a['italic']:
        upright=dict(a,italic=False)
        face=native_face(upright,inventory)
        if face is not None:return face,True
    return None,False

def _live_font_inventory(resolve,inventory,families):
    """Fusion's actual style names include faces missed by file-level scans."""
    result=copy.deepcopy(inventory)
    try:
        listed=resolve.Fusion().FontManager.GetFontList()
        if not isinstance(listed,dict) or not listed:
            return result,'windows_inventory_only'
        for family in families:
            styles=listed.get(family)
            if isinstance(styles,dict) and styles:
                known=result.get(family,{})
                result[family]={name:known.get(name,{}) for name in styles if isinstance(name,str)}
        return result,'fusion_font_manager'
    except Exception:
        return result,'windows_inventory_only'

def diagnostic_plan(template,inventory=None):
    """Project supported operations; do not mutate saved template."""
    ops=[];deferred=copy.deepcopy(template['unresolved_application'])
    inventory=inventory or {}
    for original in template['explicit_operations']+template.get('added_operations',[]):
        op=copy.deepcopy(original);a=op['resolved_appearance'];changes=op['editor_changes']
        if not a['hidden'] and (a['bold'] or a['italic']):
            face,synthetic=_format_resolution(a,inventory)
            if face is None:
                # A missing real bold face must not erase a supported italic request.
                if a['bold']:
                    deferred.append({'caption_id':op['caption_id'],'ordinal':op['ordinal'],'field':'bold','requested':True,'reason':'requested_bold_has_no_matching_native_face'})
                    a['bold']=False
                    changes.pop('bold',None)
                    face,synthetic=_format_resolution(a,inventory)
            if face is None:
                deferred.append({'caption_id':op['caption_id'],'ordinal':op['ordinal'],'field':'italic','requested':a['italic'],'reason':'requested_formatting_has_no_matching_native_face'})
                a['italic']=False
                changes.pop('italic',None)
                face=a['face']
            op['native_face']=face
            if synthetic:op['synthetic_italic']=True
        if changes:ops.append(op)
    return ops,deferred

def _rgb(hexcolor,n):
    return {f'{key}{n}':int(hexcolor[i:i+2],16)/255 for key,i in zip(('Red','Green','Blue'),(1,3,5))}

EFFECT_KEYS={'opacity','shadow','shadowColor','shadowBlur','shadowX','shadowY','outline','outlineColor','outlineWidth'}
OUTLINE_ELEMENT=2
LEGACY_SHADOW_ELEMENT=3
SHADOW_ELEMENT=4

def _value_equal(a,b,eps=1e-9):
    if isinstance(a,(int,float)) and isinstance(b,(int,float)):
        return abs(float(a)-float(b))<=eps
    if isinstance(a,(list,tuple)) and isinstance(b,(list,tuple)) and len(a)==len(b):
        return all(_value_equal(x,y,eps) for x,y in zip(a,b))
    if isinstance(a,dict) and isinstance(b,dict) and set(a)==set(b):
        return all(_value_equal(a[k],b[k],eps) for k in a)
    return a==b

def _snapshot_signature(flash,comp,text,merge,frame):
    sig={'text':{},'transforms':[]}
    for k in ('StyledText','Font','Style','Size','Center','Red1','Green1','Blue1'):
        read=flash.read_input(text,k,frame)
        if read.get('ok'):sig['text'][k]=read.get('value')
    for tool in [t for t in flash.fusion_tools(comp) if flash.fusion_tool_regid(t)=='Transform']:
        row={}
        for k in ('UseSizeAndAspect','Center','Pivot','XSize','YSize','Angle'):
            read=flash.read_input(tool,k,frame)
            if read.get('ok'):row[k]=read.get('value')
        sig['transforms'].append((tool,row))
    read=flash.read_input(merge,'Blend',frame)
    if read.get('ok'):sig['merge_blend']=read.get('value')
    return sig

def _verify_signature(flash,frame,sig,text,merge):
    mismatches=[]
    for k,expected in sig['text'].items():
        actual=flash.read_input(text,k,frame)
        if not actual.get('ok') or not _value_equal(actual.get('value'),expected):
            mismatches.append(('text',k,expected,actual.get('value')))
    for tool,row in sig['transforms']:
        for k,expected in row.items():
            actual=flash.read_input(tool,k,frame)
            if not actual.get('ok') or not _value_equal(actual.get('value'),expected):
                mismatches.append(('transform',tool,k,expected,actual.get('value')))
    if 'merge_blend' in sig:
        actual=flash.read_input(merge,'Blend',frame)
        if not actual.get('ok') or not _value_equal(actual.get('value'),sig['merge_blend']):
            mismatches.append(('merge','Blend',sig['merge_blend'],actual.get('value')))
    return mismatches

def _restore_signature(writer,sig,text,merge):
    rows=[]
    if sig['text']:rows += writer(text,{k:v for k,v in sig['text'].items()})['rows']
    for tool,row in sig['transforms']:
        if row:rows += writer(tool,row)['rows']
    if 'merge_blend' in sig:rows += writer(merge,{'Blend':sig['merge_blend']})['rows']
    return rows

def _upstream(flash,tool,input_name):
    inp=flash.find_input_object(tool,input_name)
    _require(inp is not None,f'input missing: {input_name}')
    out=flash.safe_call(inp,'GetConnectedOutput',default=None)
    _require(out is not None,f'input disconnected: {input_name}')
    upstream=flash.safe_call(out,'GetTool',default=None)
    _require(upstream is not None,f'upstream tool missing: {input_name}')
    return upstream

def _tool_name(tool):
    return str((tool.GetAttrs() or {}).get('TOOLS_Name',''))

def _shadow_node(comp,text,merge,writer,flash,frame,W,H,a):
    """Native image-alpha Shadow after geometry and before group opacity.

    Shadow.Softness is a fraction of image width (not Text+ slider units).
    An external measured ramp of ~1.1*W*Softness at 10-90% gives an
    approximate Gaussian sigma mapping: 2.563/1.1. Not exact kernel parity.
    The existing caption foreground remains editable and is never refitted.
    """
    rows=[]
    source=_upstream(flash,merge,'Foreground')
    _require(flash.fusion_tool_regid(source) in ('TextPlus','Transform'),
             'unexpected caption foreground; refusing to replace existing effects')
    _require(bool(_tool_name(source)),'missing foreground tool identity')
    _require(not any(flash.fusion_tool_regid(t)=='Shadow' for t in flash.fusion_tools(comp)),
             'existing Shadow node; expected pristine saved baseline')
    prior={k:flash.read_input(text,k,frame) for k in ('Enabled3','Enabled4')}
    _require(all(v.get('ok') for v in prior.values()),'legacy shading state unavailable')
    if not a['shadow']:
        return writer(text,{'Enabled3':0.,'Enabled4':0.})['rows']
    node=None
    try:
        # Avoid implicit flow insertion. Explicitly connect and read the flow.
        flash.safe_call(comp,'SetActiveTool',None,default=None)
        node=flash.safe_call(comp,'AddTool','Shadow',-32768,-32768,default=None)
        _require(node is not None and flash.fusion_tool_regid(node)=='Shadow','native Shadow tool unavailable')
        _require(bool(_tool_name(node)),'missing Shadow tool identity')
        _require(flash.connect_tool(source,node,'Input').get('ok') is True,'Shadow input connection failed')
        _require(_tool_name(_upstream(flash,node,'Input'))==_tool_name(source),'Shadow input readback mismatch')
        # Native Shadow centered offset is (0.5, 0.5); Y increases upward.
        values={'ShadowOffset':[.5+float(a['shadowX'])/W,.5-float(a['shadowY'])/H],
                'Softness':float(a['shadowBlur'])*2.33/W,
                'Red':int(a['shadowColor'][1:3],16)/255.,
                'Green':int(a['shadowColor'][3:5],16)/255.,
                'Blue':int(a['shadowColor'][5:7],16)/255.,
                'Alpha':.9,'LightDistance':1.}
        # Serialized native Shadow settings use Shadow=1 for shadow-only.
        # Leave the newly created node in its default Image with Shadow mode.
        output_mode=flash.read_input(node,'Shadow',frame)
        if output_mode.get('ok'):
            _require(_value_equal(output_mode.get('value'),0.),'unexpected default Shadow output mode')
        missing=[k for k in values if not flash.read_input(node,k,frame).get('ok')]
        _require(not missing,'Shadow inputs unavailable: '+repr(missing))
        rows+=writer(node,values)['rows']
        rows+=writer(text,{'Enabled3':0.,'Enabled4':0.})['rows']
        _require(flash.connect_tool(node,merge,'Foreground').get('ok') is True,'Shadow output connection failed')
        _require(_tool_name(_upstream(flash,merge,'Foreground'))==_tool_name(node),'Shadow output readback mismatch')
        rows.append({'effect':'native_shadow_node','tool':_tool_name(node),
                     'foreground':_tool_name(source),'output_mode':output_mode,
                     'blur_sigma_requested_px':float(a['shadowBlur']),
                     'connection_verified':True})
        return rows
    except Exception as exc:
        # Only the disposable derivative is edited. Reconnect original flow
        # and restore shading if this node cannot be configured.
        rollback_errors=[]
        try:
            _require(flash.connect_tool(source,merge,'Foreground').get('ok') is True,'foreground restore failed')
            _require(_tool_name(_upstream(flash,merge,'Foreground'))==_tool_name(source),'foreground restore readback mismatch')
        except Exception as e:rollback_errors.append(str(e))
        try:writer(text,{k:v['value'] for k,v in prior.items()})
        except Exception as e:rollback_errors.append(str(e))
        if node is not None:
            flash.safe_call(node,'Delete',default=None)
        raise RuntimeError(f'{exc}; rollback errors={rollback_errors}') from exc


def _appearance_effects(comp,text,merge,writer,flash,frame,W,H,a,changes,geometry):
    """Text+ native shading; sizes are approximate native conversions, not pixel proof.
    Opacity uses the final transparent Merge so it also affects stroke and shadow.
    """
    rows=[];errors=[]
    scales=(geometry or {}).get('native_axis_scales',[1.,1.]);sx,sy=scales
    try:
        if {'outline','outlineColor','outlineWidth'} & changes.keys():
            element=OUTLINE_ELEMENT
            if a['outline'] and a['outlineWidth']>0:
                size=flash.read_input(text,'Size',frame)
                _require(size['ok'] and float(size['value'])>0,'outline font size unavailable')
                font_px=float(size['value'])*W/1.5
                thickness=float(a['outlineWidth'])/(font_px*math.sqrt(sx*sy))
                values={f'Enabled{element}':1.,f'ElementShape{element}':1.,f'Thickness{element}':thickness,
                        f'OutsideOnly{element}':1.,f'Alpha{element}':1.,**_rgb(a['outlineColor'],element)}
            else:values={f'Enabled{element}':0.}
            rows+=writer(text,values)['rows']
    except Exception as exc:errors.append({'effect':'outline','error':f'{type(exc).__name__}: {exc}'})
    try:
        if {'shadow','shadowColor','shadowBlur','shadowX','shadowY'} & changes.keys():
            rows+=_shadow_node(comp,text,merge,writer,flash,frame,W,H,a)
    except Exception as exc:errors.append({'effect':'shadow','error':f'{type(exc).__name__}: {exc}'})
    try:
        if 'opacity' in changes:rows+=writer(merge,{'Blend':float(a['opacity'])})['rows']
    except Exception as exc:errors.append({'effect':'opacity','error':f'{type(exc).__name__}: {exc}'})
    return rows,errors


def _facing_corners(a,W,H):
    """Project a plane about the intended glyph center, not the image center.

    Same camera-distance policy as the editor preview. Input/output coordinates
    of the corner pin are full-frame normalized positions, Fusion Y points up.
    No claim of an inferred source 3D camera.
    """
    ax,ay=(math.radians(float(a.get(k,0))) for k in ('facingX','facingY'))
    cx,cy=a['x']*W,a['y']*H;D=1.5*max(W,H)
    def project(u,v):
        x,y=u*W-cx,v*H-cy
        z=math.sin(ax)*y-math.cos(ax)*math.sin(ay)*x
        den=1+z/D
        _require(den>.1,'facing projection crosses camera plane')
        xx=cx+math.cos(ay)*x/den
        yy=cy+(math.sin(ax)*math.sin(ay)*x+math.cos(ax)*y)/den
        return [xx/W,1-yy/H]
    return {k:project(u,v) for k,u,v in (('TopLeft',0,0),('TopRight',1,0),('BottomLeft',0,1),('BottomRight',1,1))}


def _surface_node(comp,merge,writer,flash,frame,regid,values):
    """Only a disposable derivative is modified; do not silently substitute.

    Tool IDs / inputs must exist in the installed Fusion build. Read back the
    connection and inputs before declaring application. On failure restore the
    original foreground and report the unsupported effect.
    """
    source=_upstream(flash,merge,'Foreground');node=None
    _require(flash.fusion_tool_regid(source) in ('TextPlus','Transform','Shadow','CornerPositioner','Blur'), 'unexpected surface foreground')
    try:
        flash.safe_call(comp,'SetActiveTool',None,default=None)
        node=flash.safe_call(comp,'AddTool',regid,-32768,-32768,default=None)
        _require(node is not None and flash.fusion_tool_regid(node)==regid,regid+' unavailable')
        missing=[k for k in values if not flash.read_input(node,k,frame).get('ok')]
        _require(not missing,f'{regid} inputs unavailable: {missing}')
        _require(flash.connect_tool(source,node,'Input').get('ok') is True,regid+' input connection failed')
        _require(_tool_name(_upstream(flash,node,'Input'))==_tool_name(source),regid+' input readback mismatch')
        rows=writer(node,values)['rows']
        for k,v in values.items():
            actual=flash.read_input(node,k,frame)
            _require(actual.get('ok') and _layer_value_equal(actual.get('value'),v),f'{regid}.{k} readback mismatch: {actual}')
        _require(flash.connect_tool(node,merge,'Foreground').get('ok') is True,regid+' output connection failed')
        _require(_tool_name(_upstream(flash,merge,'Foreground'))==_tool_name(node),regid+' output readback mismatch')
        return {'tool':regid,'name':_tool_name(node),'values':values,'writes':rows,'connection_verified':True,'visual_verification':'required'}
    except Exception:
        restored=flash.connect_tool(source,merge,'Foreground').get('ok') is True and _tool_name(_upstream(flash,merge,'Foreground'))==_tool_name(source)
        if node is not None:flash.safe_call(node,'Delete',default=None)
        _require(restored,regid+' foreground rollback failed')
        raise


def _surface_effects(comp,merge,writer,flash,frame,W,H,a,changes):
    rows=[];errors=[]
    if 'blurPx' in changes and a.get('blurPx',0)>0:
        try:
            # Native Gaussian kernel size is not asserted equal to browser sigma.
            rows.append(_surface_node(comp,merge,writer,flash,frame,'Blur',{'LockXY':1.,'XBlurSize':float(a['blurPx'])}))
        except Exception as exc:errors.append({'effect':'blur','error':f'{type(exc).__name__}: {exc}'})
    if {'facingX','facingY'} & changes.keys() and any(a.get(k,0) for k in ('facingX','facingY')):
        try:rows.append(_surface_node(comp,merge,writer,flash,frame,'CornerPositioner',_facing_corners(a,W,H)))
        except Exception as exc:errors.append({'effect':'facing','error':f'{type(exc).__name__}: {exc}'})
    return rows,errors


def _center(bounds,W,H):
    l,b,r,t=bounds
    return [(l+r)/(2*W),(b+t)/(2*H)]

def _extent(bounds):
    l,b,r,t=bounds
    return r-l,t-b

def _geometry(flash,f09,writer,comp,text,merge,frame,W,H,appearance):
    """Use a native editable Transform for independent axes, not a new text renderer."""
    raw=f09._native_text_rect(text,frame,W,H)
    bw,bh=_extent(raw)
    target=[appearance['w']*W,appearance['h']*H]
    raw_center=_center(raw,W,H)
    wanted=[appearance['x'],1-appearance['y']]
    sx,sy=target[0]/bw,target[1]/bh
    angle=-float(appearance['angle'])  # browser clockwise / Fusion counterclockwise
    _require(all(math.isfinite(v) and 0<v<=5 for v in (sx,sy)),
             f'unsupported native axis scale {sx},{sy}')
    # Use the documented default image-centre pivot and calculate translation
    # in pixel space. Center is image translation, not the glyph pivot.
    radians=math.radians(angle)
    dx=(raw_center[0]-.5)*W*sx
    dy=(raw_center[1]-.5)*H*sy
    center=[wanted[0]-(dx*math.cos(radians)-dy*math.sin(radians))/W,
            wanted[1]-(dx*math.sin(radians)+dy*math.cos(radians))/H]
    xf=flash.safe_call(comp,'AddTool','Transform',-32768,-32768,default=None)
    _require(xf is not None,'template transform creation failed')
    _require(flash.connect_tool(text,xf,'Input').get('ok') is True,'template transform input failed')
    _require(flash.connect_tool(xf,merge,'Foreground').get('ok') is True,'template transform output failed')
    writes=writer(xf,{'UseSizeAndAspect':0,'Pivot':[.5,.5],'Center':center,'XSize':sx,'YSize':sy,'Angle':angle})
    evidence={'native_before_lbrt':list(raw),'target_size_px':target,
              'target_center_normalized_bottom_left':wanted,'native_axis_scales':[sx,sy],
              'angle_native':angle,'transform_writes':writes['rows'],
              'verification':'render_pixels_required'}
    # Transform may concatenate into Merge and its intermediate output may not
    # expose an evaluated DoD. Record that fact; do not pretend it was measured.
    try:
        box=f09._native_text_rect(xf,frame,W,H)
        evidence['transform_dod_lbrt']=list(box)
    except (ValueError,TypeError,KeyError) as exc:
        evidence['transform_dod_unavailable']=f'{type(exc).__name__}: {exc}'
    return evidence

def _set_tracking(text,a,frame,flash,writer):
    # Text+ exposes CharacterSpacing in the local F09 candidate evidence.
    # Browser preview is an estimate; require actual native input readback.
    if 'tracking' not in a:return []
    value=float(a['tracking'])
    _require(.5<=value<=2 and flash.read_input(text,'CharacterSpacing',frame).get('ok'),
             'native CharacterSpacing unavailable or outside supported range')
    rows=writer(text,{'CharacterSpacing':value})['rows']
    read=flash.read_input(text,'CharacterSpacing',frame)
    _require(read.get('ok') and _value_equal(read.get('value'),value,eps=1e-5),
             f'native CharacterSpacing readback mismatch: {read!r}')
    return rows


def _apply_one(item,op,canvas,flash,f09,writer,canary):
    ordinal=op['ordinal']
    _require(int(item.GetFusionCompCount() or 0)==1,f'caption {ordinal}: comp identity')
    comp=item.GetFusionCompByIndex(1)
    _require(comp is not None,'missing caption comp')
    text=_one_tool(flash,comp,'TextPlus')
    merge=_one_tool(flash,comp,'Merge')
    W,H=canvas['width'],canvas['height']
    frame=int((comp.GetAttrs() or {}).get('COMPN_RenderStart',0))+(op['end_frame']-op['start_frame'])//2
    source=flash.read_input(text,'StyledText',frame)
    _require(source['ok'] and str(source['value'])==op['source_text'],f'caption {ordinal}: text identity {source!r}')
    a=op['resolved_appearance']
    changes=op['editor_changes']
    result={'caption_id':op['caption_id'],'ordinal':ordinal,'source_text':op['source_text'],
            'resolved_text':op['resolved_text'],'start_frame':op['start_frame'],'end_frame':op['end_frame'],'requested_changes':changes,'native_writes':[]}
    if a['hidden'] or not op['resolved_text']:
        _require(item.SetClipEnabled(False) is not False and canary._clip_enabled(item) is False,
                 f'caption {ordinal}: hide failed')
        result.update(status='suppressed',clip_enabled=False)
        return result
    face=op.get('native_face',a['face'])
    # Native face changes are resolved only inside the same installed family.
    # Record the effective face separately from the editor's saved request.
    result['native_face']=face
    writes={}
    if 'text' in changes:writes['StyledText']=op['resolved_text']
    if {'font','face','bold','italic'} & changes.keys():writes.update(Font=a['font'],Style=face)
    if 'color' in changes:
        writes.update({k:int(a['color'][i:i+2],16)/255 for k,i in zip(('Red1','Green1','Blue1'),(1,3,5))})
    if writes:
        result['native_writes']=writer(text,writes)['rows']
    # Preserve the selected real face; never route editor overrides through
    # an automatic F09 fallback after they have been applied.
    for k,v in (('Font',a['font']),('Style',face)):
        read=flash.read_input(text,k,frame)
        _require(read['ok'] and str(read['value'])==v,f'caption {ordinal}: native {k} mismatch {read!r}')
    if 'tracking' in changes:
        result['native_writes']+=_set_tracking(text,a,frame,flash,writer)
        result['tracking_verification']='native input readback; rendered spacing requires visual proof'
    if op.get('synthetic_italic'):
        # Text+ character shear is a native editable synthetic oblique, not a
        # substitute font. Measure the slanted glyphs in the existing fitter.
        _require(flash.read_input(text,'CharacterShearX',frame).get('ok'),
                 f'caption {ordinal}: native CharacterShearX unavailable')
        result['native_writes']+=writer(text,{'CharacterShearX':0.25})['rows']
        result['synthetic_italic']={'input':'CharacterShearX','value':0.25,'visual_verification':'required'}
    if {'x','y','w','h','angle','text','font','face','bold','italic','fontSize','fontStretch','fontStretchY','tracking'} & changes.keys():
        # Changed effects must not affect the glyph geometry measurement.
        for n,fields in ((2,{'outline','outlineColor','outlineWidth'}),(3,{'shadow','shadowColor','shadowBlur','shadowX','shadowY'})):
            if fields & changes.keys():writer(text,{f'Enabled{n}':0.})
        result['geometry']=_geometry(flash,f09,writer,comp,text,merge,frame,W,H,a)
    else:
        result['native_bounds_lbrt']=list(f09._native_text_rect(text,frame,W,H))
    if EFFECT_KEYS & changes.keys():
        expected_blend=float(a['opacity']) if 'opacity' in changes else flash.read_input(merge,'Blend',frame).get('value')
        signature=_snapshot_signature(flash,comp,text,merge,frame)
        if expected_blend is not None:signature['merge_blend']=expected_blend
        result['appearance_writes'],result['appearance_errors']=_appearance_effects(comp,text,merge,writer,flash,frame,W,H,a,changes,result.get('geometry'))
        post=_verify_signature(flash,frame,signature,text,merge)
        if post:
            result['deterministic_repairs']=_restore_signature(writer,signature,text,merge)
            again=_verify_signature(flash,frame,signature,text,merge)
            if again:
                result['appearance_errors'].append({'effect':'deterministic_signature','error':f'unexpected native side effect after appearance writes: {again}'})
            else:
                result['deterministic_signature_restored']=True
        else:
            result['deterministic_signature_restored']=False
        result['appearance_verification']='native input readback with invariant signature guard; final visual effect size and softness still require render review'
    if any(a.get(k,0) for k in ('blurPx','facingX','facingY')) and {'blurPx','facingX','facingY'} & changes.keys():
        result['surface_writes'],errors=_surface_effects(comp,merge,writer,flash,frame,W,H,a,changes)
        result.setdefault('appearance_errors',[]).extend(errors)
        result['surface_verification']='native input readback; actual projection and blur render require visual proof'
    result['status']='applied_with_unresolved_appearance' if result.get('appearance_errors') else 'applied'
    return result

def _layer_plan(template,states,tracks,ops):
    """Relocate only overlap-connected components with explicit z or new text.
    Preserve original cross-pattern ordering; compare ties exactly as Canvas.
    """
    meta={}
    for o in template['source_occurrences']:
        group=(o['pattern_id'],o['occurrence_id'])
        for i,r in enumerate(o['roles']):
            for t in r['states']:meta[t['ordinal']]=(group,i)
    added={o['ordinal']:o for o in ops if o['ordinal'] not in states}
    for n,o in added.items():meta[n]=((o['pattern_id'],o['occurrence_id']),o['role_index'])
    all_rows={**states,**added}; by_op={o['ordinal']:o for o in ops}
    visible={n:r for n,r in all_rows.items() if not r['resolved_appearance']['hidden'] and r['resolved_text']}
    seeds={n for n,o in by_op.items() if n in visible and (n in added or 'z' in o['editor_changes'])}
    def overlaps(a,b):return a['start_frame']<b['end_frame'] and b['start_frame']<a['end_frame']
    result={}; components=[]
    while seeds:
        comp={min(seeds)}; todo=list(comp)
        while todo:
            n=todo.pop()
            for m,r in visible.items():
                if m not in comp and overlaps(visible[n],r):comp.add(m);todo.append(m)
        seeds-=comp
        if len(comp)==1 and not (comp & added.keys()):continue
        parents={n:set() for n in comp}
        for n in sorted(comp):
            for m in sorted(comp):
                if n>=m or not overlaps(visible[n],visible[m]):continue
                if meta[n][0]==meta[m][0]:
                    key=lambda k:(visible[k]['resolved_appearance']['z'],meta[k][1],k)
                    lo,hi=sorted((n,m),key=key)
                else:
                    if n in added or m in added:raise RuntimeError('new text overlaps unrelated pattern; choose explicit timing within composition')
                    lo,hi=sorted((n,m),key=lambda k:(tracks[k],k))
                parents[hi].add(lo)
        ranks={}
        while len(ranks)<len(comp):
            ready=[n for n in sorted(comp) if n not in ranks and parents[n]<=ranks.keys()]
            _require(ready,'conflicting layer order across overlapping patterns')
            for n in ready:ranks[n]=1+max((ranks[m] for m in parents[n]),default=0)
        # No new carriers needed if all existing overlap relations already match.
        if not (comp & added.keys()) and all(tracks[m]<tracks[n] for n,ps in parents.items() for m in ps):continue
        result.update(ranks);components.append(sorted(comp))
    return result,components

def _new_text(item,op,canvas,flash,f09,writer,canary):
    comp,_=flash.get_or_create_comp(item)
    _require(comp is not None,'new caption comp unavailable')
    out=flash.find_tool(comp,'MediaOut')
    bg=flash.safe_call(comp,'AddTool','Background',-32768,-32768,default=None)
    text=flash.safe_call(comp,'AddTool','TextPlus',-32768,-32768,default=None)
    merge=flash.safe_call(comp,'AddTool','Merge',-32768,-32768,default=None)
    _require(all(x is not None for x in (out,bg,text,merge)),'new caption tools unavailable')
    for src,dst,inp in ((bg,merge,'Background'),(text,merge,'Foreground'),(merge,out,'Input')):
        _require(flash.connect_tool(src,dst,inp).get('ok') is True,'new caption connection failed')
    writer(bg,{'UseFrameFormatSettings':1,'TopLeftAlpha':0.})
    a=op['resolved_appearance'];W,H=canvas['width'],canvas['height']
    writer(text,{'StyledText':op['source_text'],'Font':a['font'],'Style':op.get('native_face',a['face']),
                 'UseFrameFormatSettings':1,'Center':[.5,.5],'Size':.04,'Enabled1':1.,'Alpha1':1.,'Enabled2':0.,'Enabled3':0.,**_rgb(a['color'],1)})
    writer(merge,{'Blend':1.,'Size':1.})
    # A centered measured seed keeps independent axes inside the accepted transform range.
    frame=int((comp.GetAttrs() or {}).get('COMPN_RenderStart',0))+(op['end_frame']-op['start_frame'])//2
    _set_tracking(text,a,frame,flash,writer)
    bw,bh=_extent(f09._native_text_rect(text,frame,W,H))
    factor=math.sqrt((a['w']*W/bw)*(a['h']*H/bh))
    writer(text,{'Size':.04*factor})
    return _apply_one(item,op,canvas,flash,f09,writer,canary)

def _layer_value_equal(a,b):
    def normalize(v):
        if isinstance(v,dict) and set(str(k) for k in v)=={'1','2'}:
            return [v.get(1,v.get('1')),v.get(2,v.get('2'))]
        return v
    return _value_equal(normalize(a),normalize(b),eps=1e-6)

def _layer_comp_compare(flash,old,new,row):
    """Compare the original static comp at equivalent local frames, not
    the current Fusion viewer time or exact float serialization."""
    oc=old.GetFusionCompByIndex(1);nc=new.GetFusionCompByIndex(1)
    midpoint=(row['end_frame']-row['start_frame'])//2
    frames=[int((c.GetAttrs() or {}).get('COMPN_RenderStart',0))+midpoint for c in (oc,nc)]
    for regid,keys in (
        ('TextPlus',('StyledText','Font','Style','Size','Center','Red1','Green1','Blue1','Enabled2','Enabled3')),
        ('Merge',('Blend',)),
        ('Transform',('UseSizeAndAspect','Center','Pivot','XSize','YSize','Angle')),
    ):
        before=[t for t in flash.fusion_tools(oc) if flash.fusion_tool_regid(t)==regid]
        after=[t for t in flash.fusion_tools(nc) if flash.fusion_tool_regid(t)==regid]
        _require(len(before)==len(after),f'layer comp tool inventory mismatch {row["ordinal"]}:{regid}')
        for ot,nt in zip(before,after):
            for k in keys:
                a=flash.read_input(ot,k,frames[0]);b=flash.read_input(nt,k,frames[1])
                _require(a.get('ok')==b.get('ok') and _layer_value_equal(a.get('value'),b.get('value')),
                         f'layer comp readback mismatch {row["ordinal"]}:{regid}.{k}: {a!r} vs {b!r}')

def _apply_layers(project,timeline,flash,phase6,f09,canary,template,states,items,ops,folder):
    tracks={n:flash.item_track_index(timeline,item) for n,item in items.items()}
    ranks,components=_layer_plan(template,states,tracks,ops)
    additions={o['ordinal']:o for o in ops if o['ordinal'] not in states}
    if not ranks:return {'components':[],'moves':[],'added':[]},states
    pool=project.GetMediaPool();base=int(timeline.GetTrackCount('video'))
    while int(timeline.GetTrackCount('video'))<base+max(ranks.values()):
        _require(timeline.AddTrack('video') is True,'new layer track unavailable')
    folder.mkdir(parents=True,exist_ok=True)
    created=[];retired=[];moves=[];new_results=[];new_states=dict(states)
    try:
        neutral=phase6._neutral_flash_carrier(pool,timeline,max(o['end_frame']-o['start_frame'] for o in additions.values())) if additions else None
        for n,rank in sorted(ranks.items(),key=lambda x:(x[1],x[0])):
            original=items.get(n);row=states[n] if n in states else additions[n]
            carrier=neutral if original is None else {'media_pool_item':original.GetMediaPoolItem(),'source_start':0}
            _require(carrier and carrier['media_pool_item'] is not None,'missing source carrier')
            if original is not None:
                _require(int(original.GetLeftOffset() or 0)==0,'unexpected source carrier trim')
                path=folder/f'{n:03d}.comp'
                _require(original.ExportFusionComp(str(path),1) is not False and path.is_file() and path.stat().st_size>0,'caption comp export failed')
            spec={'name':f'VC_F09_CAP_{n:03d}','start_frame':int(timeline.GetStartFrame())+row['start_frame'],'duration_frames':row['end_frame']-row['start_frame'],'ordinal':n}
            batch=flash.append_flash_carriers(pool,timeline,carrier,[spec],base+rank)
            created.extend(item for _,item in batch.get('assigned',[]))
            _require(batch.get('ok') is True and len(batch['assigned'])==1,'layer carrier append failed')
            item=batch['assigned'][0][1]
            _require(flash.item_track_index(timeline,item)==base+rank,'layer carrier track mismatch')
            if original is not None:
                imported=item.ImportFusionComp(str(path))
                _require(imported is not None and int(item.GetFusionCompCount() or 0)==1,'caption comp import failed')
                _layer_comp_compare(flash,original,item,row)
                _require(canary._clip_enabled(item)==canary._clip_enabled(original),'layer clip visibility mismatch')
                retired.append(original);moves.append({'ordinal':n,'old_track':tracks[n],'new_track':base+rank})
            else:
                added_result=_new_text(item,row,template['source_canvas'],flash,f09,canary._set_static_style,canary)
                added_result['physical_track']=base+rank;new_results.append(added_result);new_states[n]=row
        # All replacements are ready before removing any originals; no ripple.
        if retired:_require(timeline.DeleteClips(retired,False) is True,'layer originals removal failed')
    except Exception:
        if created:timeline.DeleteClips(created,False)
        raise
    return {'components':components,'moves':moves,'added':new_results},new_states


def _temporal_operations(template,st):
    """Recompute editor-derived timing; never replace source identity or ledger."""
    expected=copy.deepcopy(template)
    marker='exact_source_temporal_native_apply_not_yet_supported'
    expected['unresolved_application']=[u for u in expected['unresolved_application'] if u.get('reason')!=marker]
    for occ in expected['source_occurrences']:
        occ.pop('editor_temporal_decision',None);occ.pop('resolved_temporal_states',None);occ.pop('portable_timing',None)
    st.attach_temporal_decisions(expected)
    _require(expected==template,'saved temporal plan differs from editor decisions; promote current draft again')
    ops={}; groups={}
    for occ in template['source_occurrences']:
        rows=occ.get('resolved_temporal_states',[])
        if not rows:continue
        mode=occ['editor_temporal_decision']['mode']
        key=(occ['pattern_id'],occ['occurrence_id'])
        bound={t['ordinal']:t for role in occ['roles'] for t in role['states']}
        bound.update({t['ordinal']:t for t in template.get('added_operations',[]) if (t['pattern_id'],t['occurrence_id'])==key})
        visible={n for n,t in bound.items() if not t['resolved_appearance']['hidden'] and t['resolved_text']}
        _require({r['ordinal'] for r in rows}==visible,'temporal correction drops or duplicates visible source state')
        by_id={t['caption_id']:t for t in bound.values()}
        for r in rows:
            n=r['ordinal']; original=bound[n]; anchor=by_id[r.get('style_anchor_caption_id',r['caption_id'])]
            _require(n not in ops and r['caption_id']==original['caption_id'],'temporal carrier identity collision')
            op=copy.deepcopy(original)
            op.update(pattern_id=key[0],occurrence_id=key[1],role_id=r['role_id'],
                      start_frame=r['start_frame'],end_frame=r['end_frame'],
                      source_text=r['text'],resolved_text=r['text'],resolved_appearance=copy.deepcopy(r['appearance']),
                      reference_sample_text=anchor['resolved_text'],target_word_ids=[],
                      temporal_behavior=mode,geometry_mode='source_build' if mode=='build' else 'source_box')
            op['editor_changes']={k:v for k,v in op['resolved_appearance'].items() if k!='hidden'}
            op['editor_changes']['text']=op['resolved_text']
            _require(0<=op['start_frame']<op['end_frame']<=template['source_canvas']['frames'],'temporal operation outside canvas')
            ops[n]=op;groups[n]=key
    return ops,groups


def _temporal_tracks(states,ops,groups,tracks):
    """Keep the old cross-pattern stacking, and explicit z inside corrections.

    New carriers live above existing tracks. Refuse an external overlap whose
    ordering cannot be preserved by this isolated replacement, rather than
    moving unrelated edited comps or silently changing their layer order.
    """
    def overlaps(a,b):return a['start_frame']<b['end_frame'] and b['start_frame']<a['end_frame']
    for n,r in ops.items():
        for m,q in states.items():
            if m in ops or q['resolved_appearance']['hidden'] or not q['resolved_text']:continue
            if overlaps(r,q):
                _require(n in tracks and tracks[m]<tracks[n],f'temporal correction {n} crosses existing layer {m}; resolve the overlap in editor')
    ranks={}
    # Across separate corrected groups, retain the previous physical layer order.
    parents={n:set() for n in ops}
    for n,a in ops.items():
        for m,b in ops.items():
            if n>=m or not overlaps(a,b):continue
            if groups[n]==groups[m]:
                lo,hi=sorted((n,m),key=lambda k:(ops[k]['resolved_appearance']['z'],int(ops[k]['role_id'].rsplit(':',1)[1]),k))
            else:
                _require(n in tracks and m in tracks,'added temporal text overlaps unrelated pattern')
                lo,hi=sorted((n,m),key=lambda k:(tracks[k],k))
            parents[hi].add(lo)
    while len(ranks)<len(ops):
        ready=[n for n in sorted(ops) if n not in ranks and parents[n]<=ranks.keys()]
        _require(ready,'conflicting temporal layer order')
        for n in ready:ranks[n]=1+max((ranks[m] for m in parents[n]),default=0)
    return ranks


def _apply_temporal(resolve,project,timeline,flash,phase6,f09,canary,template,states,items,ops,groups):
    """Replace only explicit corrected states on the disposable derivative.

    The native carrier append and Text+ construction are already proven by
    cross-source APPLY. No trim/retime API, no copying old comp render ranges.
    """
    cross=_load('vc_exact_temporal_cross',MODULE_DIR/'vc_cross_source_apply.py')
    # Pass this module's functions via a tiny namespace, avoiding a second
    # import of the exact-source entry point from the bridge loader.
    from types import SimpleNamespace
    native=SimpleNamespace(_require=_require,_rgb=_rgb,_extent=_extent,_apply_one=_apply_one)
    tracks={n:flash.item_track_index(timeline,item) for n,item in items.items()}
    ranks=_temporal_tracks(states,ops,groups,tracks)
    pool=project.GetMediaPool(); base=int(timeline.GetTrackCount('video'))
    canvas=template['source_canvas'];plan={'target':{'canvas':canvas},'reference':{'canvas':canvas},'operations':list(ops.values())}
    inventory,inv_source=_live_font_inventory(resolve,{}, {o['resolved_appearance']['font'] for o in ops.values()})
    for op in ops.values():
        a=op['resolved_appearance'];face,synthetic=_format_resolution(a,inventory)
        _require(face is not None and face in inventory.get(a['font'],{}),f'exact temporal font unavailable: {a["font"]} / {a["face"]}')
        op['native_face']=face
        if synthetic:op['synthetic_italic']=True
    neutral=phase6._neutral_flash_carrier(pool,timeline,max(o['end_frame']-o['start_frame'] for o in ops.values()))
    while int(timeline.GetTrackCount('video'))<base+max(ranks.values()):
        _require(timeline.AddTrack('video') is True,'temporal caption track creation failed')
    created=[];rows=[]
    try:
        for n in sorted(ops,key=lambda n:(ranks[n],n)):
            op=ops[n];track=base+ranks[n]
            spec={'name':f'VC_F09_CAP_{n:03d}','start_frame':int(timeline.GetStartFrame())+op['start_frame'],'duration_frames':op['end_frame']-op['start_frame'],'ordinal':n}
            batch=flash.append_flash_carriers(pool,timeline,neutral,[spec],track)
            created.extend(item for _,item in batch.get('assigned',[]))
            _require(batch.get('ok') is True and len(batch['assigned'])==1,'temporal carrier append failed')
            item=batch['assigned'][0][1]
            _require(flash.item_track_index(timeline,item)==track,'temporal physical layer mismatch')
            row=cross._new_measured_text(item,op,plan,native,flash,f09,canary,geometry_mode=op['geometry_mode'])
            _require(row['status']=='applied',f'temporal caption {n} unresolved native appearance')
            row.update(physical_track=track,temporal_behavior=op['temporal_behavior'],original_interval=[states[n]['start_frame'],states[n]['end_frame']] if n in states else None,original_source_text=states[n]['source_text'] if n in states else None)
            rows.append(row)
    except Exception:
        if created:timeline.DeleteClips(created,False)
        raise
    retire=[items[n] for n in sorted(ops) if n in items]
    if retire:_require(timeline.DeleteClips(retire,False) is True,'temporal original carrier retirement failed')
    final=dict(states)
    for n,op in ops.items():final[n]=dict(states.get(n,op),start_frame=op['start_frame'],end_frame=op['end_frame'],resolved_text=op['resolved_text'],resolved_appearance=op['resolved_appearance'])
    return final,rows,{'font_inventory_source':inv_source,'ranks':ranks,'replaced_ordinals':sorted(ops),'results':rows}


def run(resolve,context):
    command=context['command']
    root=Path(command['payload']['repository_root']).resolve()
    st=_load('vc_static_template_contract',root/'video_cloner/static_template.py')
    final=_load('vc_template_final',MODULE_DIR/'vc_final_static.py')
    phase6=final._load('vc_template_phase6','video_cloner_phase6_textplus_application.py')
    f09=final._load('vc_template_f09','vc_f09_apply_selected.py')
    flash=final._load('vc_template_flash','advanced_transition_flash_application_v1.py')
    canary=final._load('vc_template_canary','oss002_sub008_production_canary.py')
    path=root/command['template_path']
    _require(st.sha(path)==command['template_sha256'],'template changed after queue')
    doc=st.load_template(path)
    template=doc['static_smart_template']
    states=_all_states(template)
    _require(template['source_identity']['fcpxmlSha256']==command['payload']['fcpxml_sha256'],'template XML mismatch')
    _require(st.sha(root/command['payload']['fcpxml_path'])==command['payload']['fcpxml_sha256'],'compiler changed')
    _require(st.sha(command['phase6_command']['payload']['proof_source_path'])==doc['source']['sha256'],'source MP4 changed')
    ops=template['explicit_operations']
    for op in ops:
        _require(op['ordinal'] in states and all(op[k]==states[op['ordinal']][k] for k in states[op['ordinal']]),'operation does not match bound source state')
    temporal,temporal_groups=({}, {})
    if any(p.get('temporalDecisions') for p in template['editor_draft']['patterns']) or any(o.get('resolved_temporal_states') for o in template['source_occurrences']):
        temporal,temporal_groups=_temporal_operations(template,st)
    partial=command.get('diagnostic_partial_apply') is True
    families={o['resolved_appearance']['font'] for o in template['explicit_operations']+template.get('added_operations',[])
              if o['resolved_appearance']['bold'] or o['resolved_appearance']['italic']}
    inventory,inventory_source=_live_font_inventory(resolve,command.get('font_inventory',{}),families)
    ops,deferred=diagnostic_plan(template,inventory)
    if temporal:
        ops=[o for o in ops if o['ordinal'] not in temporal]
        # This marker is only consumed after the validated correction is applied.
        deferred=[u for u in deferred if u.get('reason')!='exact_source_temporal_native_apply_not_yet_supported']
    expected_results=len(ops)+len(temporal)
    added_ops=[o for o in ops if o['ordinal'] not in states]
    existing_ops=[o for o in ops if o['ordinal'] in states]
    if not partial:_require(not deferred,'unresolved native operations')
    # No new ingestion or HTML selection. Use the exact previous F09 inputs,
    # fresh project and current accepted native fitting implementation.
    if command.get('resume_template_from'):
        resume=command['resume_template_from']
        prior_path=(root/resume['report_path']).resolve()
        prior_path.relative_to(root)
        _require(st.sha(prior_path)==resume['report_sha256'],'prior report changed')
        result=json.loads(prior_path.read_text(encoding='utf-8-sig'))
        _require(result.get('run_id')==resume['run_id'] and result.get('failed_stage')=='static_template_native_apply'
                 and result.get('phase6',{}).get('ok') is True and result.get('static_only') is True
                 and result.get('applied')==len(states)==result.get('carrier_clips_inserted')
                 and result.get('derivative_unique_id')==resume['base_uid']
                 and result.get('derivative_timeline')==resume['base_timeline']
                 and ((resume.get('reuse_for_new_draft') is True
                       and result.get('static_template_application',{}).get('source_identity')==template['source_identity']
                       and result.get('phase6',{}).get('project_name')==command['payload']['expected_project']
                       and all(result['phase6'].get(k)==command['phase6_command']['payload'].get(k)
                               for k in ('artifact_set_sha256','textplus_fingerprint','fcpxml_sha256','report_sha256')))
                      or (resume.get('reuse_for_new_draft') is not True
                          and result.get('static_template_application',{}).get('template_sha256')==command['template_sha256'])),
                 'prior automatic application is not the expected complete baseline')
        manager=resolve.GetProjectManager()
        project=manager.GetCurrentProject()
        _require(project is None or not project.IsRenderingInProgress(),'another render in progress')
        if project is None or project.GetName()!=command['payload']['expected_project']:
            project=manager.LoadProject(command['payload']['expected_project'])
        _require(project is not None and project.GetName()==command['payload']['expected_project'],'saved baseline project unavailable')
        result['ok']=True  # prior Phase6/F09 completed, not template acceptance
        result['resumed_automatic_run_id']=resume['run_id']
        result['run_id']=context['run_id']
    else:
        inner=copy.deepcopy(command)
        inner.update(task='VC_FINAL_STATIC_V1',mode='phase6_then_f09_static',module='resolve_workspace/modules/vc_final_static.py')
        inner['phase6_command']['payload'].pop('proof_ffprobe',None)
        result=final.run(resolve,{'run_id':context['run_id'],'command':inner})
    result['static_template_application']={
        'template_sha256':command['template_sha256'],'source_identity':template['source_identity'],
        'source_states':len(states),'patterns':len(template['patterns']),
        'requested_operations':expected_results,'results':[],
        'unresolved':deferred,'native_verified':False,
        'diagnostic_partial_apply':partial,'original_requested_operations':len(template['explicit_operations'])+len(template.get('added_operations',[]))}
    ev=result['static_template_application']
    ev['font_inventory_source']=inventory_source
    ev['font_inventory']={f:inventory.get(f,{}) for f in sorted(families)}
    if not result.get('ok'):return result
    try:
        project=resolve.GetProjectManager().GetCurrentProject()
        _require(project.GetName()==command['payload']['expected_project'],'template project mismatch')
        _require(resolve.OpenPage('edit') is not False,'edit page unavailable')
        matches=[project.GetTimelineByIndex(i) for i in range(1,project.GetTimelineCount()+1)]
        matches=[t for t in matches if t and t.GetName()==result['derivative_timeline'] and str(t.GetUniqueId())==result['derivative_unique_id']]
        _require(len(matches)==1,'template F09 derivative not found')
        source=matches[0]
        _require(project.SetCurrentTimeline(source) is True,'activate F09 derivative')
        before=phase6.timeline_snapshot(source)
        old_map=_carrier_map(source,flash,result,states)
        ev['base_timeline']=source.GetName()
        # A saved baseline for a new editor draft must be the same source, not
        # the previous edited timeline. Compare the actual stored Text+ values,
        # not a new DoD fitting pass. DoD can fluctuate between live evaluations.
        resume=command.get('resume_template_from')
        if resume:
            fits={v['ordinal']:v for v in result['font_fits']}
            if resume.get('reuse_for_new_draft') is True:
                sizes={v['ordinal']:v for v in result['size_fits']}
                positions={v['ordinal']:v for v in result['position_fits']}
                ev['saved_baseline_readback']=[]
                for n,row in sorted(states.items()):
                    c=old_map[n].GetFusionCompByIndex(1)
                    text=_one_tool(flash,c,'TextPlus')
                    frame=int((c.GetAttrs() or {}).get('COMPN_RenderStart',0))+(row['end_frame']-row['start_frame'])//2
                    reads={k:flash.read_input(text,k,frame) for k in ('StyledText','Font','Style','Size','Center')}
                    expected={'StyledText':row['source_text'],'Font':fits[n]['effective_font'],
                              'Style':fits[n]['effective_face'],'Size':sizes[n]['final_fusion_size'],
                              'Center':positions[n]['final_center']}
                    for k,v in expected.items():
                        actual=reads[k].get('value')
                        if k=='Center' and isinstance(actual,dict):
                            actual=[actual.get(i,actual.get(str(i))) for i in (1,2)]
                        if k=='Center' and isinstance(actual,(list,tuple)):actual=actual[:2]
                        _require(reads[k].get('ok') and _value_equal(actual,v,eps=1e-6),
                                 f'saved baseline caption {n} {k} mismatch: {actual!r} vs {v!r}')
                    ev['saved_baseline_readback'].append(n)
            else:
                for op in existing_ops:
                    c=old_map[op['ordinal']].GetFusionCompByIndex(1)
                    text=_one_tool(flash,c,'TextPlus')
                    frame=int((c.GetAttrs() or {}).get('COMPN_RenderStart',0))+(op['end_frame']-op['start_frame'])//2
                    W,H=template['source_canvas']['width'],template['source_canvas']['height']
                    bounds=f09._native_text_rect(text,frame,W,H)
                    expected=fits[op['ordinal']]['final_bounds_lbrt']
                    _require(expected and all(abs(a-b)<=1 for a,b in zip(bounds,expected)),'saved automatic caption geometry changed')
        if resume and resume.get('reuse_for_new_draft') is True:
            # Use the established exporters for actual BEFORE from this exact
            # saved timeline. Keep their temporary duplicate names distinct.
            contract=phase6.load_phase5_contract(root,Path(command['phase6_command']['payload']['manifest_path']))
            bc=copy.deepcopy(command)
            bc['run_id']=context['run_id']+'_baseline'
            bp=(root/command['report_path']).parent/'baseline_live'
            bp.mkdir(exist_ok=False)
            bc['report_path']=str((bp/'bridge_report.json').relative_to(root))
            bfull={'ok':False,'run_id':bc['run_id']}
            final._export_proof(resolve,bc,result,contract,bfull)
            bblack=final._caption_proof_result(resolve,bc,result,contract)
            ev['pinned_baseline_proof']={'source_run_id':resume['run_id'],
                                         'full':bfull,'black':bblack}
            _require(bfull['ok'] and bblack.get('ok'),'saved baseline export failed')
            _require(project.SetCurrentTimeline(source) is True,'restore saved baseline failed')
            _require(phase6.timeline_snapshot(source)==before,'saved baseline changed during export')
        name='VC_STATIC_TEMPLATE_'+context['run_id'][-12:]
        edited=source.DuplicateTimeline(name)
        _require(edited is not None and edited.GetName()==name and str(edited.GetUniqueId())!=str(source.GetUniqueId()),'template duplicate failed')
        _require(project.SetCurrentTimeline(edited) is True,'activate template derivative failed')
        ev['edited_timeline']=name
        edited_map=_carrier_map(edited,flash,result,states)
        # Capture original native caption properties before editing. The
        # generated automatic timeline is preserved alongside the edit.
        def signature(item):
            c=item.GetFusionCompByIndex(1)
            t=_one_tool(flash,c,'TextPlus')
            return [flash.read_input(t,k)['value'] for k in ('StyledText','Font','Style','Center','Size','Red1','Green1','Blue1')]
        original={n:signature(old_map[n]) for n in ({o['ordinal'] for o in existing_ops}|(set(temporal)&states.keys()))}
        # Relocate pristine native comps first. Applying geometry/appearance
        # after import avoids copying newly created Transform/Shadow nodes.
        final_states=states
        try:
            layer,final_states=_apply_layers(project,edited,flash,phase6,f09,canary,template,states,edited_map,ops,(root/command['report_path']).parent/'editor_layer_comps')
            ev['layer_application']=layer;ev['results']+=layer['added']
        except Exception as exc:
            if not partial:raise
            ev['unresolved'].append({'reason':'native_layer_or_new_caption_failed','error':f'{type(exc).__name__}: {exc}','traceback_tail':traceback.format_exc().splitlines()[-8:]})
        edited_map=_carrier_map(edited,flash,result,final_states)
        for op in existing_ops:
            ev['active_operation']=op['caption_id']
            try:
                row=_apply_one(edited_map[op['ordinal']],op,template['source_canvas'],flash,f09,canary._set_static_style,canary)
            except Exception as exc:
                if not partial:raise
                # The edited derivative is disposable, and may contain a partially
                # written current operation. Do not claim it was applied. Each
                # caption is independent; continue the remaining diagnostic edits.
                ev['results'].append({'caption_id':op['caption_id'],'ordinal':op['ordinal'],
                    'status':'failed_partial_mutation_possible','requested_changes':op['editor_changes'],
                    'error':f'{type(exc).__name__}: {exc}','traceback_tail':traceback.format_exc().splitlines()[-8:]})
                continue
            ev['results'].append(row)
        ev.pop('active_operation',None)
        if temporal:
            temporal_before=phase6.timeline_snapshot(edited)
            final_states,rows,details=_apply_temporal(resolve,project,edited,flash,phase6,f09,canary,template,final_states,edited_map,temporal,temporal_groups)
            temporal_after=phase6.timeline_snapshot(edited)
            base_count=int(result['phase6']['target']['snapshot']['video_track_count'])
            def unaffected(snap):
                names={f'VC_F09_CAP_{n:03d}' for n in temporal}
                return [i for i in snap['items'] if i['track_type']=='audio' or i['track_index']<=base_count or i['name'] not in names]
            _require(unaffected(temporal_before)==unaffected(temporal_after) and all(temporal_before[k]==temporal_after[k] for k in ('unique_id','start_frame','end_frame','audio_track_count','settings')),'temporal pass changed unrelated timeline content')
            details['unrelated_timeline_items_untouched']=True
            ev['temporal_application']=details;ev['results']+=rows
        _require(phase6.timeline_snapshot(source)==before and all(signature(old_map[n])==v for n,v in original.items()),'automatic baseline mutated')
        _carrier_map(edited,flash,result,final_states)
        _require(phase6.timeline_snapshot(source)==before and all(signature(old_map[n])==v for n,v in original.items()),'automatic baseline mutated after layer application')
        result['applied']=len(final_states);result['carrier_clips_inserted']=len(final_states)
        _require(resolve.GetProjectManager().SaveProject() is True,'template project save failed')
        ev['baseline_untouched']=True
        for row in ev['results']:
            for err in row.get('appearance_errors',[]):
                ev['unresolved'].append({'caption_id':row['caption_id'],'ordinal':row['ordinal'],'reason':'native_effect_not_fully_applied',**err})
        ev['native_verified']=not any(x.get('geometry',{}).get('verification')=='render_pixels_required' for x in ev['results'])
        ev['input_readback_verified']=len(ev['results'])==expected_results and all(r.get('status') in ('applied','suppressed') and not r.get('appearance_errors') for r in ev['results'])
        if not ev['input_readback_verified'] or any(r.get('appearance_writes') or r.get('appearance_errors') or r.get('surface_writes') for r in ev['results']):ev['native_verified']=False
        ev['geometry_verification']='pending_render_pixel_check' if not ev['native_verified'] else 'not_required'
        ev['complete']=not ev['unresolved'] and len(ev['results'])==expected_results and all(x.get('status') in ('applied','suppressed') and not x.get('unresolved') for x in ev['results'])
        result['automatic_derivative_timeline']=result['derivative_timeline']
        result['automatic_derivative_unique_id']=result['derivative_unique_id']
        result['derivative_timeline']=name
        result['derivative_unique_id']=str(edited.GetUniqueId())
        contract=phase6.load_phase5_contract(root,Path(command['phase6_command']['payload']['manifest_path']))
        proof={'ok':False,'run_id':context['run_id']}
        try:final._export_proof(resolve,command,result,contract,proof)
        except Exception as exc:proof['error']=f'{type(exc).__name__}: {exc}'
        result['proof_export']=proof
        result['captions_only_export']=final._caption_proof_result(resolve,command,result,contract)
        result['ok']=bool(proof['ok'] and result['captions_only_export']['ok'] and ev['complete'])
        result['failed_stage']=None if result['ok'] else 'static_template_proof_or_pending'
    except Exception as exc:
        result['ok']=False
        result['failed_stage']='static_template_native_apply'
        ev['error']=f'{type(exc).__name__}: {exc}'
        ev['traceback_tail']=traceback.format_exc().splitlines()[-12:]
    return result
