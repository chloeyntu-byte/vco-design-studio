"""Generate one immutable design from the shared electrical graph."""
import copy, hashlib, json, math, re
from pathlib import Path
from .common import ROOT,read_json,write_json,sha256,electrical_hash,evaluate_expression,format_number,si_text
from .catalog import get_variant,default_project,electrical_section,LEGACY_BANK_STYLE
from .fabrication import LEGACY_CAPACITOR,refresh_binding
from . import array_scaling, bank_device, ideal_passive, metal_resistor, module_switch, naming, overlay, pdkparams, prelayout, resistors
from . import modules as _modules
from . import packs as _packs
from .identities import binding_identity, physical_hash, binding_hash as _binding_hash, model_identity as _model_identity
from .site import resolve as resolve_path


def expand_model_paths(binding):
    """Model include paths stored as site tokens (``@repo/...``, docs/BINDINGS.md) become usable paths; a binding
    without tokens is returned unchanged."""
    if not isinstance(binding, dict):
        return binding
    incs = binding.get('model_includes') or []
    if not any(str(x.get('path', '')).startswith('@') for x in incs):
        return binding
    out = dict(binding)
    out['model_includes'] = [dict(x, path=str(resolve_path(x['path']))) if str(x.get('path', '')).startswith('@') else x
                             for x in incs]
    return out


def ic_rule(family,variant=None,naming_version='v1'):
    """HB start-up kick of a structure (electrical.ic_rule): node -> (DC reference, sign of the 0.5 mV kick) in the
    oscillating mode; {} when the structure uses the default differential kick."""
    from .catalog import electrical
    try:return {k:tuple(v) for k,v in electrical(family,variant,naming_version)['ic_rule'].items()}
    except (ValueError,KeyError,OSError):return {}

def resolve_project(project):
    project = module_switch.expand(project)
    naming_version = naming.version(project)
    bank_device.selection(project)
    base=default_project(project['family'],project.get('variant'),binding=None,naming=naming_version)
    base.pop('pdk', None)
    base['schema']=bank_device.LEGACY_SCHEMA
    base.pop('switch_device')
    base.pop('hierarchy', None)
    base.update({k:v for k,v in project.items() if k not in ['parameters','registers']})
    if 'naming' not in project:
        base.pop('naming', None)
    # a project written before bank_style existed (no key: project files, frozen designs, lookup records) keeps the
    # replicate bank it was simulated with; only new projects (catalog.default_project) carry the new default
    if 'bank_style' not in project:base['bank_style']=LEGACY_BANK_STYLE
    # the same for the capacitor kind (fabrication.capacitor_kinds): no key = MIM everywhere, as simulated
    if 'capacitor' not in project:base['capacitor']=LEGACY_CAPACITOR
    # and for the magnets: no selection = the stock structures the EM results were made with
    if 'magnetics' not in project:base.pop('magnetics',None)
    if prelayout.KEY not in project:base.pop(prelayout.KEY,None)          # no key = off, as simulated
    if metal_resistor.KEY not in project:base.pop(metal_resistor.KEY,None)
    if RULES not in project:base.pop(RULES,None)                          # no key = the identity does not state them
    structure={reg:dict(conf) for reg,conf in base['registers'].items()}
    base['parameters'].update(project.get('parameters',{}))
    incoming=project.get('registers',{})
    if isinstance(incoming,list):incoming={r['name']:r for r in incoming}
    unknown=set(incoming)-set(base['registers'])
    if unknown:raise ValueError('This topology has no independent controls '+str(sorted(unknown)))
    for reg,val in incoming.items():
        if isinstance(val,int):val={'value':val}
        base['registers'][reg].update(val)
    for reg,conf in base['registers'].items():
        # a register that tracks another (Lim: drain aux bank follows the gate main bank) takes its code
        src=conf.get('track')
        if src:
            if src not in base['registers']:raise ValueError(reg+' tracks missing register '+str(src))
            sb,db=int(base['registers'][src]['bits']),int(conf['bits']);sv=int(base['registers'][src]['value'])
            # same width: same code; otherwise the same fraction of full scale; plus an optional code offset (single-ended
            # aux bank on the tank nodes: the aux share of the tank C follows the main code, the offset places 2f)
            conf['value']=_tracked_value(base['registers'],conf)
    if RULES in base:
        rules={reg:code_rule(conf) for reg,conf in base['registers'].items()}
        base[RULES]={reg:rule for reg,rule in rules.items() if rule!=code_rule(structure[reg])}
    binding=base['binding']
    if isinstance(binding,str):
        from .catalog import resolve_binding_ref
        location = Path(resolve_binding_ref(binding))
        from .pdkreg import load_binding
        binding, _ = load_binding(location, cds_lib=(base.get('work_library') or {}).get('cds_lib'))
        if isinstance(binding.get('layout'), dict):
            binding['layout'] = dict(binding['layout'])
            for key in ('rules', 'roles', 'overrides', 'flux_technology'):
                value = binding['layout'].get(key)
                if isinstance(value, str):
                    path = Path(value)
                    binding['layout'][key] = str(resolve_path(value) if value.startswith('@') else location.parent / path)
    binding=prelayout.resolve_binding(base, bank_device.resolve(base, refresh_binding(expand_model_paths(binding))))
    base['binding']=metal_resistor.resolve_binding(base, binding)
    if 'simulation' in base:
        base['simulation'] = copy.deepcopy(base['simulation'])
        naming.normalize_initial_conditions(base)
    table=base.get('bias_table')
    if table:base['parameters'][table['param']]=bias_at(table,int(base['registers'][table.get('register','main')]['value']))
    return base

# Project key: how each register gets its code ({register: {track, offset, split}} where it differs from the structure),
# part of the design identity. New projects have it; one written before it keeps the identity it was recorded with.
RULES='register_rules'
RULE_FIELDS=('track','offset','split')

def code_rule(conf):
    """The rule a register of a design gets its code by, {} for an independent one. A project set to one code of a design
    (set_codes) keeps the rule of the design in ``rule``."""
    conf=conf.get('rule') or conf
    return {'track':conf['track'],'offset':int(conf.get('offset') or 0),'split':bool(conf.get('split'))} if conf.get('track') else {}

def _tracked_value(registers,conf):
    src=registers[conf['track']];sb,db=int(src['bits']),int(conf['bits']);sv=int(src['value'])
    v=sv if sb==db else int(round(sv*(2**db-1)/(2**sb-1)))
    return min(2**db-1,max(0,v+int(conf.get('offset',0))))

def set_codes(project,codes):
    """Set register codes explicitly (in place). A split-tank aux that tracks main (autosize marks it split=True) is
    detached when its code is given (``rule`` then keeps the rule of the design: the same design at another code); a structural tracking register (Lim: drain bank = gate bank) only accepts its
    tracked code, anything else is refused."""
    regs=project['registers']
    for reg,value in codes.items():
        conf=regs[reg]
        if conf.get('track') and conf.get('split'):
            if RULES in project:conf['rule']=code_rule(conf)
            conf.pop('track',None);conf.pop('offset',None);conf.pop('split',None)
        conf['value']=int(value)
    for reg,value in codes.items():
        conf=regs[reg]
        if conf.get('track') and _tracked_value(regs,conf)!=int(value):
            raise ValueError('%s tracks %s (code %d); an independent %s=%d is not a design of this structure'%(reg,conf['track'],_tracked_value(regs,conf),reg,int(value)))
    return project

def bias_at(table,code):
    """Per-code bias (project['bias_table'], gain equalization): {'param': 'vdc', 'register': 'main',
    'points': {code: value}}; piecewise linear in the code between the designed points, clamped at the ends."""
    pts=sorted((int(k),float(v)) for k,v in table['points'].items())
    if not pts:raise ValueError('bias_table has no points')
    if code<=pts[0][0]:return pts[0][1]
    for (c1,v1),(c2,v2) in zip(pts,pts[1:]):
        if code<=c2:return round(v1+(v2-v1)*(code-c1)/(c2-c1),6)
    return pts[-1][1]

def bias_expr(table,variable=None):
    """bias_at as a solver expression of the code variable (default <REGISTER>_CODE): piecewise linear between the
    designed points, clamped at the ends, without whitespace (a Maestro design variable that is one expression, read
    by tbgen as a default and not as a sweep axis). Same value as bias_at at every integer code (within its 1e-6 rounding)."""
    pts=sorted((int(k),float(v)) for k,v in table['points'].items())
    if not pts:raise ValueError('bias_table has no points')
    var=variable or str(table.get('register','main')).upper()+'_CODE'
    out=format_number(pts[0][1])
    for (c1,v1),(c2,v2) in zip(pts,pts[1:]):
        if c2==c1 or v2==v1:continue
        out+='%+.10g*(min(max(%s,%d),%d)-%d)'%((v2-v1)/(c2-c1),var,c1,c2,c1)
    return out

def table_expr(values,variable,default):
    """Integer table {code: value} as a solver expression of the code variable: default plus one indicator term per
    code that differs from it ((1-min(1,abs(VAR-c))) is 1 at that integer code and 0 at every other one); only
    arithmetic, so the same text works in Spectre and as a Maestro design variable."""
    out=format_number(default)
    for c,v in sorted((int(k),v) for k,v in values.items()):
        if v!=default:out+='%+.10g*(1-min(1,abs(%s-%d)))'%(v-default,variable,c)
    return out

def _scale_switch(vals,scale,limits):
    """Scale a bank switch's total width W*nf*m by scale inside the declared w/nf limits (lower and upper): fingers
    first, then finger width, then the multiplier; at the smallest legal device the switch stays at that size."""
    m=float(vals.get('m',1));total=vals['w']*vals.get('nf',1)*m*scale
    wlo,whi=(limits.get('w') or [None,None]);nflo,nfhi=(limits.get('nf') or [None,None])
    nflo=int(nflo or 1)
    nf=max(nflo,int(round(vals.get('nf',1)*scale)));w=total/(nf*m)
    if whi and w>whi:nf=max(nflo,int(math.ceil(total/(whi*m))));w=total/(nf*m)
    if nfhi and nf>nfhi:
        mult=int(math.ceil(nf/nfhi));nf=max(nflo,int(math.ceil(nf/mult)));m*=mult;w=total/(nf*m)
    if wlo and w<wlo:w=wlo                          # nf at its lower bound and the finger at its minimum width
    if whi and w>whi:w=whi
    vals['w']=w;vals['nf']=float(nf)
    if 'm' in vals or m!=1:vals['m']=float(m)

