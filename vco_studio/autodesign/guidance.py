"""Mechanism-specific measured comparisons attached to real flow entry points."""
from pathlib import Path
try:
    from collections.abc import Mapping
except ImportError:  # pragma: no cover
    from collections import Mapping
from .evidence import query,default_indexes
from .select import _has_aux

class _Mechanisms(Mapping):
    """{family: (variant, mechanism)} of the installed structure packs (pack.json ``guidance``), live."""
    def _data(self):
        from ..kernel import packs
        return {p.family:(p.manifest['guidance']['variant'],p.manifest['guidance']['mechanism']) for p in packs.installed('schematic') if p.manifest.get('guidance')}
    def __getitem__(self,k):return self._data()[k]
    def __iter__(self):return iter(self._data())
    def __len__(self):return len(self._data())

MECHANISMS=_Mechanisms()

def fallback_proposals(allow_aux):
    """Unmeasured discriminating alternatives when no measured evidence matches: the packs' ``guidance.fallback``
    (``when`` always / aux / no_aux) in ``rank`` order (class_b, then murphy, hegazi with aux; guo, du without)."""
    from ..kernel import packs
    rows=[]
    for p in packs.installed('schematic'):
        fb=(p.manifest.get('guidance') or {}).get('fallback')
        if fb and (fb.get('when','always')=='always' or (fb['when']=='aux')==bool(allow_aux)):
            rows.append((fb.get('rank',1000),p.family))
    return [f for _,f in sorted(rows)]

def noise_actions(project,metrics,spec,current_directory):
    paths=spec.get('evidence_indexes',default_indexes())
    if isinstance(paths,str):paths=[paths]
    resolved=[str(Path(x) if Path(x).is_absolute() else Path(current_directory)/x) for x in paths]
    p=project['parameters'];binding=project.get('binding',{});pdk=spec.get('pdk') or project.get('pdk') or (binding.get('name') if isinstance(binding,dict) else None)
    failed=[int(k) for k,v in spec.get('pn_targets_dbc_hz',{}).items() if metrics.get('pn_'+str(int(k))+'_dbc_hz',float('inf'))>v]
    comparisons={str(offset):query(resolved,pdk=pdk,frequency_hz=metrics.get('frequency_hz'),power_mw=metrics.get('power_mw'),vdd_v=p['vdd'],temp_c=p['temp_c'],main_bits=project['registers']['main']['bits'],offset=offset,frequency_tolerance=spec.get('comparison_frequency_tolerance',.03),power_tolerance=spec.get('comparison_power_tolerance',.10)) if pdk else {'status':'unknown','reason':'Explicit PDK identity required','matches':[]} for offset in failed}
    allow_aux=spec.get('allow_aux',True);measured=[]
    for comparison in comparisons.values():
        for r in comparison.get('matches',[]):
            family=r['architecture']
            if not allow_aux and _has_aux(family):continue
            if family!=project['family'] and family not in measured:measured.append(family)
    proposed=measured or fallback_proposals(allow_aux)
    candidates=[]
    for family in proposed:
        if family==project['family'] or family not in MECHANISMS:continue
        variant,mechanism=MECHANISMS[family]
        candidates.append({'family':family,'variant':variant,'mechanism':mechanism,'basis':'matched measured evidence' if measured else 'unmeasured discriminating mechanism candidate',
          'prepare_argv':['./launch','project',family,'--variant',variant,'--binding','<same-binding.json>','--output','<new-project.json>'],
          'evaluate_argv':['./launch','representative','<new-generated>','--codes','<explicit-controls.json>','--output','<new-evaluation>']})
    if not candidates:
        # no other installed family to compare with: the other variants of this family (e.g. bias variants of one
        # core) on the same control map
        from ..kernel.catalog import available_variants
        for family,variant in sorted(available_variants(allow_aux)):
            if family!=project['family'] or variant==project.get('variant'):continue
            candidates.append({'family':family,'variant':variant,
              'mechanism':'Compare the bias variants of the same core at matched frequency, power and tuning controls.',
              'basis':'unmeasured discriminating mechanism candidate',
              'prepare_argv':['./launch','project',family,'--variant',variant,'--binding','<same-binding.json>','--output','<new-project.json>'],
              'evaluate_argv':['./launch','representative','<new-generated>','--codes','<explicit-controls.json>','--output','<new-evaluation>']})
    return {'trigger':'measured phase-noise violation','failed_offsets_hz':failed,'comparisons':comparisons,'mechanism_candidates':candidates,
      'next_action':'Use matching measured points first. For unknown cells, select one discriminating alternative and baseline at a small explicit control map; retune frequency and power into recorded tolerances before ranking.',
      'bank_action':{'command':'bank-ac','codes':'representative measured controls','frequencies':'actual fundamental frequencies','purpose':'Distinguish bank conductance/off-capacitance loading from return/core noise. Q gate applies only at actual f0, never 2f.'},
      'qualification':'candidate actions, not automatic architecture selection; TT nominal only'}
