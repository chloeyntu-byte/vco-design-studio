"""Bounded, actual multi-code HB/PN and optional real-bank AC evaluation: the evaluator of the external circuit optimizer
(`launch optimize --codes`) and `launch representative`. The codes are points of the OSC_PN test on the candidate directory
(measure.osc.run_states), one solver process at a time; the caller holds the simulation lock, so none is taken here."""
import copy
from pathlib import Path
from ..kernel.common import read_json, write_json

def evaluate(project,candidate_dir,code_map,bank_ac_options=None,cancel_event=None,log=None):
    from ..kernel.generator import generate,set_codes
    from ..kernel.simulator import score
    from ..measure import osc as MO
    from ..measure.characterize import bank_ac
    if not code_map:raise ValueError('Explicit nonempty representative control map required')
    for codes in code_map:
        if set(codes)!=set(project['registers']):raise ValueError('Every representative point must specify all physical controls')
    dests=[]
    for i,codes in enumerate(code_map):
        p=copy.deepcopy(project);set_codes(p,codes)
        dest=Path(candidate_dir)/'representative'/('point_%03d'%i)
        generate(p,dest);dests.append(dest)
    measured,_=MO.run_states(candidate_dir,dests,lock=False,parallel=1,cancel_event=cancel_event,log=log,
                             timeout_s=(project.get('simulation') or {}).get('timeout_s',180))
    if cancel_event and cancel_event.is_set():raise InterruptedError('Representative evaluation cancelled')
    # power spec at the band-center point of the map (docs/RULES.md Power), per point only with power_scope every_code
    every=(project.get('spec') or {}).get('power_scope')=='every_code'
    observations=[score(project,r,every,scope='one control state of the candidate') for r in measured]
    results=[str(Path(r['path'])/'result.json') for r in measured]
    ac=None
    if bank_ac_options:
        # Caller supplies physical bias and frequency assumptions; do not invent them.
        ac=bank_ac(candidate_dir,Path(candidate_dir)/'representative_bank_ac',cancel_event=cancel_event,log=log,**bank_ac_options)
    spec=project.get('spec') or {}
    if spec.get('power_max_mw') is not None and spec.get('power_scope')!='every_code':   # no band: center_point uses the measured band center
        from .flow import center_point
        done=[o for o in observations if o['status']=='completed']
        c=center_point(done,spec,lambda o:o['evidence']['metrics'])
        if c is not None and c['evidence']['metrics']['power_mw']>spec['power_max_mw']:
            c['violations']=c.get('violations',[])+['power_center'];c['feasible']=False;c['total_violation']+=1
    failed=any(o['status']!='completed' for o in observations)
    violations=[{'controls':codes,'violations':o.get('violations',[]),'status':o['status']} for codes,o in zip(code_map,observations) if not o['feasible']]
    objectives=[max(o['objectives'][j] for o in observations) for j in range(2)]
    total=sum(o['total_violation'] for o in observations)
    out={'status':'failed' if failed else 'completed','feasible':not violations,'total_violation':total,
         'merit':sum(objectives)/2+1000*total,'objectives':objectives,'violations':violations,
         'evidence':{'result_paths':results,'bank_ac':ac,'controls':code_map},'scope':'worst representative-code FoM; explicit sparse map, not full-band coverage'}
    write_json(Path(candidate_dir)/'representative-evaluation.json',out);return out

def run(generated_dir,output_dir,code_map,bank_ac_options=None):
    from ..kernel.generator import generate
    p=read_json(Path(generated_dir)/'project.json');generate(p,output_dir)
    return evaluate(p,output_dir,code_map,bank_ac_options)

def optimizer_evaluator(code_map,bank_ac_options=None):
    return lambda project,directory:evaluate(project,directory,code_map,bank_ac_options)