def _module_role(inst,default):
    """Binding role of a device whose module has its own device (modules.assign: '<role>@<module>'); else ``default``,
    the role these sites have always used."""
    key=inst.get('binding_role') or ''
    return key if '@' in key else default

def _series_count(vals,scale,binding,linear=False,role='cap'):
    """Smallest number n (1..4) of equal series capacitors whose geometry (n x the target capacitance each) stays inside
    the cap role's declared l/w domain; 1 when the scaled unit is legal or no limit is declared."""
    lim=(binding.get('roles',{}).get(role,{}).get('limits') or binding.get('limits',{}).get('cap') or {})
    lmin=(lim.get('l') or [None])[0];wmin=(lim.get('w') or [None])[0]
    if not lmin and not wmin:return 1
    for n in range(1,5):
        if linear:
            if not lmin or vals['l']*n*scale>=lmin*(1-1e-12):return n
            continue
        side=math.sqrt(n*scale)
        if (not lmin or vals['l']*side>=lmin*(1-1e-12)) and (not wmin or vals['w']*side>=wmin*(1-1e-12)):return n
    return 4

BANK_STYLES=('replicate','replicate_mcap','scaled')
STRIP_ASPECT_MAX=None  # default lt/wt limit of a scaled bank's MIM strip: none (no multiplier, Q not a
                       # concern; one strip per side up to the l domain, then m strips side by side).

def bank_styles(project):
    """Bank construction per register (docs/SCHEMATIC.md "Bank styles"): project['bank_style'] is one style for every
    register or {register: style}; a project without the key is read as replicate (legacy projects; new projects from
    catalog.default_project state replicate_mcap). hybrid is reserved and refused."""
    regs=list(project.get('registers',{}))
    raw=project.get('bank_style','replicate')
    if raw in (None,''):raw='replicate'
    out={r:raw for r in regs} if isinstance(raw,str) else {r:raw.get(r,'replicate') for r in regs}
    if isinstance(raw,dict) and set(raw)-set(regs):raise ValueError('bank_style names unknown registers '+str(sorted(set(raw)-set(regs))))
    for r,s in out.items():
        if s=='hybrid':raise ValueError('bank_style hybrid is reserved (not implemented); use '+' | '.join(BANK_STYLES))
        if s not in BANK_STYLES:raise ValueError('bank_style of %s must be one of %s, got %r'%(r,'|'.join(BANK_STYLES),s))
    return out

def is_bank_cell(name):
    """A switched-capacitor cell of a bank: replicate unit CT_R3U_<reg> or scaled bit cell CT_R3B<k>_<reg>."""
    return bool(re.fullmatch(r'CT_R3U_\w+|CT_R3B\d+_\w+',str(name)))

def scale_device_width(vals,factor,limits):
    """One MOS device with factor x the total width W*nf*m, inside the declared w/nf domain (scaled bank bit cell).
    Fingers first at the same finger width; beyond the finger limit the finger width moves inside its domain; the
    multiplier m is used only when nf_max x w_max is not enough (then the smallest m). Among legal choices: smallest
    m, then the finger width closest to the original one."""
    w0=float(vals['w']);nf0=float(vals.get('nf',1));m0=float(vals.get('m',1));total=w0*nf0*m0*factor
    wlo,whi=(limits.get('w') or [None,None]);nflo,nfhi=(limits.get('nf') or [None,None])
    nflo=int(nflo or 1);nfhi=int(nfhi) if nfhi else max(nflo,int(round(nf0*factor)))
    for m in range(int(m0),int(m0)*4096+1):
        best=None
        for nf in range(nflo,nfhi+1):
            w=total/(nf*m)
            if (wlo and w<wlo*(1-1e-9)) or (whi and w>whi*(1+1e-9)):continue
            key=(abs(math.log(w/w0)),nf)
            if best is None or key<best[0]:best=(key,nf,w)
        if best:
            vals['w']=best[2];vals['nf']=float(best[1])
            if 'm' in vals or m!=1:vals['m']=float(m)
            return vals
    raise ValueError('bank switch of %.4g um total width has no legal geometry'%(total*1e6))

def _res_model_r(l,w,rm):
    return resistors.sheet_resistance(l,w,rm)

def scale_resistor(vals,factor,role):
    """One resistor with 1/factor of the resistance (scaled bank bit cell). Ideal: r/factor. Poly: the width first at
    the same length (same area per conductance as the replicated units), then the length at the widest legal width,
    then m parallel copies; resistance from the binding's resistance_model when declared, else R ~ l/w. Squares l/w
    stay inside role.squares (default [1, 20] widened to the unit's own l/w)."""
    if 'r' in vals and 'l' not in vals:vals['r']=float(vals['r'])/factor;return vals
    lim=role.get('limits') or {};rm=role.get('resistance_model') or {}
    wlo,whi=(lim.get('w') or [None,None]);llo,lhi=(lim.get('l') or [None,None])
    l0,w0,m0=float(vals['l']),float(vals['w']),float(vals.get('m',1))
    # squares window: the binding's role.squares; without one [1, 20] widened to include the unit's own l/w (a long
    # unit may have far more squares: the bit cell may not be refused for a shape the unit has)
    sqlo,sqhi=role.get('squares') or rm.get('squares') or [min(1.0,l0/w0),max(20.0,l0/w0)]
    rfun=(lambda l,w:_res_model_r(l,w,rm)) if rm.get('sheet_ohm') else (lambda l,w:l/w)
    def solve(f,lo,hi):                               # monotonic bisection f(x)=0 on [lo,hi]
        a,b=lo,hi
        if f(a)*f(b)>0:return None
        for _ in range(100):
            c=(a+b)/2
            if f(a)*f(c)<=0:b=c
            else:a=c
        return (a+b)/2
    def legal(l,w):
        return ((not wlo or w>=wlo*(1-1e-9)) and (not whi or w<=whi*(1+1e-9)) and (not llo or l>=llo*(1-1e-9))
                and (not lhi or l<=lhi*(1+1e-9)) and sqlo*(1-1e-9)<=l/w<=sqhi*(1+1e-9))
    r0=rfun(l0,w0)/m0
    for m in range(int(m0),int(m0)*4096+1):
        target=r0*factor**-1*m                        # each of the m parallel devices
        wmax=whi or max(w0*factor,w0)*4
        w=solve(lambda x:rfun(l0,x)-target,w0,wmax)   # lower R: only wider (or shorter) than the unit
        if w and legal(l0,w):
            vals['w']=w;vals['l']=l0
            if 'm' in vals or m!=1:vals['m']=float(m)
            return vals
        l=solve(lambda x:rfun(x,wmax)-target,max(llo or 0,float(rm.get('dl_m',0))+l0*1e-3),l0)
        if l and legal(l,wmax):
            vals['w']=wmax;vals['l']=l
            if 'm' in vals or m!=1:vals['m']=float(m)
            return vals
    raise ValueError('bank bias resistor R/%g has no legal geometry'%factor)

def bias_resistor_geometry(vals,factor,role):
    """Poly bank bias resistor with factor x its resistance (bank pre-tune): the
    length at the same width first; beyond the role's length limit the length stays at the limit and the width narrows
    (above: below the length floor the width widens), solved from the binding's resistance_model (a narrower strip
    reaches a higher resistance within the length limit). Without a resistance model, or with no
    legal width, the length alone (R ~ l; the netlist check then reports a length outside the model domain)."""
    lim=role.get('limits') or {};rm=role.get('resistance_model') or {}
    l0,w0=float(vals['l']),float(vals['w'])
    llo,lhi=(lim.get('l') or [None,None]);wlo,whi=(lim.get('w') or [None,None])
    if not rm.get('sheet_ohm'):
        vals['l']=l0*factor;return vals
    target=_res_model_r(l0,w0,rm)*factor
    rsh,dw,dl,rend=float(rm['sheet_ohm']),float(rm.get('dw_m',0)),float(rm.get('dl_m',0)),float(rm.get('end_ohm_m',0))
    l=dl+(target-2*rend/w0)*(w0-dw)/rsh                # R(l, w0) = target
    if (lhi is None or l<=lhi*(1+1e-9)) and (llo is None or l>=llo*(1-1e-9)):
        vals['l']=l;return vals
    lb=lhi if (lhi is not None and l>lhi) else llo
    # R(lb, w) = rsh (lb-dl)/(w-dw) + 2 rend/w = target: a*w^2 + b*w + c = 0 with a = target, b = -(target dw +
    # rsh (lb-dl) + 2 rend), c = 2 rend dw; the larger root is the physical width (w > dw)
    a,b,c=target,-(target*dw+rsh*(lb-dl)+2*rend),2*rend*dw
    w=(-b+math.sqrt(max(b*b-4*a*c,0.0)))/(2*a)
    if (wlo is None or w>=wlo*(1-1e-9)) and (whi is None or w<=whi*(1+1e-9)):
        vals['l']=lb;vals['w']=w;return vals
    vals['l']=l;return vals

def scale_cap_strip(vals,factor,role,fab,aspect_max=None):
    """One capacitor of about factor x the unit capacitance with one side fixed (bank_style scaled: "fixed finger
    length, more fingers"). MIM (l, w): w (the narrower side, wt) stays, l grows; the length is solved from the PDK
    model formula (binding fabrication.fixed_cap.models for the mimflag) so the nominal ratio is exact up to the grid,
    else l x factor. Beyond the l domain or the aspect limit l/w <= aspect_max (the model's MIM Q falls with the strip
    length beyond a few squares; project bank_scaled.strip_aspect_max, default None = STRIP_ASPECT_MAX: the bank may use m for Q, docs/RULES.md "Devices"; null = no limit): m equal strips (the
    smallest m). Finger-length MOM (l only): l x factor."""
    lim=role.get('limits') or {};lhi=(lim.get('l') or [None,None])[1]
    if 'l' not in vals or 'w' not in vals:
        if 'l' in vals:vals['l']=float(vals['l'])*factor;return vals
        vals['c']=float(vals['c'])*factor;return vals
    l0,w0,m0=float(vals['l']),float(vals['w']),float(vals.get('m',1))
    coef=((fab or {}).get('models') or {}).get(str(int(vals.get('mimflag',0))) if vals.get('mimflag') is not None else '')
    if coef:
        from .fabrication import mim_c
        cap=lambda l,w:mim_c(l,w,coef)
    else:cap=lambda l,w:l*w
    target=cap(l0,w0)*m0*factor
    for m in range(int(m0),int(m0)*4096+1):
        per=target/m;a,b=w0*(1-1e-9),(lhi or l0*factor*4)*4
        if cap(b,w0)<per:continue
        for _ in range(100):
            c=(a+b)/2
            if cap(c,w0)<per:a=c
            else:b=c
        l=(a+b)/2
        if (lhi and l>lhi*(1+1e-9)) or (aspect_max and l>float(aspect_max)*w0*(1+1e-9)):continue
        vals['l']=max(l,w0);vals['w']=w0
        if 'm' in vals or m!=1:vals['m']=float(m)
        return vals
    raise ValueError('bank capacitor x%g has no legal strip geometry'%factor)

