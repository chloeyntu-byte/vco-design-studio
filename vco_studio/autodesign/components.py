"""The replaceable parts of a design as the automatic design reads them: ``slots[]`` of ``packaged.json``.

The one place that reads the slots (docs/INTERFACE_V1.md "Electrical facts and slots"). A slot names its part (`slot`),
the role of the part (`role`: bank, aux_bank, tail_r, ...), the implementation (`impl`: bank.binary, ...; null: the part
is switched off), its options and sizing knobs (`params`) and its code registers (`registers`: bits, encoding,
polarity). The flow asks for a role and never for a register name or an array style:

    read(design_dir)          the slots of a generated design; one without `slots[]` (written before 2026-12-25) gives
                              the same content derived from its project options
    slots(project)            the slots of a design in memory (the flow works on projects before anything is generated)
    find(project, role)       the slot of a role, None when the structure has none
    name / conf / knob        its register name, the register of the project, the parameter of a sizing knob
    codes / codes3            every code of a register / the representative ones (lowest, middle, highest frequency)

How a part is designed is the business of its strategy (vco_studio/autodesign/strategies.py, slots `component:<role>`).
"""
from __future__ import annotations

from pathlib import Path

BANK, AUX, TAIL = 'bank', 'aux_bank', 'tail_r'
# every project carries this parameter; without an aux bank it is kept in step with the main bank and drives nothing
AUX_CAPACITANCE = 'aux_cap_scale'
ENCODINGS = ('binary', 'thermometer')


class Unsupported(ValueError):
    """A part of the design is an implementation no strategy handles (exit code 2 at the command line)."""


# ------------------------------------------------------------------------------------------------ slots[]
def _circuit(project):
    """(register rows of the circuit template, attach points of a tail array); a project of no known structure (a
    hand-made one) has nothing but the names of its registers: `aux` tunes the second harmonic, the rest the band."""
    from ..kernel import catalog
    try:
        variant = catalog.get_variant(project['family'], project.get('variant'))
        rows = [r for r in variant['graph']['registers'] if r['name'] in (project.get('registers') or {})]
        return rows, catalog.electrical(project['family'], project.get('variant')).get('tail_r')
    except (KeyError, ValueError, OSError, TypeError):
        return [{'name': reg, 'role': 'second_harmonic_tuning' if reg == 'aux' else 'main_tuning', 'active_level': 'low'}
                for reg in project.get('registers') or {}], None


def template_register(variant, role):
    """The code register of a role in a structure's circuit template (catalog.get_variant), None without one."""
    aux = [r['name'] for r in variant['graph']['registers'] if r['role'] == 'second_harmonic_tuning']
    main = [r['name'] for r in variant['graph']['registers'] if r['name'] not in aux]
    return next(iter(aux if role == AUX else main if role == BANK else []), None)


def slots(project, graph=None):
    """``slots[]`` of a project: the same content as in the packaged.json of its generated design, without what only the
    schematic knows (`modules`, `nets`) and without the magnets."""
    from ..kernel import design_facts, tailres
    from ..kernel.generator import bank_styles
    rows, tail = _circuit(project)
    registers = [dict(r, bits=int(project['registers'][r['name']].get('bits', r.get('bits', 0)))) for r in rows]
    cfg = tailres.config(project)
    if cfg:
        registers.append({'name': 'tail', 'bits': len(tailres.segments(cfg['style'], cfg['bits'])), 'role': 'tail_resistor',
                          'style': cfg['style'], 'active_level': 'high'})
    try:
        styles = {k: {'style': s} for k, s in bank_styles(project).items()}
    except (ValueError, TypeError):
        styles = {}
    return design_facts.slots(project, {'bank_style': (graph or {}).get('bank_style') or styles}, {'registers': registers},
                              [], {'tail_r': tail})


def read(design_dir):
    """``slots[]`` of a generated design directory."""
    from ..kernel.common import read_json
    root = Path(design_dir)
    if (root / 'packaged.json').is_file():
        found = read_json(root / 'packaged.json').get('slots')
        if found is not None:
            return found
    return slots(read_json(root / 'project.json'), read_json(root / 'graph.json') if (root / 'graph.json').is_file() else None)


def _slots(design):
    return design if isinstance(design, list) else slots(design)


def find(design, role):
    """The first slot of a role in a project (or in a list of slots), None without one."""
    return next((s for s in _slots(design) if s['role'] == role), None)


# ------------------------------------------------------------------------------------------------ registers and knobs
def name(design, role):
    """The code register of a role ('main', ...), None when the structure has no such part or it has no register."""
    s = find(design, role)
    return s['registers'][0]['name'] if s and s['registers'] else None


def conf(project, role):
    """The register of a role in the project (bits, value, track ...), None without one."""
    reg = name(project, role)
    return project['registers'].get(reg) if reg else None


def knob(design, role, what):
    """The project parameter of a sizing knob of a part (`capacitance`, `switch_width`, `bias_resistance`), or None."""
    s = find(design, role)
    return (((s or {}).get('params') or {}).get('knobs', {}).get(what) or {}).get('param')


def bank_knobs(design, what='capacitance'):
    """{register: parameter} of that knob for every capacitor array of the design, the main bank first."""
    return {s['registers'][0]['name']: s['params']['knobs'][what]['param'] for s in _slots(design)
            if s['role'] in (BANK, AUX) and s['registers'] and what in (s['params'].get('knobs') or {})}


def codes(register):
    """Every code of a register entry of a slot, in counting order: 2^n codes on n binary lines, n + 1 on n thermometer
    lines."""
    n = int(register['bits'])
    encoding = register.get('encoding', 'binary')
    if encoding not in ENCODINGS:
        raise Unsupported('register %s has the encoding %r (known: %s)' % (register.get('name'), encoding, ', '.join(ENCODINGS)))
    return list(range(2 ** n if encoding == 'binary' else n + 1))


def three(register):
    """The representative codes (lowest frequency, middle, highest frequency) of a tuning register: its two end codes by
    the polarity (`zero_all_on`: code 0 has every unit connected, the lowest frequency) and the code half way."""
    every = codes(register)
    ends = (every[0], every[-1]) if register.get('polarity', 'zero_all_on') == 'zero_all_on' else (every[-1], every[0])
    return ends[0], every[len(every) // 2], ends[1]


def register(design, role=BANK):
    """The register entry of a role's slot; raises Unsupported when the design has no such part."""
    s = find(design, role)
    if not s or not s['registers']:
        raise Unsupported('the design has no %s with a code register' % role)
    return s['registers'][0]


def codes3(design, role=BANK):
    return three(register(design, role))


def value(result, reg, default=None):
    """The code of a register in a measured result ({'registers': {name: {'value': ...}}})."""
    v = ((result or {}).get('registers') or {}).get(reg) if reg else None
    return v.get('value', default) if isinstance(v, dict) else default if v is None else v
