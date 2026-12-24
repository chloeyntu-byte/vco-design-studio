"""Real switched-bank AC matrices handed to the installed Cap Array Lab engine."""
from pathlib import Path
import shutil
from ..kernel.common import read_json, write_json, sha256, format_number
from ..kernel.simulator import psf_values

def bank_ac(generated_dir,output_dir,bank='main',codes=None,frequencies_hz=None,vcm=None,tank_inductance_h=None,timeout_s=180,cancel_event=None,log=None,lock_command=None):
    source=Path(generated_dir).resolve();p=read_json(source/'project.json');g=read_json(source/'graph.json');manifest=read_json(source/'manifest.json')
    from ..kernel.simulator import edited_inputs
    edited=edited_inputs(source,manifest)       # hand-edited inputs: measured with a warning (recorded)
    if edited and log:log('WARNING generated input changed after manifest: '+', '.join(edited))
    for name,expected in manifest.get('model_files',{}).items():
        if sha256(name)!=expected:raise ValueError('PDK model changed after generation: '+name)
    from ..kernel.modeldeps import changed as _closure_changed
    moved=_closure_changed(manifest.get('model_closure'),p.get('binding'))
    if moved:raise ValueError('PDK model include changed after generation: '+', '.join(moved))
    # The fixture measures the standalone two-terminal bank, before its terminals are broken out to individual
    # Passive_TOP contacts (passive_nport designs).
    circuit = (source / 'circuit.scs').read_text()
    if manifest.get('passive_nport'):
        from ..kernel.generator import emit_circuit
        circuit = emit_circuit(g, p['binding'])
    if bank not in p['registers']:raise ValueError('No such physical bank '+bank)
    conf=p['registers'][bank];bits=int(conf['bits']);codes=codes if codes is not None else [0,2**bits-1]
    if not codes or any(int(c)!=c or not 0<=c<2**bits for c in codes):raise ValueError('Invalid bank codes')
    f=frequencies_hz or [x*1e9 for x in [5,10,15,20,25]]
    if len(f)<2 or any(v<=0 for v in f) or sorted(set(f))!=list(f):raise ValueError('At least two increasing unique positive frequencies required')
    vdd=p['parameters']['vdd'];vcm=float(vcm if vcm is not None else vdd/2)
    vlog=float(p['parameters'].get('vdd_bank') or vdd)   # bank drivers and bits at the bank logic level
    from ..kernel.exttools import require
    require('bank_ac')                 # the Y matrices are evaluated by it: refuse before the solver runs
    dest=Path(output_dir).resolve();dest.mkdir(parents=True,exist_ok=False);samples=[];receipts=[]
    from ..kernel import site
    from ..kernel.runner import run_bounded, wrap_env
    solver=p.get('tools',{}).get('spectre') or site.spectre();env=p.get('tools',{}).get('native_env') or site.cadence_env()
    if not solver:raise FileNotFoundError('Spectre not found; set "spectre" in config/site.json or $VCO_SPECTRE')
    if timeout_s is None or not float(timeout_s)>0:raise ValueError('timeout must be positive')
    for code in codes:
        cols=[]
        for excite in [0,1]:
            if cancel_event and cancel_event.is_set():raise InterruptedError('Bank AC cancelled')
            run=dest/('code_%d_exc_%d'%(code,excite));run.mkdir()
            (run / 'circuit.scs').write_text(circuit)
            shutil.copy2(source / 'models.scs', run / 'models.scs')
            lines=['simulator lang=spectre','global 0','include "models.scs"','include "circuit.scs"',
                   'VDD_SRC (VDD 0) vsource dc='+str(vlog),
                   'VP (P 0) vsource dc='+str(vcm)+' mag='+str(1-excite),
                   'VN (N 0) vsource dc='+str(vcm)+' mag='+str(excite)]
            for i in range(bits):lines.append('VB%d (B%d 0) vsource dc=%s'%(i,i,vlog*((code>>i)&1)))
            lines.append('BANK (N P '+' '.join('B'+str(i) for i in range(bits-1,-1,-1))+' VDD 0) CT_R3_'+bank)
            if tank_inductance_h:
                resistance=2*3.141592653589793*max(f)*float(tank_inductance_h)/25
                lines.extend(['LTANK (P XL) inductor l='+str(tank_inductance_h),'RTANK (XL N) resistor r='+str(resistance)])
            lines.extend(['opts options temp='+str(p['parameters']['temp_c'])+' reltol=1e-5','ac ac values=['+' '.join(format_number(v) for v in f)+']','save P N VP:p VN:p','sopts options save=selected'])
            (run/'input.scs').write_text('\n'.join(lines)+'\n')
            argv=[solver,'-64','input.scs','+mt=1','-format','psfascii','-raw','psf','+log','spectre.log']
            cmd=wrap_env(argv,env,'studio-ac')
            if lock_command:cmd=list(lock_command)+list(cmd);run_timeout=timeout_s+3600   # queueing for a shared slot is not solver time
            else:run_timeout=timeout_s
            outcome=run_bounded(cmd,run,run_timeout,run/'stdout.log',cancel_event=cancel_event,poll_s=.15,solver_kind='dc_ac')
            exit_code=outcome['exit_code'];reason=outcome['stop_reason']
            receipt={'argv':argv,'source_graph_hash':manifest['graph_hash'],'code':code,'excitation':excite,'exit_code':exit_code,'elapsed_s':outcome['elapsed_s'],'stop_reason':reason,'input_sha256':sha256(run/'input.scs'),'run_dir':str(run)};write_json(run/'receipt.json',receipt);receipts.append(receipt)
            if reason or exit_code:raise RuntimeError('Bank AC failed (%s): %s'%(reason or 'exit '+str(exit_code),run))
            data=psf_values(run/'psf/ac.ac');cols.append(data)
            if log:log('Cap Lab matrix acquired code %d, excitation %d'%(code,excite))
        if len(cols[0])!=len(cols[1]):raise ValueError('AC excitation frequency identities differ')
        for a,b in zip(*cols):
            if a['freq']!=b['freq']:raise ValueError('AC matrix frequency mismatch')
            y11=-a['VP:p'];y21=-a['VN:p'];y12=-b['VP:p'];y22=-b['VN:p']
            samples.append({'point':code,'frequency_Hz':a['freq'],'Y11_G_S':y11.real,'Y11_B_S':y11.imag,'Y12_G_S':y12.real,'Y12_B_S':y12.imag,'Y21_G_S':y21.real,'Y21_B_S':y21.imag,'Y22_G_S':y22.real,'Y22_B_S':y22.imag,bank+'_code':code})
    write_json(dest/'matrix_samples.json',samples)
    provenance={'source_graph_hash':manifest['graph_hash'],'port':['OUTP','OUTN'],'kind':'native_ac','bank':bank,'vcm_v':vcm,'vdd_v':vdd,'temperature_c':p['parameters']['temp_c'],'model_hash':sha256(source/'models.scs'),'runs':receipts,'scope':'complete current PDK bank, ideal static control; '+('explicit assumed differential series-RL tank' if tank_inductance_h else 'bank only, no tank/core'),'tank_inductance_h':tank_inductance_h}
    if edited:provenance['edited_inputs']=edited
    from .bankpre import unit_summary
    provenance['bank_unit'] = unit_summary(g, p['binding'], bank)
    write_json(dest/'provenance.json',provenance)
    from .caplab_export import caplab_analyze
    result=caplab_analyze(source,samples,dest/'caplab',port=['OUTP','OUTN'],sample_provenance=provenance)
    write_json(dest/'result.json',result);return result