def switch_unit(project):
    """project['switch_unit'] (docs/SCHEMATIC.md "Switch unit"): None (key absent) or {'nf_max': N}: a per-bit bank switch
    with more than N fingers is split into m equal copies (m x nf/m, same finger width and total width) so that the
    layout can arrange the copies (sca.switch_arrange). Raises ValueError on a bad shape."""
    raw=project.get('switch_unit') if isinstance(project,dict) else None
    if raw in (None,{},''):return None
    if not isinstance(raw,dict) or set(raw)!={'nf_max'}:raise ValueError('switch_unit must be {"nf_max": N}, got %r'%(raw,))
    v=raw['nf_max']
    if isinstance(v,bool) or not isinstance(v,(int,float)) or float(v)!=int(v) or int(v)<1:raise ValueError('switch_unit.nf_max must be a positive integer, got %r'%(v,))
    return {'nf_max':int(v)}

def split_switch(vals,nf_max):
    """m x nf -> (m k) x (nf / k) with the smallest k dividing nf such that nf / k <= nf_max (exact total width)."""
    nf=int(round(float(vals.get('nf',1))));m=float(vals.get('m',1))
    if nf<=nf_max:return vals
    k=next((k for k in range(2,nf+1) if nf%k==0 and nf//k<=nf_max),None)
    if k is None:raise ValueError('switch_unit.nf_max %d: no equal split of nf %d'%(nf_max,nf))
    vals['nf']=float(nf//k);vals['m']=float(m*k)
    return vals

def _scaled_banks(g,byname,graphs,styles,binding,aspect=None,sw_unit=None,scaling=None):
    """Per-bit bank cells (docs/SCHEMATIC.md "Bank styles"): CT_R3_<reg> holds one bit cell CT_R3B<k>_<reg> (instance
    IB<k>) per bit instead of 2^k replicated units (bank_style replicate). Bit cell k = the final unit (after every
    scale and override) with one switch of 2^k x the total width (scale_device_width), one bias resistor per side at
    R/2^k (scale_resistor) and one inverter of 2^k x the width (inv_x<2^k>: the gate node sees the same driver
    impedance per switch width as the replicated units). Capacitors: replicate_mcap m x 2^k unit MIMs (exact ratio);
    scaled one strip per side with the unit's narrow side fixed and the other grown (scale_cap_strip, nominal ratio
    from the model formula). The unit CT_R3U_<reg> leaves the graph."""
    fab=((binding.get('fabrication') or {}).get('fixed_cap') if isinstance(binding,dict) else None)
    roles=binding.get('roles',{}) if isinstance(binding,dict) else {}
    invs={}
    def inv_cell(factor):
        if factor==1:return 'inv'
        name='inv_x%d'%factor
        if name not in invs:
            base=copy.deepcopy(byname['inv']);base['name']=name
            for x in base['instances']:
                if x['role'] in ('nmos','pmos') and not x.get('ideal'):
                    scale_device_width(x['parameters'],factor,roles.get(_module_role(x,x['role']),{}).get('limits',{}))
                elif x['role'] in ('nmos','pmos'):x['parameters']['w']*=factor
            invs[name]=base
        return name
    record={}
    for reg,style in styles.items():
        if style not in ('scaled','replicate_mcap'):continue
        unit=byname.get('CT_R3U_'+reg);bank=byname.get('CT_R3_'+reg)
        if not unit or not bank:raise ValueError('bank_style scaled: no unit/bank subcircuit for register '+reg)
        bits=len([x for x in bank['ports'] if re.fullmatch(r'B\d+',x['name'])])
        explicit = (scaling or {}).get(array_scaling.module_for(reg), {})
        cells=[]
        for k in range(bits):
            f=2**k;cell=copy.deepcopy(unit);cell['name']='CT_R3B%d_%s'%(k,reg);cell['bit']=k;cell['factor']=f
            parallel_caps = []
            for x in cell['instances']:
                vals=x['parameters']
                if getattr(explicit.get(_modules.slot_for(array_scaling.module_for(reg), x['role'])), 'param', None):
                    continue
                if x['role']=='cap' and style=='scaled' and f>1:
                    scale_cap_strip(vals,f,roles.get(_module_role(x,'cap'),{}) if not x.get('ideal') else {},fab,aspect)
                elif x['role']=='cap':
                    role = x.get('binding_role') or x['role']
                    cap_binding = roles.get(role, {})
                    mapping = cap_binding.get('netlist_parameter_map', cap_binding.get('parameter_map', {}))
                    has_multiplier = 'm' in (vals if x.get('ideal') else mapping)
                    if has_multiplier:
                        vals['m'] = float(vals.get('m', 1)) * f
                    elif 'c' in vals:
                        vals['c'] = float(vals['c']) * f
                    else:
                        # Without a multiplier, keep the geometry and realize the parallel devices explicitly.
                        count = float(vals.pop('m', 1)) * f
                        if count < 1 or not count.is_integer():
                            raise ValueError(f'{x["name"]}: parallel capacitors need an integral count')
                        for index in range(2, int(count) + 1):
                            parallel_caps.append(dict(copy.deepcopy(x), name=f'{x["name"]}_P{index}'))
                elif x['role'] in ('nmos','pmos') and f>1:
                    if x.get('ideal'):vals['w']*=f
                    else:scale_device_width(vals,f,roles.get(x.get('binding_role') or x['role'],{}).get('limits',{}))
                if x['role']=='nmos' and sw_unit and not x.get('ideal'):split_switch(vals,sw_unit['nf_max'])
                elif x['role']=='res' and f>1:
                    scale_resistor(vals,f,roles.get(_module_role(x,'res'),{}) if not x.get('ideal') else {})
                    if 'r_ohm' in x:x['r_ohm']/=f
                elif x['role']=='subckt' and x['master']=='inv':x['master']=inv_cell(f)
            cell['instances'].extend(parallel_caps)
            cells.append(cell)
        bank['instances']=[{'name':'IB%d'%k,'role':'subckt','master':cells[k]['name'],
                            'nodes':{'N':'N','P':'P','SW':'B%d'%k,'VDD':'VDD','VSS':'VSS'},'parameters':{},'position':[4*k,0]} for k in range(bits)]
        at=g['subcircuits'].index(unit)
        g['subcircuits'][at:at+1]=cells
        record[reg]={'style':style,'cells':[c['name'] for c in cells]}
    if invs:
        at=next(i for i,s in enumerate(g['subcircuits']) if s['name']=='inv')+1
        g['subcircuits'][at:at]=[invs[k] for k in sorted(invs,key=lambda n:int(n.split('_x')[1]))]
    for reg,style in styles.items():record.setdefault(reg,{'style':style})
    graphs[:]=g['subcircuits']+[g];byname.clear();byname.update({x['name']:x for x in graphs})
    return record

def aux_on_tank(graph):
    """True when an aux bank is single-ended (one side on VSS) on a node of the differential main bank (Murphy: CM
    banks OUTP/OUTN->VSS). Such a bank is part of the differential tank capacitance as well as of the CM path, so the
    aux code shares the frequency tuning."""
    insts=graph['instances']
    main_nodes={n for x in insts if str(x.get('master','')).startswith('CT_R3_main') for k,n in x['nodes'].items() if k in ('P','N')}
    for x in insts:
        if str(x.get('master','')).startswith('CT_R3_aux'):
            p,n=x['nodes'].get('P'),x['nodes'].get('N')
            if (n=='VSS' and p in main_nodes) or (p=='VSS' and n in main_nodes):return True
    return False

def _unit_cap_area(sub):
    return sum(x['parameters'].get('l',0)*x['parameters'].get('w',1) for x in sub['instances'] if x['role']=='cap')/max(1,sum(1 for x in sub['instances'] if x['role']=='cap'))

def _switch_width(sub):
    return sum(x['parameters']['w']*x['parameters'].get('nf',1)*x['parameters'].get('m',1) for x in sub['instances'] if x['role'] in ('nmos','pmos'))

def se_switch_factor(graph,byname,par):
    """Width factor of the aux bank switch when the aux bank hangs single-ended on the tank (aux_on_tank): a single
    capacitor with its switch to ground sees the full Ron, a differential unit C-SW-C half of it per side; for the same
    on-state Q the single-ended switch is sized at se_switch_factor (default 2) x the main unit's width per unit
    capacitance (more switch width = more off-state parasitic). 1 when not applicable."""
    k=float(par.get('se_switch_factor',2.0))
    m,a=byname.get('CT_R3U_main'),byname.get('CT_R3U_aux')
    if k<=0 or not m or not a or not aux_on_tank(graph):return 1.0
    am,aa,wm,wa=_unit_cap_area(m),_unit_cap_area(a),_switch_width(m),_switch_width(a)
    if not (am>0 and aa>0 and wm>0 and wa>0):return 1.0
    return k*(wm/am)*aa/wa

def _check_magnetics(instances):
    """Every coupling |k| < 1 and the inductance matrix of the coupled inductors positive definite (a scaled coupling
    group must stay physical)."""
    inds={x['name']:float(x['parameters']['l']) for x in instances if x['role']=='ind'}
    ks=[x for x in instances if x['role']=='mutual']
    if not ks:return
    names=sorted({n for x in ks for n in (x['parameters'].get('ind1'),x['parameters'].get('ind2')) if n in inds})
    idx={n:i for i,n in enumerate(names)};m=[[0.0]*len(names) for _ in names]
    for n,i in idx.items():m[i][i]=inds[n]
    for x in ks:
        k=float(x['parameters']['coupling']);a,b=x['parameters'].get('ind1'),x['parameters'].get('ind2')
        if not abs(k)<1:raise ValueError('coupling %s = %.4f: |k| must be < 1'%(x['name'],k))
        if a in idx and b in idx:
            v=k*math.sqrt(inds[a]*inds[b]);m[idx[a]][idx[b]]=m[idx[b]][idx[a]]=v
    n=len(names);L=[[0.0]*n for _ in range(n)]
    for i in range(n):
        for j in range(i+1):
            t=m[i][j]-sum(L[i][q]*L[j][q] for q in range(j))
            if i==j:
                if t<=1e-30*max(1e-30,m[i][i]):raise ValueError('coupled inductance matrix is not positive definite (couplings too strong together)')
                L[i][i]=math.sqrt(t)
            else:L[i][j]=t/L[j][j]

def bank_logic_vdd(project):
    """Supply of the bank switch drivers and register bits: parameter vdd_bank, else the binding's bank_logic_vdd
    (e.g. a PDK whose logic devices run at another level), else the core VDD."""
    par=project.get('parameters',{});vdd=float(evaluate_expression(par.get('vdd',1.0)))
    v=par.get('vdd_bank')
    if v in (None,'',0,0.0):v=(project.get('binding') or {}).get('bank_logic_vdd') if isinstance(project.get('binding'),dict) else None
    v=float(evaluate_expression(v)) if v not in (None,'') else vdd
    if not math.isfinite(v) or v<=0:raise ValueError('vdd_bank must be positive')
    return v

def _is_program_model(path):
    """A model file shipped with the program (data/pdk_models, e.g. the bank switch model added by make_graph). A
    resolved project keeps the absolute path of the checkout that wrote it; another checkout must not read that as a
    change of model source (a project from one clone re-resolved in another failed 'Same model name ...')."""
    parts=Path(str(path)).parts
    return len(parts)>=3 and parts[-3:-1]==('data','pdk_models')

def _bank_switch_paths(binding):
    """Model files of the program among the binding's includes (not a change of the device model source)."""
    return {str(Path(x['path']).resolve()) for x in (binding.get('model_includes',[]) if isinstance(binding,dict) else []) if _is_program_model(x['path'])}

def _model_sources(binding):
    """{logical model reference: path} of the PDK model includes (program models excluded; sections are corners of
    the same source, as before)."""
    from .identities import model_ref
    binding=prelayout.strip(binding)
    return {model_ref(x['path'],x):str(x['path']) for x in (binding.get('model_includes',[]) if isinstance(binding,dict) else []) if not _is_program_model(x['path'])}

def _model_source_changed(source,target):
    """Do the target's model files differ from the template's (the default binding)? By logical reference,
    not by path (the same files under another root are the same source, docs/NEW_PDK.md); when both files are
    readable here their contents decide as well."""
    a,b=_model_sources(source),_model_sources(target)
    if set(a)!=set(b):return True
    for key,path in a.items():
        other=b[key]
        if path!=other and Path(path).is_file() and Path(other).is_file():
            if _file_sha(path)!=_file_sha(other):return True
            # the files the listed file+sections include (modeldeps closure, the same as physical_identity)
            da,db=_closure_deps(source,path),_closure_deps(target,other)
            if any(da[k]!=db[k] for k in set(da)&set(db)):return True
    return False

def _closure_deps(binding,path):
    """{section: (dependencies, unresolved)} of one listed model file of a binding (modeldeps.closure_of)."""
    from .modeldeps import closure_of
    out={}
    for x in binding.get('model_includes',[]) if isinstance(binding,dict) else []:
        if str(x['path'])==str(path):
            sec=x.get('section') or None
            out[sec or '']=closure_of(path,sec)
    return out

def _file_sha(path):
    from .pdkreg import file_sha256
    return file_sha256(path)

def _bank_switch_and_supply(p,g,graphs,par,migration):
    """Bank switch device and bank logic supply.
    Switch: when the binding names a low-Vt RF switch (binding.bank_switch: neither PDK ships an RF LVT, so it is the
    PDK RF NMOS with its core Vth shifted to the logic LVT, a legacy generated model file), every NMOS
    in a bank unit (CT_R3U_*; the drivers live in 'inv') is netlisted with it at the same geometry. bank_switch_lvt=0
    keeps the RF standard-Vt device.
    Supply: when the bank logic level differs from VDD, the banks' VDD pin (drivers) goes to a separate net VDDB and the
    testbench drives VDDB and the register bits at that level; the switch gate drive and the off-state reverse bias
    then follow it."""
    b=p['binding'];sw=b.get('bank_switch') if isinstance(b,dict) else None
    if sw and (p.get('switch_device') == bank_device.LEGACY
               or float(evaluate_expression(par.get('bank_switch_lvt',1)))):
        path=overlay.repo_file(sw['include'])
        if not path.is_file():raise FileNotFoundError('bank switch model file missing: '+str(path))
        n=0
        for graph in graphs:
            if not is_bank_cell(graph['name']):continue
            for inst in graph['instances']:
                if inst['role']=='nmos' and not inst.get('ideal') and not inst.get('binding_role'):
                    inst['model_override']=sw['model'];n+=1
                    migration.append({'instance':graph['name']+'/'+inst['name'],'policy':'bank_switch_lvt','to_model':sw['model'],
                                      'qualification':sw.get('note','constructed low-Vt RF switch, not foundry-qualified')})
        if n:
            includes = b.get('model_includes', [])
            prior = [item for item in includes if _is_program_model(item['path']) and Path(item['path']).name == path.name]
            # A byte-identical recorded model keeps a resolved binding stable across checkouts.
            recorded = Path(prior[0]['path']) if len(prior) == 1 and set(prior[0]) == {'path'} else None
            if recorded != path and (recorded is None or not recorded.is_file() or sha256(recorded) != sha256(path)):
                p['binding'] = b = copy.deepcopy(b)
                b['model_includes'] = [item for item in includes if item not in prior] + [{'path': str(path)}]
    vb=bank_logic_vdd(p);vdd=float(evaluate_expression(par['vdd']))
    # a separate net VDDB (port, testbench source VDDB_SRC at vdd_bank) when the level differs from VDD or the design
    # asks for it (bank_supply_separate = 1: every new design cell, docs/RULES.md Supply; the tail-resistor switches of
    # a tail-R array use the same net and parameter)
    if abs(vb-vdd)>1e-9 or float(evaluate_expression(par.get('bank_supply_separate',0)) or 0):
        moved=0
        for inst in g['instances']:
            if str(inst.get('master','')).startswith('CT_R3_') and inst['nodes'].get('VDD')=='VDD':
                inst['nodes']['VDD']='VDDB';moved+=1
        if moved and not any(x['name']=='VDDB' for x in g['ports']):
            g['ports'].append({'name':'VDDB','direction':'inputOutput'})
        par['vdd_bank']=vb
        p['parameters']['vdd_bank']=vb

def _core_total(vals,par,role_binding):
    """Total core width x core_total_scale s (gain recovery width knob),
    applied after the finger legalization: s > 1 is built with the parallel multiplier m = ceil(s) and the finger width
    x s/m (an integer s keeps the finger width; m and wider fingers are equivalent);
    s < 1 narrows the fingers. A finger width below the PDK minimum gives fewer fingers at the same total width. The
    bias device (MB*) is not scaled. Without the key (s = 1) the devices are unchanged (graph_hash kept)."""
    ts=float(evaluate_expression(par.get('core_total_scale',1.0)))
    if not math.isfinite(ts) or ts<=0:raise ValueError('core_total_scale must be positive and finite')
    if abs(ts-1)<=1e-12:return
    if ts>1 and 'm' in role_binding.get('netlist_parameter_map',{}):
        mult=max(1,math.ceil(ts-1e-9));vals['m']=float(vals.get('m',1)*mult);vals['w']*=ts/mult
    else:
        vals['w']*=ts
    wmin=(role_binding.get('limits',{}).get('w') or [None,None])[0]
    if wmin and vals['w']<wmin*(1-1e-12) and vals.get('nf',1)>1:
        total=vals['w']*vals['nf'];nf=max(1,math.floor(total/wmin));vals['nf']=float(nf);vals['w']=total/nf
    wmax=(role_binding.get('limits',{}).get('w') or [None,None])[1]
    if wmax and vals['w']>wmax*(1+1e-12) and 'nf' in vals:
        total=vals['w']*vals['nf'];nf=math.ceil(total/wmax);vals['nf']=float(nf);vals['w']=total/nf

def drop_unused_ports(graph):
    """Remove top-level ports that no instance uses: the bias input VDC exists only for a structure whose devices
    use it (a tail / top current source, a gate bias); otherwise the symbol, netlist, OA and the TB request have no
    VDC pin (decided from the graph, not by structure). Returns the removed port names (graph['removed_ports'])."""
    used={n for inst in graph['instances'] for n in inst['nodes'].values()}
    removed=[q['name'] for q in graph['ports'] if q['name'] not in used]
    if removed:
        graph['ports']=[q for q in graph['ports'] if q['name'] in used]
        graph['removed_ports']=removed
    return removed

def make_graph(project):
    p=resolve_project(project);v=get_variant(p['family'],p['variant']);g=copy.deepcopy(v['graph']);par=p['parameters']
    for key in ['L_scale','core_width_scale','bank_cap_scale','aux_cap_scale','loss_scale','k_scale']:
        par[key]=evaluate_expression(par[key])
        if par[key]<=0:raise ValueError(key+' must be positive')
    length_scale = evaluate_expression(par.get('core_length_scale', 1.0))
    if not math.isfinite(length_scale) or length_scale <= 0:
        raise ValueError('core_length_scale must be positive and finite')
    graphs=g['subcircuits']+[g];byname={x['name']:x for x in graphs}
    for reg,conf in p['registers'].items():
        bits=int(conf['bits']);value=int(conf.get('value',0))
        if not 1<=bits<=12:raise ValueError('Register width must be 1..12; >12 requires explicit implementation sizing')
        if not 0<=value<2**bits:raise ValueError(reg+' register value outside width')
        bank=byname['CT_R3_'+reg];pins=['B'+str(i) for i in range(bits-1,-1,-1)]
        bank['ports']=[{'name':n,'direction':'inputOutput'} for n in ['N','P']+pins+['VDD','VSS']]
        bank['instances']=[{'name':'I%d_%d'%(bit,j),'role':'subckt','master':'CT_R3U_'+reg,'nodes':{'N':'N','P':'P','SW':'B'+str(bit),'VDD':'VDD','VSS':'VSS'},'parameters':{},'position':[4*bit,4*j]} for bit in range(bits) for j in range(2**bit)]
        old=[x['name'] for x in g['ports']];start=next(i for i,n in enumerate(old) if n.startswith(reg+'_B'))
        old=[n for n in old if not n.startswith(reg+'_B')];old[start:start]=[reg+'_'+n for n in pins]
        g['ports']=[{'name':n,'direction':'inputOutput'} for n in old]
        for inst in g['instances']:
            if inst.get('master')==bank['name']:
                inst['nodes']={k:val for k,val in inst['nodes'].items() if not re.fullmatch(r'B\d+',k)}
                inst['nodes'].update({pin:reg+'_'+pin for pin in pins})
        record=next(x for x in g['registers'] if x['name']==reg);record.update(bits=bits,default=value,pins_msb_first=[reg+'_'+n for n in pins])
    # per-module devices (binding module_roles, modules.py): instances of an overridden module get their derived
    # binding role before migration and scaling; a binding without module_roles is untouched
    p['binding']=_modules.assign(g,pdkparams.repair_derived(p['binding']))
    migration=[]
    from .catalog import resolve_binding_ref, DEFAULT_BINDING
    source_binding=expand_model_paths(read_json(resolve_binding_ref(DEFAULT_BINDING)))
    model_source_changed=_model_source_changed(source_binding,p['binding'])
    for sub in graphs:
        for inst in sub['instances']:
            if inst.get('ideal') or inst['role']=='subckt':continue
            binding=p['binding'].get('roles',{}).get(inst.get('binding_role') or inst['role'],{})
            if model_source_changed and binding.get('model')==inst.get('source_model') and binding.get('geometry_policy') not in ('target_seed','preserve_verified'):
                raise ValueError('Same model name from different model files requires explicit geometry_policy target_seed or preserve_verified: '+inst['role'])
            if model_source_changed and binding.get('model')==inst.get('source_model') and binding.get('geometry_policy')=='preserve_verified':
                migration.append({'instance':sub['name']+'/'+inst['name'],'policy':'preserve_verified','from_model':inst.get('source_model'),'to_model':binding['model'],'qualification':'caller explicitly preserved geometry across model sources; target-domain/performance requires evidence'})
            if binding.get('model') and (binding['model']!=inst.get('source_model') or binding.get('geometry_policy')=='target_seed'):
                seed=binding.get('seed_parameters')
                if not seed:raise ValueError('Different target model requires characterized/default seed: '+inst['role'])
                before=copy.deepcopy(inst['parameters'])
                # Canonical geometry is resolved once; UI/native/netlist see the same migrated devices.
                if inst['role'] in ['cap','res']:
                    after={k:evaluate_expression(v) for k,v in seed.items()}
                    if 'm' in before and pdkparams.netlisted(binding,'m'):after['m']=before['m']
                    # a resistor whose value is part of the circuit (Du RREJ) declares it per device (r_ohm):
                    # a binding without the source PDK resistor gets that value, not its seed
                    if inst['role']=='res' and inst.get('r_ohm') is not None and 'r' in binding.get('netlist_parameter_map',{}):after['r']=float(inst['r_ohm'])
                else:
                    after={k:evaluate_expression(v) for k,v in seed.items()}
                    for k in ['l','w','nf','m']:
                        if binding.get('geometry_policy')!='target_seed' and k in before and k in binding.get('netlist_parameter_map',{}):after[k]=before[k]
                    for k,limits_range in binding.get('limits',{}).items():
                        if k in after and isinstance(limits_range,list) and len(limits_range)==2:
                            lo,hi=limits_range
                            if lo is not None:after[k]=max(after[k],lo)
                            if hi is not None:after[k]=min(after[k],hi)
                inst['parameters']=after;inst['target_model']=binding['model']
                migration.append({'instance':sub['name']+'/'+inst['name'],'from_model':inst.get('source_model'),'to_model':binding['model'],'from_parameters':before,'to_parameters':after,'qualification':'explicit target seed; only declared limits checked, model-domain/performance equivalence not established'})
                # a target device without the template's bulk pin (a two-terminal MIM: PLUS MINUS only) drops that node;
                # any other missing terminal is a wrong binding
                extra=set(inst['nodes'])-set(binding.get('terminals') or inst['nodes'])
                if extra=={'b'}:
                    migration[-1]['dropped_terminals']={'b':inst['nodes'].pop('b')}
                elif extra:
                    raise ValueError('%s/%s: target %s has no terminal for %s'%(sub['name'],inst['name'],binding['model'],sorted(extra)))
    bank_device.select(p, graphs, migration)
    splits=[]
    se_k=se_switch_factor(g,byname,par)
    for graph in graphs:
        for inst in graph['instances']:
            vals=inst['parameters'];role=inst['role']
            device_role = inst.get('binding_role') or role
            if graph is g:
                if role in ['nmos','pmos']:
                    if not inst['name'].startswith('MB'):
                        vals['l'] *= length_scale
                    vals['w']*=par['core_width_scale']
                    wmin=(p['binding'].get('roles',{}).get(device_role,{}).get('limits',{}).get('w') or [None,None])[0]
                    if wmin and vals['w']<wmin*(1-1e-12) and vals.get('nf',1)>1:
                        # below the finger-width limit: fewer fingers at the same total width
                        total=vals['w']*vals['nf'];nf=max(1,math.floor(total/wmin));vals['nf']=float(nf);vals['w']=total/nf
                    wmax=(p['binding'].get('roles',{}).get(device_role,{}).get('limits',{}).get('w') or [None,None])[1]
                    if wmax and vals['w']>wmax*(1+1e-12) and 'nf' in vals:
                        # keep the finger width legal: scale the finger count instead (same total width)
                        total=vals['w']*vals['nf'];nf=math.ceil(total/wmax);vals['nf']=float(nf);vals['w']=total/nf
                    nfmax=(p['binding'].get('roles',{}).get(device_role,{}).get('limits',{}).get('nf') or [None,None])[1]
                    if nfmax and vals.get('nf',0)>nfmax and 'm' in p['binding'].get('roles',{}).get(device_role,{}).get('netlist_parameter_map',{}):
                        # beyond the finger limit: parallel multiplier m (same total width)
                        total=vals['w']*vals['nf']*vals.get('m',1);mult=math.ceil(vals['nf']/nfmax);nf=math.ceil(vals['nf']/mult)
                        vals['m']=float(vals.get('m',1)*mult);vals['nf']=float(nf);vals['w']=total/(nf*vals['m'])
                    if not inst['name'].startswith('MB'):
                        _core_total(vals,par,p['binding'].get('roles',{}).get(device_role,{}))
                if role=='ind':vals['l']*=par['L_scale']
                if role=='res' and inst['name'].startswith('RSL'):vals['r']*=par['L_scale']*par['loss_scale']
                if role=='res' and inst['name'].startswith('RPL'):vals['r']*=par['L_scale']/par['loss_scale']
                if role=='mutual':vals['coupling']*=par['k_scale']
                # fixed top-level capacitors scale with the rest of the reactive network (shape-preserving retarget);
                # the protected 50 fF stays as it is
                if role=='cap' and 'c' in vals and abs(float(vals['c'])-50e-15)>1e-20:vals['c']*=float(par.get('fixed_cap_scale',1))
            if graph['name']=='CT_R3U_aux' and role in ('nmos','pmos') and abs(se_k-1)>1e-9 and not float(par.get('bank_switch_follow',1)):
                _scale_switch(vals,se_k,p['binding'].get('roles',{}).get(device_role,{}).get('limits',{}))
            if graph['name'].startswith('CT_R3U_') and role in ('nmos','pmos') and float(par.get('bank_switch_follow',1)):
                # the bank switch follows its capacitor: total width x the bank scale keeps
                # Ron*C (on-state Q) and Con/Coff (tuning ratio); legal fingers first, then finger width. A single-ended
                # aux bank on the tank gets se_k x the main unit's width per capacitance (same Q, se_switch_factor)
                scale=par['aux_cap_scale'] if graph['name'].endswith('_aux') else par['bank_cap_scale']
                if graph['name']=='CT_R3U_aux':scale*=se_k
                # experiment knob: switch width relative to its capacitor (Ron vs off-state C trade, default 1)
                scale*=float(par.get('bank_switch_scale',1.0))
                # aux bank only: its own switch width per capacitance (an aux bank can load the
                # differential tank with a far higher C ratio than it needs and a low on-code Q)
                if graph['name']=='CT_R3U_aux':scale*=float(par.get('aux_switch_scale',1.0))
                # PDK bank tuning (binding.bank_tuning, measured per PDK with bank-ac before the overall optimization)
                scale*=float(((p['binding'].get('bank_tuning') or {}) if isinstance(p['binding'],dict) else {}).get('switch_scale',1.0))
                if abs(scale-1)>1e-12:
                    _scale_switch(vals,scale,p['binding'].get('roles',{}).get(device_role,{}).get('limits',{}))
            rs=float(par.get('bank_bias_r_scale',1.0))*float(((p['binding'].get('bank_tuning') or {}) if isinstance(p['binding'],dict) else {}).get('bias_r_scale',1.0))
            if graph['name'].startswith('CT_R3U_') and role=='res' and abs(rs-1)>1e-12:
                # bank bias resistors (off-state Q, bank pre-tune bankpre.search_r): ideal R scales r, a poly resistor
                # its length, then its width (bias_resistor_geometry)
                if 'r' in vals:vals['r']*=rs
                elif 'l' in vals:bias_resistor_geometry(vals,rs,p['binding'].get('roles',{}).get(_module_role(inst,role),{}))
            if graph['name'].startswith('CT_R3U_') and role=='cap':
                scale=par['aux_cap_scale'] if graph['name'].endswith('_aux') else par['bank_cap_scale']
                if 'l' in vals and 'w' in vals:
                    n=_series_count(vals,scale,p['binding'],role=_module_role(inst,'cap'))
                    if n>1:splits.append((graph,inst,n))
                    vals['l']*=math.sqrt(n*scale);vals['w']*=math.sqrt(n*scale)
                elif 'l' in vals:
                    # finger-length capacitor (native finger MOM): C ~ l, the same series stack below the length floor
                    n=_series_count(vals,scale,p['binding'],linear=True,role=_module_role(inst,'cap'))
                    if n>1:splits.append((graph,inst,n))
                    vals['l']*=n*scale
                elif 'c' in vals:
                    vals['c'] *= scale
                elif scale!=1:raise ValueError('Target capacitor has no supported geometric scale; use a validated explicit override')
    for graph,inst,n in splits:
        # a bank unit capacitor below the PDK model domain: n equal legal capacitors in series (each n x the target
        # capacitance), so the unit keeps shrinking instead of stopping at the minimum geometry.
        # The internal nodes carry the bottom-plate parasitics of the real series stack.
        last=inst['nodes']['n'];prev=inst['name']+'_s1';inst['nodes']=dict(inst['nodes'],n=prev)
        for k in range(2,n+1):
            nxt=last if k==n else inst['name']+'_s%d'%k
            extra=copy.deepcopy(inst);extra['name']=inst['name']+'_S%d'%k;extra['nodes']=dict(inst['nodes'],p=prev,n=nxt)
            extra['position']=[inst.get('position',[0,0])[0],inst.get('position',[0,0])[1]+2*k]
            graph['instances'].append(extra);prev=nxt
        graph.setdefault('notes',[]).append('%s split into %d series capacitors (unit below the model domain)'%(inst['name'],n)) if isinstance(graph.get('notes',[]),list) else None
    top_instances = {inst['name']: inst for inst in g['instances']}
    for key, names in (electrical_section(v).get('winding_scales') or {}).items():
        factor = evaluate_expression(par.get(key, 1.0))
        if not math.isfinite(factor) or factor <= 0:
            raise ValueError(key + ' must be positive and finite')
        for name in names:
            inst = top_instances.get(name)
            # inductors and their loss resistors (Q kept), or mutual couplings (a coupling group, e.g. Lim drain-gate k)
            field = {'ind': 'l', 'res': 'r', 'mutual': 'coupling'}.get((inst or {}).get('role'))
            if field is None or field not in inst['parameters']:
                raise ValueError('invalid winding scale target ' + name)
            inst['parameters'][field] *= factor
    _check_magnetics(g['instances'])
    # structures retuned with a Passive_TOP n-port may change top-level fixed capacitors (structure pack flags
    # flags.passive_nport_tuned_c0: the variants that retune top C0; flags.passive_nport_tuned_caps: variant -> the
    # further top-level fixed capacitors retuned with it: murphy cmos CFP, du autotracking C0B). A mirrored C0B is
    # retuned together with C0 and must keep the same target.
    retune = (p.get('simulation', {}).get('passive_nport')
              and p['variant'] in _packs.setting(p['family'], 'flags', 'passive_nport_tuned_c0', ()))
    tuned_names = {'C0'} | set((_packs.setting(p['family'], 'flags', 'passive_nport_tuned_caps', {}) or {})
                               .get(p['variant'], ())) if retune else set()
    paired = 'C0B' in tuned_names and 'C0' in top_instances and 'C0B' in top_instances
    for raw_path,over in p.get('overrides',{}).items():
        path = raw_path
        if naming.version(p) == 'v2' and '/' in str(path):
            source = path.split('/', 1)[0]
            if source not in byname:
                from .schematic import override_path
                path = override_path(path, g)
                if raw_path != path:
                    g['provenance'].setdefault('override_aliases', {})[raw_path] = path
        if '/' not in str(path):raise ValueError('override key must be "<subcircuit>/<instance>", got %r; subcircuits: %s'%(path,', '.join(sorted(byname))))
        sub,instname=path.split('/',1)
        if sub not in byname:raise ValueError('override %r: unknown subcircuit %r; known: %s'%(path,sub,', '.join(sorted(byname))))
        graph=byname[sub];inst=next((x for x in graph['instances'] if x['name']==instname),None)
        if inst is None:raise ValueError('override %r: unknown instance %r in %s; known: %s'%(path,instname,sub,', '.join(x['name'] for x in graph['instances'])))
        if not isinstance(over,dict):raise ValueError('override %r must map parameter names to values'%path)
        tuned_c0 = graph is g and instname in tuned_names
        if tuned_c0 and 'c' in over:
            value = evaluate_expression(over['c'])
            if not math.isfinite(value) or value <= 0:
                raise ValueError('%s must be positive and finite' % ('C0 and C0B' if paired else instname))
        if (inst.get('ideal') and inst['role']=='cap' and inst['parameters'].get('c')==50e-15
                and 'c' in over and evaluate_expression(over['c'])!=50e-15 and not tuned_c0):
            raise ValueError('Protected fixed 50fF must remain unchanged')
        inst['parameters'].update({k:evaluate_expression(val) for k,val in over.items()})
    if retune and paired and top_instances['C0']['parameters']['c'] != top_instances['C0B']['parameters']['c']:
        raise ValueError('Nport retuning requires equal C0 and C0B targets')
    resistors.resolve_values(g,p['binding'])
    from .fabrication import effective_kinds,capacitor_unit,rules as _fab_rules,mom_banks,unify_mim_devices
    wants_mom = effective_kinds(p,p['binding'])['array'] == 'mom'
    fabrication = _fab_rules(p['binding']) or {}
    if not wants_mom and fabrication.get('fixed_cap'):
        units = [sub for sub in graphs if sub['name'].startswith('CT_R3U_')]
        unify_mim_devices(g,fabrication['fixed_cap'],subcircuits=units)
    styles=bank_styles(p)
    # optional strip aspect limit (default none: one strip per side up to the l domain, then m)
    # MIM strip aspect limit of bank_style scaled (default STRIP_ASPECT_MAX = None; a number splits a longer strip into m equal
    # strips for Q; explicit null = one strip up to the l domain)
    bs=p.get('bank_scaled') or {}
    aspect=bs.get('strip_aspect_max',STRIP_ASPECT_MAX) if isinstance(bs,dict) else STRIP_ASPECT_MAX
    if aspect is not None and not float(aspect)>=1:raise ValueError('bank_scaled.strip_aspect_max must be >= 1')
    scaling = array_scaling.options(p)
    sw_unit = switch_unit(p)
    g['bank_style']=_scaled_banks(g,byname,graphs,styles,p['binding'],aspect,sw_unit,scaling)
    # capacitor kind (docs/SCHEMATIC.md "Capacitor kind"): bank MIMs -> PDK MOM of the same modelled capacitance
    if wants_mom and fabrication:
        cells={reg:(rec if rec.get('cells') else {'style':rec['style'],'cells':['CT_R3U_'+reg] if 'CT_R3U_'+reg in byname else []}) for reg,rec in g['bank_style'].items()}
        explicit_caps = {reg for reg in styles if getattr(scaling.get(array_scaling.module_for(reg), {}).get('cap'), 'param', None)}
        # layout-support key (docs/SCHEMATIC.md "Layout-support project keys"): absent = unchanged design
        aux_unit=capacitor_unit({'capacitor_unit':p.get('aux_capacitor_unit')})
        if aux_unit and not cells.get('aux',{}).get('cells'):
            raise ValueError('aux_capacitor_unit requires an auxiliary bank')
        rec={};mom_banks(g,cells,p['binding'],styles,rec,unit=capacitor_unit(p),explicit_caps=explicit_caps,aux_unit=aux_unit);g['bank_caps']=rec['bank_caps']
    elif capacitor_unit(p) is not None or p.get('aux_capacitor_unit'):
        raise ValueError('capacitor_unit sets the MOM bank unit: it needs capacitor.array = mom (and a binding with fabrication.mom)')
    tail_scaling = scaling.pop('tail_array', {})
    array_scaling.apply(g,p['binding'],scaling,sw_unit)
    ideal_passive.apply(g,p)
    _bank_switch_and_supply(p,g,graphs,par,migration)
    if naming.version(p) == 'v2':
        g['naming'] = 'v2'
        g['aliases'] = naming.rename_graph(g, p['family'], p['variant'])
    # Active_TOP / Passive_TOP hierarchy (docs/NAMING.md): recorded only for split, so flat designs keep their graph_hash
    hv = p.get('hierarchy', 'flat')
    if hv not in ('flat', 'split'):
        raise ValueError('hierarchy must be flat or split, got %r' % (hv,))
    if hv == 'split':
        if naming.version(p) != 'v2':
            raise ValueError('hierarchy split needs naming v2')
        g['hierarchy'] = 'split'
    # switched tail-resistor array of a self-biased core (tailres.py; absent option = the old circuit and graph_hash)
    from . import tailres
    tailres.apply(g,p,par,naming.bit_name,tail_scaling)
    if p.get('logic_sizes'):
        from . import logic
        logic.apply(g,p['binding'],p)
    # fixed CDF parameters per module / device (device_params.py; Design tab device settings): every bit gets them,
    # the per-bit scaling parameters stay the scaling's. Absent key = unchanged graph.
    if p.get('device_parameters'):
        from . import device_params
        device_params.apply(g,p['binding'],p)
    g['migration']=migration
    # manufacturable devices (fabrication.py): ideal fixed caps -> PDK MIM, optional DECAP module, PDK grid snap;
    # one set of numbers for the Spectre netlist, the native schematic / CDL and the layout (docs/SCHEMATIC.md)
    from .fabrication import apply as _fabricate
    module_switch.remove(g,p)
    resistors.record_geometry_targets(g,p['binding'])
    g['fabrication']=_fabricate(g,p,p['binding'])
    bank_device.add_cdf_geometry(g, p['binding'])
    if p.get('cdf_parameter_overrides'):
        from .cdfprobe import apply_adopted
        apply_adopted(g, p['binding'], p['cdf_parameter_overrides'])
    pdkparams.snap_fins(g, p['binding'])
    # terminals a device has and the template does not wire: a 3-terminal passive's substrate on its cell's ground,
    # confirmed extra MOS terminals (modules.tie_terminals); nothing for 2-terminal passives and 4-terminal MOS
    _modules.tie_terminals(g,p['binding'])
    drop_unused_ports(g)
    g['parameters']=copy.deepcopy(par);g['binding_identity']=binding_identity(p['binding'],g);g['notes']+=['Reference dimensions are a seed; any migration/scaling invalidates prior performance and LUT qualification.']
    return g,p

def pdk_fixed(row):
    """An adopted PDK value of a non-scaling parameter (cdfprobe.pdk_adoptions ``scaling`` False, or the reason text
    of a record written before the flag): adopted silently, reported as a note."""
    if 'scaling' in row:return row['scaling'] is False
    return str(row.get('reason','')).startswith('not a scaling parameter')

def validate_graph(graph,binding):
    errors=[];warnings=[];notes=[];children=graph.get('subcircuits',[]);names={x['name']:x for x in children+[graph]}
    if binding.get('unresolved'):errors.append('Unresolved device binding: '+json.dumps(binding['unresolved'],ensure_ascii=False))
    ind=binding.get('roles',{}).get('ind',{})
    if ind and (ind.get('library'),ind.get('cell'))!=('analogLib','ind'):
        errors.append('Coupled primitive inductors require analogLib/ind; a PDK magnetic model needs an explicitly validated adapter')
    for sub in children+[graph]:
        seen=set();inds={x['name']:x for x in sub['instances'] if x['role']=='ind'}
        for inst in sub['instances']:
            role=inst['role'];p=inst['parameters'];label=sub['name']+'/'+inst['name']
            if inst['name'] in seen:errors.append(label+': duplicate instance')
            seen.add(inst['name'])
            if role=='subckt':
                if inst['master'] not in names:errors.append(label+': missing master')
                elif set(inst['nodes'])!={x['name'] for x in names[inst['master']]['ports']}:errors.append(label+': hierarchy terminal mismatch')
            elif role=='mutual':
                if abs(float(p['coupling']))>=1:errors.append(label+': abs(k) must be <1')
                if p['ind1'] not in inds or p['ind2'] not in inds:errors.append(label+': coupling references missing inductors')
            elif not inst.get('ideal'):
                key=inst.get('binding_role') or role
                b=binding.get('roles',{}).get(key)
                if not b or not b.get('model'):errors.append(label+': missing model binding for '+key);continue
                limits=b.get('limits',binding.get('limits',{}).get(role,{}))
                if b.get('model')!=inst.get('source_model'):
                    warnings.append(label+': migrated model; use target defaults and recharacterize')
                for key,limits_range in limits.items():
                    if key not in p or not isinstance(limits_range,(tuple,list)) or len(limits_range)!=2:continue
                    val=float(p[key]);lo,hi=limits_range
                    if (lo is not None and val<lo*(1-1e-12)) or (hi is not None and val>hi*(1+1e-12)):errors.append(label+': '+key+' outside declared model domain')
                if 'nf' in p and (p['nf']<1 or p['nf']!=int(p['nf'])):errors.append(label+': nf must be positive integer')
            for key in ['c','r','l','w','m']:
                if key in p and isinstance(p[key],(float,int)) and p[key]<=0:errors.append(label+': '+key+' must be positive')
        if len(inds)>1:
            import numpy as np
            order=list(inds);mat=np.eye(len(order))
            for inst in sub['instances']:
                if inst['role']=='mutual':
                    p=inst['parameters']
                    if p['ind1'] not in inds or p['ind2'] not in inds:continue
                    a,b=order.index(p['ind1']),order.index(p['ind2']);mat[a,b]=mat[b,a]=p['coupling']
            if np.linalg.eigvalsh(mat).min()<-1e-10:errors.append(sub['name']+': nonphysical mutual-inductance matrix')
    # array bits the PDK limits allow only approximately (array_scaling: closest legal split, never a failure)
    for sub in children+[graph]:
        for inst in sub['instances']:
            rec=(inst.get('provenance') or {}).get('array_sizing') or {}
            if rec.get('warning'):warnings.append(rec['warning'])
            fin=(inst.get('provenance') or {}).get('fin')
            if fin:
                warnings.append('%s/%s: finger width %s is not available in this PDK; %d fins (%s) are used - set the fingers for the total width'%(
                    sub['name'],inst['name'],si_text(fin['requested_w']),fin['fins'],si_text(fin['w'])))
            for row in (inst.get('provenance') or {}).get('pdk_adopted') or ():
                # a value the PDK fixes (not a scaling parameter) is adopted silently: a note, not a warning
                (notes if pdk_fixed(row) else warnings).append('%s/%s: PDK value %s=%s adopted (requested %s)%s'%(
                    sub['name'],inst['name'],row['cdf'],row['actual'],row['requested'],
                    ' - '+row['reason'] if row.get('reason') else ''))
    resistors_checked=resistors.audit(graph,binding)
    errors.extend(row['path']+': '+error for row in resistors_checked for error in row['errors'])
    out={'valid':not errors,'errors':errors,'warnings':warnings,'resistors':resistors_checked,
         'scope':'graph/declared parameter domains, not startup/noise/PVT qualification'}
    if notes:out['notes']=notes
    return out

def emit_circuit(graph,binding):
    graphs=graph.get('subcircuits',[])+[graph];byname={g['name']:g for g in graphs};lines=[]
    primitive={'res':'resistor','cap':'capacitor','ind':'inductor','mutual':'mutual_inductor','vsource':'vsource','isource':'isource'}
    for text in graph.get('model_texts') or ():
        # per-magnet pre-simulation models (passive_model.attach): fmp quick / segmented-leg subckts
        lines.append(text);lines.append('')
    for g in graphs:
        lines.append('subckt '+g['name']+' '+' '.join(p['name'] for p in g['ports']))
        for inst in g['instances']:
            role=inst['role'];p=inst['parameters'];nodes=inst['nodes']
            if role == 'model':
                lines.append(inst['name'] + ' (' + ' '.join(nodes) + ') ' + inst['master'])
                continue
            if role == 'nport':
                lines.append(inst['name'] + ' (' + ' '.join(nodes) +
                             ') nport file="' + p['file'] + '" interp=linear causality=fmax' +
                             (' thermalnoise=' + p['thermalnoise'] if p.get('thermalnoise') else ''))
                continue
            if role=='subckt':
                model=inst['master'];order=[x['name'] for x in byname[model]['ports']];outparams=p
            elif inst.get('ideal') or role in ['vsource','isource']:
                model=primitive[role];order=['p','n'] if role!='mutual' else [];outparams=p
            else:
                b=binding['roles'][inst.get('binding_role') or role];model=inst.get('model_override') or b['model'];order=b.get('netlist_terminal_order',list(nodes))
                mapping=b.get('netlist_parameter_map',b.get('parameter_map',{}));outparams=copy.deepcopy(b.get('netlist_defaults',b.get('defaults',{})))
                # Geometry of a different capacitor/resistor model must use its characterized target seed.
                transfer=pdkparams.netlist_values(b,bank_device.netlist_parameters(inst,b))  # FinFET fin rule, derived totals
                for key,val in transfer.items():
                    if key in mapping:outparams[mapping[key]]=val
                    elif key in b.get('passthrough_parameters',[]):outparams[key]=val
                if inst.get('cdf_fixed'):
                    from .device_params import netlist_fixed
                    for key,val in netlist_fixed(inst,b).items():outparams.setdefault(key,val)
                if model==inst.get('source_model') and b.get('geometry_policy')!='target_seed':
                    for key in ['sigma','mismatchflag','mimflag','mf']:
                        if key in p:outparams[mapping.get(key,key)]=p[key]
            ns=' ('+' '.join(nodes[x] for x in order)+')' if order else ''
            lines.append(inst['name']+ns+' '+model+' '+ ' '.join(k+'='+format_number(v) for k,v in outparams.items()))
        lines.append('ends '+g['name']);lines.append('')
    return '\n'.join(lines)

def _oppoint(inst,binding):
    role=((binding or {}).get('roles') or {}).get(inst.get('binding_role') or inst['role']) if isinstance(binding,dict) else None
    dev=(role or {}).get('oppoint_device')
    if dev is False:return None
    return 'DUT.'+inst['name']+('.'+dev if dev else '')+':oppoint'

def emit_tb(graph,project):
    p=project['parameters'];vdd=float(p['vdd']);vdc=float(p['vdc']);settings=project.get('simulation',{})
    save_startup=settings.get('save_startup_waveform',False)
    if type(save_startup) is not bool:raise ValueError('simulation.save_startup_waveform must be a boolean')
    saveinit='yes' if save_startup else 'no'
    lines=['simulator lang=spectre','global 0','include "models.scs"','include "circuit.scs"','parameters VDD='+format_number(vdd)+' VDC='+format_number(vdc),
           'VDD_SRC (VDD 0) vsource dc=VDD']
    saved=['OUTP','OUTN','VDD_SRC:p'];pinmap={'VSS':'0'};level='VDD'
    if any(x['name']=='VDC' for x in graph['ports']):
        # the bias source only for a structure with a VDC pin (drop_unused_ports)
        lines.append('VBIAS_SRC (VDC 0) vsource dc=VDC');saved.append('VBIAS_SRC:p')
    if any(x['name']=='VDDB' for x in graph['ports']):
        # separate bank logic supply (bank_logic_vdd): drivers and register bits at VDDB
        lines+=['parameters VDDB='+format_number(float(p['vdd_bank'])),'VDDB_SRC (VDDB 0) vsource dc=VDDB'];saved.append('VDDB_SRC:p');level='VDDB'
    for reg,conf in project['registers'].items():
        pname=reg.upper()+'_CODE';lines.append('parameters '+pname+'='+str(int(conf['value'])))
        for bit in range(int(conf['bits'])):
            node=naming.bit_name(reg,bit,graph);inst='V_'+reg+'_'+str(bit)
            lines.append(inst+' ('+node+' 0) vsource dc='+level+'*(floor('+pname+'/'+str(2**bit)+')-2*floor('+pname+'/'+str(2**(bit+1))+'))')
            saved.extend([node,inst+':p'])
    from .tailres import tb_lines
    tail_lines,tail_saved=tb_lines(graph,level)
    lines+=tail_lines;saved+=tail_saved
    lines.append('DUT ('+' '.join(pinmap.get(x['name'],x['name']) for x in graph['ports'])+') '+graph['name'])
    temp=p.get('temp_c',27);harms=int(settings.get('harmonics',15));tstab=settings.get('tstab_ns',60);guess=p['frequency_guess_ghz']
    oversample=settings.get('oversample',1)
    if type(oversample) is not int or oversample<1:raise ValueError('simulation.oversample must be a positive integer')
    # time samples of the HB per harmonic (Spectre default 1, not written): 2 keeps a low harmonic count free of aliasing
    sampling=' oversample=['+str(oversample)+']' if oversample>1 else ''
    lines.append('opts options temp='+str(temp)+' tnom=27 reltol='+str(settings.get('reltol',1e-4))+' save=selected')
    reference=get_variant(project['family'],project['variant'])
    from .catalog import electrical
    try:odc=electrical(project['family'],project.get('variant'))['output_dc']
    except (ValueError,KeyError,OSError):odc='vdd'
    cm={'vdc':vdc,'half_vdd':vdd*.5}.get(odc,vdd)     # DC level of the outputs (electrical.output_dc)
    # start-up kick in the oscillating mode, centred on each node's DC bias. Fixed template
    # numbers are not used: the bias moves during sizing (Guo gate = vdc), and a multi-core must be kicked in its
    # oscillating mode (Du: N2 with OUTP, N1 with OUTN), otherwise the DC-consistent IC excites only a decaying mode.
    rule=ic_rule(project['family'],project.get('variant'),naming.version(graph))
    if rule:
        ref={'cm':cm,'vdd':vdd,'vdc':vdc}
        lines.append('ic '+' '.join(node+'='+format_number(ref[base]+sign*.0005) for node,(base,sign) in rule.items()))
    else:
        initial=settings.get('initial_conditions',{})
        if initial:
            # template ICs are absolute voltages at the template VDD: they follow a changed supply (base candidates
            # lower VDD for a self-biased core)
            try:tv=float(get_variant(project['family'],project.get('variant'))['defaults']['parameters'].get('vdd',vdd))
            except (KeyError,ValueError,TypeError):tv=vdd
            k_ic=vdd/tv if tv>0 else 1.0
            lines.append('ic '+' '.join(k.replace('I22.','DUT.')+'='+format_number(val*k_ic) for k,val in initial.items()))
        else:lines.append('ic OUTP='+format_number(cm+.0005)+' OUTN='+format_number(cm-.0005))
    # operating points of the top-level devices only (core pair, bias), not a dump of every bank switch and inverter
    # a PDK MOS that is a subckt wrapper (the device is its inner instance, e.g. 'main') states the inner path in
    # its binding role (oppoint_device); false = no operating-point save (Spectre ignores DUT.X:oppoint of a subckt)
    saved.extend(o for o in (_oppoint(x,project.get('binding')) for x in graph['instances'] if x['role'] in ('nmos','pmos')) if o)
    hb_lines=['dcOp dc',
        'hb (OUTP OUTN) hb oscic='+str(settings.get('oscic','lin'))+' tstab='+str(tstab)+'n saveinit='+saveinit+' autosteady=yes fundfreqs=['+str(guess)+'G] maxharms=['+str(harms)+']'+sampling+' errpreset=conservative oscmethod=onetier restart=yes annotate=status tstabmethod=gear2only',
        'hbnoise (OUTP OUTN) hbnoise sweeptype=relative relharmvec=[1] start=10k stop=10M dec=1 maxsideband='+str(harms)+' noiseout=[pm] annotate=status',
        'save '+' '.join(saved)]
    if settings.get('noise') is False:
        # sizing iterations: HB only (f, P, swing); PN is simulated only on the evaluated codes
        hb_lines=[x for x in hb_lines if not x.startswith('hbnoise ')]
    lines.extend(hb_lines)
    return '\n'.join(lines)+'\n'

def _passive_selection(project):
    """passive_selection record of a project with ``magnetics`` (None without): checked against the Flux registry when
    Flux is found (fluxlink), else structurally only (recorded as ``flux: null``)."""
    if not project.get('magnetics'):
        return None
    from . import fluxlink, passive_select
    try:
        lib = passive_select.library_for(project)
    except (fluxlink.FluxUnavailable, OSError):
        lib = None
    rec = passive_select.record(project, lib)
    if rec is not None and lib is None:
        rec['flux'] = None
    return rec

def generate(project,output_dir):
    """Generate one immutable design directory atomically (all checks first, then a single rename)."""
    import os,shutil,uuid
    dest=Path(output_dir).expanduser().resolve()
    if dest.exists() and (not dest.is_dir() or any(dest.iterdir())):raise FileExistsError('Output must be a new or empty directory: '+str(dest))
    graph,project=make_graph(project);binding=project['binding']
    selection=_passive_selection(project)
    # binding capabilities this design needs (docs/NEW_PDK.md): refuse with the validator's text instead of failing
    # deep inside (roles of the realized devices, their netlist maps, model files and sections)
    from . import pdkreg
    pdkreg.require(binding,['netlist'],used_roles=pdkreg.used_roles(graph),what='generation of %s/%s'%(project['family'],project['variant']))
    validation=validate_graph(graph,binding)
    if not validation['valid']:raise ValueError('Design validation failed: '+'; '.join(validation['errors']))
    includes=[]
    for item in binding.get('model_includes',[]):
        path=str(resolve_path(item['path']))
        if '"' in path or '\n' in path:raise ValueError('Invalid model filename')
        if not Path(path).is_file():raise FileNotFoundError('Model file in binding does not exist: '+path)
        includes.append('include "'+path+'"'+(' section='+item['section'] if item.get('section') else ''))
    if not includes:raise ValueError('No explicit model includes in binding')
    passive = project.get('simulation', {}).get('passive_nport')
    simulated_graph, passive_identity = graph, None
    if passive is not None:
        if project.get('simulation', {}).get('passive_model'):
            from .passive_model import attach as validate_models
            validate_models(graph, project)
        from .nport_presim import attach
        simulated_graph, passive_identity = attach(graph, passive)
    # per-magnet electrical models (docs/PASSIVE.md "Electrical model"); every magnet ideal = exactly as before
    from .passive_model import attach as attach_models
    simulated_graph, model_identity = attach_models(simulated_graph, project)
    circuit=emit_circuit(simulated_graph,binding);tb=emit_tb(graph,project)
    if passive_identity or (model_identity and any(m['kind'] == 'em' for m in model_identity['magnets'].values())):
        tb = tb.replace('opts options ', 'opts options nportirfiledir="." '
                        'nportbbsfittedfiledir="." nportcompressfiledir="." ', 1)
    model_files={path:sha256(path) for path in sorted({str(Path(x['path']).resolve()) for x in binding['model_includes']})}
    # transitive include closure of the listed file+sections (files they include are model content too)
    from .modeldeps import closure as _closure
    model_closure=_closure(binding)
    dest.parent.mkdir(parents=True,exist_ok=True)
    tmp=dest.parent/('.gen-'+dest.name+'-'+uuid.uuid4().hex[:8])
    tmp.mkdir()
    try:
        write_json(tmp/'project.json',project);write_json(tmp/'graph.json',graph);write_json(tmp/'binding.json',binding);write_json(tmp/'registers.json',graph['registers']);write_json(tmp/'validation.json',validation);write_json(tmp/'migration.json',graph.get('migration',[]))
        from .schematic import package_variant, load_spec
        packaged, spec = package_variant(graph, load_spec(project['family'], project['variant'], graph))
        from .names_table import build_names, receipt_aliases
        names = build_names(graph, packaged, spec, binding, project['family'], project['variant'])
        aliases = receipt_aliases(graph, spec)
        write_json(tmp/'names.json', names)
        write_json(tmp/'fabrication.json', dict(graph.get('fabrication',{}), naming=naming.version(graph), aliases=aliases))
        (tmp/'circuit.scs').write_text(circuit)
        (tmp/'tb.scs').write_text(tb)
        (tmp/'models.scs').write_text('\n'.join(includes)+'\n')
        # packaged graph file for the external layout tool (docs/INTERFACE_V1.md "Packaged graph"); optional, so a
        # packaging problem is recorded in the manifest instead of refusing the design
        try:
            from .packaged_file import build as packaged_doc, FILENAME as packaged_name
            write_json(tmp/packaged_name, packaged_doc(graph, binding, project, graph_hash=electrical_hash(graph)))
            packaged_state = packaged_name
        except Exception as exc:  # noqa: BLE001
            packaged_state = {'error': '%s: %s' % (type(exc).__name__, exc)}
        (tmp/'README.md').write_text('# '+project['family']+' / '+project['variant']+'\n\nGenerated from one shared graph. main and aux are independent static bit inputs; bank switches/inverters are PDK devices. No auxiliary register exists for fixed/auto-tracking families.\n\nModel includes and transistor geometry are seed values; native binding and current-condition AC/HB/noise verification are separate. Fixed capacitors keep their target value; with a PDK binding that declares fabrication rules they are PDK MIM devices and every geometry is on the PDK grid (fabrication.json). TB bias source is explicit and power must include VDD, bias and active control sources. A changed bit width invalidates historical LUT/performance.\n\nUse the Studio `simulate` command for isolated execution; never overwrite this evidence directory.\n')
        files={f.name:sha256(f) for f in tmp.iterdir() if f.is_file()}
        physical = physical_hash(project, graph, binding, files['circuit.scs'], model_files, passive_identity, closure=model_closure,
                                 passive_model=model_identity)
        manifest={'schema':'vco.generated.v1','graph_hash':electrical_hash(graph),'physical_identity':physical,'model_files':model_files,'binding_hash':_binding_hash(binding,model_files,model_closure),'model_identity':_model_identity(binding,model_files),'model_closure':model_closure,'family':project['family'],'variant':project['variant'],'output_dir':str(dest),'files':files,'qualification':'generated_not_simulation_qualified','provenance':graph['provenance']}
        manifest.update(naming=naming.version(graph), aliases=aliases, names='names.json', names_sha256=files['names.json'])
        manifest['packaged'] = packaged_state
        if passive_identity:
            manifest['passive_nport'] = passive_identity
        if model_identity:
            manifest['passive_model'] = model_identity
        if passive_identity or model_identity:
            # the same circuit with ideal magnets: a post-layout netlist exported before the EM run states this one
            ideal = hashlib.sha256(emit_circuit(graph, binding).encode()).hexdigest()
            manifest['ideal_magnet_identity'] = physical_hash(project, graph, binding, ideal, model_files, closure=model_closure)
        pre_layout = prelayout.record(project, binding)
        if pre_layout is not None:
            manifest[prelayout.KEY] = pre_layout
        if selection is not None:
            # magnetic structure selection (docs/PASSIVE.md): recorded with its own digest, never in graph_hash /
            # physical_identity (the ideal L / k come from the graph)
            manifest['passive_selection'] = selection
        write_json(tmp/'manifest.json',manifest)
        if dest.exists():dest.rmdir()
        os.rename(tmp,dest)
    except BaseException:
        shutil.rmtree(tmp,ignore_errors=True);raise
    return manifest
