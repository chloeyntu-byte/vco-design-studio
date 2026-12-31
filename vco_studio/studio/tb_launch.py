"""Hand off the selected work-library DUT to a separate TB Generator process."""
import fcntl
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import uuid

from ..kernel import site, worklib
from ..kernel.common import evaluate_expression, optional, read_json, write_json
from ..kernel.design_facts import RAILS
from ..kernel.runner import site_lock, site_locked
from ..kernel.schematic_bus import interface_ports, member_name

SCHEMA = 'vco.tb-request.v1'
# what the testbench starts with; the designer edits it in the TB Generator window
NOISE_SWEEP = {'start_hz': 1e5, 'stop_hz': 1e7, 'scale': 'log', 'points': 1}
_IDENTIFIER = re.compile(r'[A-Za-z_][A-Za-z0-9_]*')
_NOT_FOUND = 'VCO TB Generator folder not found'


def tool_folder(path):
    if path:
        path = Path(path).expanduser().resolve()
        if (path / 'vco_tbgen' / '__main__.py').is_file() and (path / 'vco-tbgen').is_file():
            return path
    return None


def _version_key(path):
    """Sort key: tool-like names first, then the highest version in the name (``...-1.2.10`` > ``...-1.2.9``)."""
    name = path.name.lower()
    numbers = tuple(int(x) for x in re.findall(r'\d+', name))
    return (name.startswith(('vco-tb', 'vco-testbench', 'tbgen')), numbers, name)


def scan(base):
    """A folder that holds VCO TB Generator among the direct children of ``base``, found by content
    (``vco_tbgen/__main__.py`` and the ``vco-tbgen`` script) so versioned release folders such as
    ``vco-testbench-generator-1.2.1`` are found; the newest version wins."""
    try:
        children = [child for child in Path(base).iterdir() if child.is_dir()]
    except OSError:
        return None
    found = [match for match in map(tool_folder, children) if match is not None]
    return max(found, key=_version_key) if found else None


def _choice_file():
    return Path(os.environ.get('VCO_USER_STATE') or '~/.vco-design-studio').expanduser() / 'tool-folders.json'


def remembered():
    try:
        return tool_folder(json.loads(_choice_file().read_text()).get('tbgen'))
    except (OSError, ValueError, AttributeError):
        return None


def remember(folder):
    """Keep the user's choice for later sessions (``~/.vco-design-studio/tool-folders.json``)."""
    path = _choice_file()
    try:
        data = json.loads(path.read_text()) if path.is_file() else {}
    except (OSError, ValueError):
        data = {}
    data['tbgen'] = str(folder)
    path.parent.mkdir(parents=True, exist_ok=True)
    write_json(path, data)


def choose(selected):
    """The tool folder for a folder picked in the dialog: the folder itself or one of its children (one OK on
    the parent of a versioned release folder is enough)."""
    return tool_folder(selected) or (scan(selected) if selected else None)


def discover(root=None):
    root = Path(root or site.ROOT).resolve()
    for folder in (root.parent / 'vco-tb-generator', root.parent / 'vco-testbench-generator',
                   root.parent / 'tbgen', root.parent, root / 'vco-tb-generator',
                   root / 'vco-testbench-generator', root / 'tbgen', root,
                   site.tool_path('tbgen'), os.environ.get('VCO_TBGEN_PATH')):
        if folder is not None and not Path(folder).is_absolute():
            folder = root / folder
        match = tool_folder(folder)
        if match is not None:
            return match
    return remembered() or scan(root.parent) or scan(root)


def _command(*args):
    return [sys.executable, '-B', '-m', 'vco_tbgen', *map(str, args)]


def _env(folder):
    return dict(os.environ, PYTHONPATH=str(folder), PYTHONDONTWRITEBYTECODE='1')


def _classify(folder, generated, output):
    descriptor = output / 'dut-ports.json'
    write_json(descriptor, {'ports': interface_ports(read_json(generated / 'graph.json'))})
    proc = subprocess.run(_command('classify', descriptor), env=_env(folder),
                          capture_output=True, text=True, timeout=30, cwd=output)
    if proc.returncode:
        raise RuntimeError('TB Generator could not classify DUT ports: ' + (proc.stderr or proc.stdout).strip())
    return json.loads(proc.stdout)['ports']


MODES_VERSION = (1, 5, 1)        # reads the 2f tests from structure.cm_modes; older ones would drop them without a word


def _check_tool(folder, request):
    if not request['structure']['cm_modes']:
        return
    text = (Path(folder) / 'vco_tbgen' / '__init__.py').read_text(encoding='utf-8')
    found = re.search(r'''__version__\s*=\s*['"](\d+)\.(\d+)\.(\d+)''', text)
    if found and tuple(map(int, found.groups())) < MODES_VERSION:
        raise RuntimeError('VCO TB Generator %s at %s cannot build the second-harmonic tests of this structure: install '
                           '1.5.1 or later' % ('.'.join(found.groups()), folder))


def _voltage(parameters, key):
    return float(evaluate_expression(parameters[key], parameters))


def build_request(generated, output, classified, work, *, runtime=None, lock=None, hierarchy=None):
    """Build a fixture request from the generated electrical interface and work library.

    ``hierarchy``: the packaging of the native DUT export (``flat`` / ``split``) when it differs from the design's
    own (graph.json ``hierarchy``, else flat); it decides the native instance paths and cells of the structure
    section."""
    generated = Path(generated)
    graph, binding, project, registers = (read_json(generated / (key + '.json'))
                                         for key in ('graph', 'binding', 'project', 'registers'))
    parameters = graph['parameters']
    lib, cell = work['library'], project['target_cell']
    if not all(_IDENTIFIER.fullmatch(name) for name in (lib, cell)):
        raise ValueError('Work library and DUT cell must be OA identifiers')
    ports, buses, supplies, controls, variables = [], [], [], [], {}
    bits = {}
    for port in classified:
        name, role = port['name'], port['suggested_role']
        members = port.get('members', [name])
        bits[name] = members
        if len(members) > 1:
            buses.append(name)
        for member in members:
            ports.append(dict(name=member, net=member, role=role, direction=port['direction']))
    # Rail and bias parameter names are part of the generated electrical interface.
    parameter_by_pin = {'VDDB': 'vdd_bank'}
    for port in ports:
        name, role = port['name'], port['role']
        key = parameter_by_pin.get(name, name.lower())
        if role in ('supply', 'bias', 'control') and key in parameters:
            variables[name] = _voltage(parameters, key)
            entry = dict(name=name + '_SRC', positive=name, negative='0', value=name)
            if role == 'supply':
                supplies.append(dict(entry, domain='bank' if RAILS.get(name) == 'array_logic' else name.lower()))
            else:
                controls.append(dict(entry, kind='voltage'))
    supplies.sort(key=lambda source: source['positive'] != 'VDD')
    reg_rows = []
    for register in registers:
        name = register['name']
        members = []
        for pin in register['pins_msb_first']:
            pin = pin if pin in bits else member_name(pin)
            members.extend(bits.get(pin, [pin]))
        if len(members) != register['bits']:
            raise ValueError('Register pins do not match the width of ' + name)
        var = name.upper() + '_CODE'
        variables[var] = register['default']
        supply = register.get('vdd', 'VDDB' if 'VDDB' in variables else 'VDD')
        reg_rows.append(dict(name='REG_' + name, width=register['bits'],
                             members_lsb_first=list(reversed(members)), code_variable=var,
                             vdd=supply, vss=register.get('vss', '0'), implementation='veriloga', invert=0))
    register_pins = {pin for row in reg_rows for pin in row['members_lsb_first']}
    port_names = {port['name'] for port in ports}
    if not register_pins <= port_names:
        raise ValueError('Register members are missing from the DUT interface: ' +
                         ', '.join(sorted(register_pins - port_names)))
    for port in ports:
        if port['name'] in register_pins:
            port['role'] = 'register'

    result = dict(schema=SCHEMA, workspace=str(Path(output).resolve()), cds_lib=work['cds_lib'],
                  library_path=work['library_path'], dut=dict(lib=lib, cell=cell, view='schematic',
                  symbol_view='symbol'), maestro=dict(lib=lib, cell=cell + '_TB', view='maestro',
                  test='HB_OSCILLATOR'), ports=ports, buses=buses, supplies=supplies, controls=controls,
                  registers=reg_rows, variables=variables, models=_model_rows(binding),
                  temperature_c=float(parameters.get('temp_c', 27)), corners=[],
                  analysis=dict(frequency_hz=_voltage(parameters, 'frequency_guess_ghz') * 1e9,
                                harmonics=max(15, int((project.get('simulation') or {}).get('harmonics') or 0)), noise_sweep=dict(NOISE_SWEEP), dc_operating_point=True))
    # what the suite level of the TB Generator needs beyond the fixture (docs/TB_REQUEST.md): the structure's
    # declarations, the DUT netlist of its command-line back end and the structure's start-up kick
    result['structure'] = structure_section(project, graph, generated, cell=cell, hierarchy=hierarchy,
                                            variables=variables)
    result['netlist'] = dict(generated_dir=str(generated.resolve()), file='circuit.scs', subckt=graph['name'])
    kick = start_kick(project, graph, variables)
    if kick:
        result['initial_conditions'] = kick
    if runtime:
        result['runtime'] = runtime
    if lock:
        result['lock_command'] = lock
    return result


def code_corners(project, request):
    """One corner per code of the design's bias table (``bias_table``: the bias of every designed code), so that the
    testbench gives the tuning range with the bias each code was designed for. [] without a table."""
    table = project.get('bias_table') or {}
    code, bias = str(table.get('register', 'main')).upper() + '_CODE', str(table.get('param', '')).upper()
    if not table.get('points') or not {code, bias} <= set(request['variables']):
        return []
    points = sorted((int(c), float(v)) for c, v in table['points'].items())
    width = max(2, len(str(points[-1][0])))
    return [dict(name='CODE_%0*d' % (width, c), enabled=True, variables={code: c, bias: v}) for c, v in points]


def structure_section(project, graph, generated=None, *, cell=None, hierarchy=None, variables=None):
    """The request's ``structure`` section, from the circuit facts of the design (catalog.electrical, design_facts): how it
    is biased, the common-mode modes a network is tuned in (cm_modes, in the naming of this design; empty without one)
    and the register swept with them (two_f.sweep_register, None without one), the tail-resistor array, the core
    devices whose drain currents define the large-signal 2f impedance, and the capacitor banks.  The TB Generator
    decides from it which tests the testbench has (CM2F_AC with cm_modes, BIAS_DC with a current-source bias,
    BANK_AC per capacitor bank); it holds no design rule.

    ``cell``: the DUT cell of the native export (its module cells are ``<cell>_<suffix>``); ``hierarchy``: the
    packaging of that export (default: the design's own); ``variables``: the testbench variables of the request."""
    from ..measure import cmtest
    from ..kernel import design_facts
    from ..kernel.catalog import electrical
    from ..kernel.hierarchy import mode_of
    from ..kernel.naming import version
    family, variant = project['family'], project.get('variant')
    facts = electrical(family, variant, version(project))
    mode = mode_of(graph, hierarchy)
    names = native_names(generated, mode)
    split = split_view(generated) if mode == 'split' else None
    variables = variables or {}
    has_vdc = any(port['name'] == 'VDC' for port in graph['ports'])
    current_source = has_vdc and design_facts.bias_form(graph)['form'] != 'self_biased'
    bias = {'scheme': 'current_source' if current_source else 'self_biased'}
    if current_source:
        bias['variable'] = 'VDC'
        replica, why = bias_replica(project, graph, generated, variables)
        if replica:
            bias['replica'] = replica
        else:
            bias['replica_note'] = why
    modes = []
    if any(mode['role'] == 'design' for mode in facts['cm_modes']):
        modes = [{'name': m['name'], 'nodes': m['nodes'], 'ref': m.get('ref'), 'role': m['role']} for m in facts['cm_modes']]
    two_f = {'sweep_register': 'aux' if modes and cmtest.aux_tuned_per_code(project) else None}
    out = {'family': family, 'variant': variant, 'hierarchy': mode, 'bias': bias, 'two_f': two_f, 'cm_modes': modes,
           'tail_r': bool(graph.get('tail_r'))}
    core = core_devices(graph, generated, mode) if modes else []
    if core:
        out['core'] = core
    # nodes of the modes that are not DUT ports: their path below the DUT instance of the native export
    ports = {port['name'] for port in graph['ports']}
    internal = {}
    prefer = {row['instance']['maestro'].split('.')[-2] for row in core if row['instance']['maestro'].count('.')}
    for row in modes:
        for node in list(row['nodes']) + ([row['ref']] if row['ref'] else []):
            if node not in ports and node not in internal:
                path = native_node(names, node, mode, split, prefer)
                if path is not None and path != node:
                    internal[node] = {'spectre': node, 'maestro': path}
    if internal:
        out['internal_nodes'] = internal
    banks = bank_sections(project, graph, generated, names, cell, variables)
    if banks:
        out['banks'] = banks
    return out


def native_names(generated, mode):
    """The names table of the native export of a generated design in the given packaging (packaged.json: the flat
    table, or the Active_TOP / Passive_TOP split view); None without the file or when the split view is unavailable."""
    packaged = Path(generated) / 'packaged.json' if generated else None
    if packaged is None or not packaged.is_file():
        return None
    doc = read_json(packaged)
    if mode == 'split':
        split = doc.get('split') or {}
        return split.get('names') if split.get('status') == 'ok' else None
    return doc.get('names')


def split_view(generated):
    """The Active_TOP / Passive_TOP view of packaged.json (contacts, port points), None when unavailable."""
    packaged = Path(generated) / 'packaged.json' if generated else None
    if packaged is None or not packaged.is_file():
        return None
    split = read_json(packaged).get('split') or {}
    return split if split.get('status') == 'ok' else None


def native_instance(names, name):
    """Instance path below the DUT of the native export (dotted) of a device of the top graph: the packaged instance
    whose graph instance it is (flat: <module>.<device>; split: Active_TOP.<module>.<device>).  None when the
    names table does not have it."""
    found = []
    for row in (names or {}).get('instances', []):
        path = row.get('packaged', '')
        if 'cell' in row:
            continue                    # a module instance; devices are leaves
        leaf = path.rsplit('/', 1)[-1]
        if row.get('graph') == name or (leaf == name and row.get('graph', '').rsplit('/', 1)[-1] == name):
            found.append(path)
    return found[0].replace('/', '.') if len(found) == 1 else None


def native_node(names, node, mode, split=None, prefer=()):
    """Path below the DUT of the native export (dotted) of a net of the top graph that is not a port.  Flat: the
    net keeps its name at the top of the DUT.  Split: a net that crosses between Active_TOP and Passive_TOP exists
    at the top of the DUT only as its contact nets <net>__<use>, one per Active terminal (the Passive_TOP schematic
    puts the magnet on one of them and joins the others with ideal shorts; in an extracted or n-port Passive they
    are separate ports); the contact of a module in ``prefer`` (the core devices' module: the node as the core
    sees it) is taken, else the first by name.  A net that stays whole inside Active_TOP is <Active_TOP>.<net>.
    None when the split view does not have the net."""
    if mode != 'split':
        return node
    from ..kernel.hierarchy import ACTIVE_INST, PASSIVE_INST
    contacts = sorted((name, where) for name, (net, where) in ((split or {}).get('contacts') or {}).items() if net == node)
    points = (split or {}).get('port_points') or {}
    contacts = [(points.get(name, name), where) for name, where in contacts]
    if contacts:
        chosen = [name for name, where in contacts if where.split('.')[0] in prefer] or [name for name, _ in contacts]
        return chosen[0]
    rows = (names or {}).get('nets', [])
    for inst in (ACTIVE_INST, PASSIVE_INST):        # a net that stays whole inside one of the two halves
        if any(row.get('path') == inst and row.get('name') == node for row in rows):
            return inst + '.' + node
    return None


def core_devices(graph, generated=None, mode='flat'):
    """Core devices and their drain nets (for the large-signal Z2: MOS of the top graph except the bias devices MB*).  The
    instance path below the DUT differs between the reference netlist (flat) and the native export, where the device
    is a member of a packaged module (names table of packaged.json; flat: <module>.<device>, split:
    Active_TOP.<module>.<device>)."""
    names = native_names(generated, mode)
    rows = []
    for inst in graph['instances']:
        if inst['role'] not in ('nmos', 'pmos') or inst['name'].startswith('MB'):
            continue
        drain = (inst.get('nodes') or inst.get('terminals') or {}).get('d')
        if drain is None:
            continue
        name = inst['name']
        native = native_instance(names, name)
        if native is None:
            if mode == 'split':
                return []               # no path in the split view: the optional Z2 outputs are left out
            native = name
        rows.append({'instance': {'spectre': name, 'maestro': native}, 'drain': drain, 'terminal': '1'})
    return rows


_BANK_BIT = re.compile(r'B(\d+)')
_BANK_SPLIT = re.compile(r'B\d+_(P|N|RTN)')
_OA_BUS = re.compile(r'[A-Za-z_][A-Za-z0-9_]*<(\d+)(?::(\d+))?>')


def bank_sections(project, graph, generated, names, cell, variables):
    """Capacitor banks for the stand-alone BANK_AC tests (characterize.bank_ac: the bank cell alone, terminals at
    VDD / 2, bits and switch drivers at the bank logic level).  Per register with a bank subcircuit CT_R3_<register>:
    the subcircuit of the reference netlist with the role of every terminal in netlist order, and the bank cell of
    the native export (<DUT cell>_<suffix>) with the role of every symbol terminal (flat: P, N or RTN, the control
    bus; split: one P / N pair per bit, B<k>_P / B<k>_N, all on the two terminals of the bank)."""
    subcircuits = {sub['name']: sub for sub in graph.get('subcircuits', [])}
    cells = {row.get('graph'): row for row in (names or {}).get('cells', [])}
    rows = []
    for register, conf in (project.get('registers') or {}).items():
        sub = subcircuits.get('CT_R3_' + register)
        if sub is None:
            continue
        terminals = []
        for port in sub['ports']:
            name = port['name']
            bit = _BANK_BIT.fullmatch(name)
            terminals.append({'P': 'p', 'N': 'n', 'VDD': 'vdd', 'VSS': 'vss'}.get(name) or (bit and 'bit' + bit.group(1)))
        bits = int(conf['bits'])
        if None in terminals or sorted(t for t in terminals if t.startswith('bit')) != sorted('bit%d' % k for k in range(bits)):
            continue                    # not the two-terminal bank interface bank_ac measures
        row = {'register': register, 'bits': bits, 'spectre': {'subckt': sub['name'], 'terminals': terminals},
               'vcm': 'VDD*0.5' if 'VDD' in variables else float(evaluate_expression(graph['parameters']['vdd'])) / 2,
               'logic_supply': 'VDDB' if 'VDDB' in variables else 'VDD' if 'VDD' in variables
               else float(evaluate_expression(graph['parameters']['vdd']))}
        native = cells.get(sub['name'])
        if native is not None and cell:
            roles = {}
            for name in native.get('oa_ports') or native['ports']:
                bus = _OA_BUS.fullmatch(name)
                if name == 'P' or (_BANK_SPLIT.fullmatch(name) and name.endswith('_P')):
                    roles[name] = 'p'
                elif name in ('N', 'RTN') or _BANK_SPLIT.fullmatch(name):
                    roles[name] = 'n'
                elif name in ('VDD', 'VSS'):
                    roles[name] = name.lower()
                elif bus:
                    roles[name] = 'bits' if bus.group(2) is not None else 'bit' + bus.group(1)
                else:
                    roles = None
                    break
            if roles:
                row['maestro'] = {'cell': cell + '_' + native['suffix'], 'terminals': roles}
        if 'maestro' in row:
            rows.append(row)
    return rows


def _prefixed(blocks, names, prefix):
    """Subcircuit definitions with the given subcircuit names prefixed (definition, end and instance masters), so
    the text can sit beside another netlist of the same design."""
    out = []
    for text in blocks:
        for name in names:
            text = re.sub(r'(?m)^(subckt|ends)[ \t]+%s\b' % re.escape(name), lambda m: m.group(1) + ' ' + prefix + name, text)
            text = re.sub(r'(?m)^(\S+[ \t]+\([^)\n]*\)[ \t]+)%s\b' % re.escape(name), lambda m: m.group(1) + prefix + name, text)
        out.append(text)
    return out


def bias_replica(project, graph, generated, variables=None):
    """Replica of the device the bias voltage drives, for the BIAS_DC test (pvtdesign.Mirror: the same model line,
    diode-connected, the sweep range of Mirror).  With a tail-resistor array under the device's source the replica
    carries the array as Mirror does: as many replica devices as devices share the array, the array cell of the
    generated circuit (its subcircuits prefixed VCO_BIAS_), its bits at the bank logic level and at the tail code of
    the point (the testbench variable of the tail register).  (None, reason) when the design has no such device or
    the array cannot be described (thermometer coding, no tail register variable)."""
    pvtdesign = optional('autodesign.pvtdesign')
    if pvtdesign is None:
        return None, 'the PVT part (vco_studio/autodesign/pvtdesign.py) is not installed'
    from ..kernel.generator import resolve_project
    import copy
    if generated is None or not (Path(generated) / 'circuit.scs').is_file():
        return None, 'no generated circuit netlist'
    resolved = resolve_project(copy.deepcopy(project))
    device = pvtdesign.bias_device(graph, resolved.get('binding'))
    if device is None:
        return None, 'no MOS biased from VDC'
    circuit = (Path(generated) / 'circuit.scs').read_text(errors='replace')
    variables = variables or {}
    array = pvtdesign._replica_array(graph, device, circuit, resolved)
    extra = {}
    if array is not None:
        record = graph.get('tail_r') or {}
        code = next((r['name'].upper() + '_CODE' for r in graph.get('registers', []) if r.get('role') == 'tail_resistor'), None)
        if array['style'] != 'binary':
            return None, 'the bias device sits on a %s coded tail-resistor array (binary only)' % array['style']
        if code is None or (variables and code not in variables):
            return None, 'the bias device sits on a tail-resistor array without a tail register variable'
        bits = int(record.get('bits', len(record.get('control_pins') or [])))
        prefix = 'VCO_BIAS_'
        # Mirror instantiates the array as XTR (RS 0 TB<n-1> .. TB0 VDDL 0) <cell>
        extra = {'subckts': _prefixed(array['subckts'], pvtdesign.array_cells(graph, array['cell']), prefix),
                 'array': {'cell': prefix + array['cell'],
                           'terminals': ['source', 'ground'] + ['bit%d' % k for k in range(bits - 1, -1, -1)] + ['logic', 'ground'],
                           'bits': bits, 'style': array['style'], 'devices': int(array['devices']), 'code_variable': code,
                           'logic_supply': 'VDDB' if any(p.get('name') == 'VDDB' for p in graph.get('ports', [])) else 'VDD'}}
    nodes, model, parameters = pvtdesign._device_line(circuit, graph['name'], device['name'])
    pmos = device['role'] == 'pmos'
    drain, gate = device['nodes'].get('d'), device['nodes'].get('g')
    source = array['net'] if array is not None else None
    terminals = ['drain' if n == drain else 'gate' if n == gate else 'source' if source is not None and n == source
                 else ('rail' if pmos else 'ground') for n in nodes]
    vdd = float(evaluate_expression(resolved['parameters']['vdd']))
    values = [float(evaluate_expression(resolved['parameters'].get('vdc', 0.5)))]
    table = project.get('bias_table') or {}
    if table.get('param') == 'vdc':
        values += [float(v) for v in table['points'].values()]
    stop = vdd if pmos else round(max(1.4, 1.3 * max(values + [vdd])), 3)
    return dict({'device': device['name'], 'role': device['role'], 'terminals': terminals, 'model': model,
                 'parameters': parameters, 'supply_variable': 'VDD',
                 'sweep': {'start': 0.0, 'stop': stop, 'step': pvtdesign.MIRROR_STEP_V}}, **extra), None


def start_kick(project, graph, variables):
    """HB / transient start-up kick as expressions of the testbench variables, the same voltages the generated testbench
    states (generator.emit_tb): the structure's ic_rule (a multi-core is kicked in its oscillating mode), else the
    template's initial conditions (absolute voltages at the template VDD, which follow the supply; Lim: the drain side
    as well), else +-0.5 mV on the outputs around the output DC level (electrical.output_dc)."""
    from ..kernel import naming
    from ..kernel.catalog import electrical, get_variant
    from ..kernel.generator import ic_rule
    family, variant = project['family'], project.get('variant')
    version = naming.version(graph)
    rule = ic_rule(family, variant, version)
    initial = (project.get('simulation') or {}).get('initial_conditions') or {}
    if not rule and initial and 'VDD' in variables:
        try:
            template = float(get_variant(family, variant)['defaults']['parameters'].get('vdd', variables['VDD']))
        except (KeyError, ValueError, TypeError):
            template = 0.
        template = template if template > 0 else float(variables['VDD'])
        return {node.replace('I22.', 'DUT.'): 'VDD*%.9g' % (float(value) / template) for node, value in initial.items()}
    try:
        odc = electrical(family, variant)['output_dc']
    except (ValueError, KeyError, OSError):
        odc = None
    cm = {'vdc': 'VDC', 'half_vdd': 'VDD*0.5'}.get(odc, 'VDD')
    bases = {'cm': cm, 'vdd': 'VDD', 'vdc': 'VDC'}
    rule = rule or {'OUTP': ('cm', 1), 'OUTN': ('cm', -1)}
    if any(bases[base].split('*')[0] not in variables for base, _sign in rule.values()):
        return None
    return {node: bases[base] + ('+0.0005' if sign > 0 else '-0.0005') for node, (base, sign) in rule.items()}


def _model_rows(binding):
    """Model includes as the TB Generator reads them: {'path'} plus 'section' only when it is a non-empty string."""
    from ..kernel.site import ROOT
    rows = []
    for item in binding.get('model_includes', []):
        item = {'path': item} if isinstance(item, str) else item
        row = {'path': str(item['path']).replace('@repo', str(ROOT))}
        if isinstance(item.get('section'), str) and item['section']:
            row['section'] = item['section']
        rows.append(row)
    return rows


def _work_library(project):
    work = worklib.from_project(project)
    if not work:
        raise ValueError('Choose a work library from cds.lib before opening VCO TB Generator')
    cds = Path(work['cds_lib']).expanduser().resolve()
    library = worklib.library_path(cds, work['library'])
    if not library or not Path(library).is_dir():
        raise ValueError('Work library %s is missing from %s' % (work['library'], cds))
    return dict(work, cds_lib=str(cds), library_path=str(Path(library).resolve()))


def _export_dut(generated, output, work, dut, profile, lock, cancel, log):
    root = Path(work['library_path']) / dut['cell']
    with site_locked(lock, cancel_event=cancel, log=log):
        fd = os.open(work['library_path'], os.O_RDONLY | os.O_DIRECTORY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            return _export_locked(generated, output, work, dut, profile, cancel, log, root)
        finally:
            os.close(fd)


def _library_state(generated, library_path, cell):
    """How the DUT cell in the library compares with the design ``generated``: 'same', 'other design', 'other pins', or
    None when the library does not say what it was generated from (a cell drawn by hand, a removed run folder)."""
    from ..kernel import cellguard, receiptio
    try:
        record = read_json(Path(library_path) / cellguard.RECORD)['tops'][cell]
        receipt = receiptio.load(record['receipt'])
        known = {receipt['design']['graph_hash']}
        drawn = read_json(Path(record['receipt']).parent / 'packaged-graph.json')
        if receipt.get('resolved_design'):              # the values the PDK accepted, when they differ
            known.add(read_json(Path(receipt['resolved_design']) / 'manifest.json')['graph_hash'])
    except (OSError, ValueError, KeyError, TypeError):
        return None
    pins = [{p['name'] for p in interface_ports(graph)} for graph in (drawn, read_json(Path(generated) / 'graph.json'))]
    if pins[0] != pins[1]:
        return 'other pins'
    return 'same' if read_json(Path(generated) / 'manifest.json').get('graph_hash') in known else 'other design'


def design_cell_views(project, work):
    """The cells of the DUT that simulate with an EM view (``vco.cell_view.v1`` documents of the request): Passive_TOP with
    the n-port of the whole Passive, or each magnet with its own model. The view names come from the receipt of the export
    in the library. [] with ideal magnets; ValueError when the library does not have the views yet."""
    from ..kernel import cellguard, passive_model, receiptio
    if not passive_model.native_export_options(project):
        return []
    cell, simulation = project['target_cell'], project['simulation']
    try:
        receipt = receiptio.load(read_json(Path(work['library_path']) / cellguard.RECORD)['tops'][cell]['receipt'])
    except (OSError, ValueError, KeyError, TypeError):
        receipt = {}
    if simulation.get('passive_nport'):
        view = (receipt.get('configs') or {}).get('config_nport') if (receipt.get('nport_verification')) else None
        views = {cell + '_PASSIVE': view}
    else:
        kinds = {name: row.get('kind') for name, row in simulation['passive_model']['magnets'].items()}
        cells = {row['magnet']: name for name, row in ((receipt.get('magnet_models') or {}).get('cells') or {}).items()}
        views = {cells.get(name): passive_model.NATIVE_VIEW[kind] for name, kind in kinds.items() if kind in passive_model.NATIVE_VIEW}
    if None in views or None in views.values():
        raise ValueError('The DUT %s/%s was built before its EM model was chosen. Generate the design, then open VCO TB '
                         'Generator again.' % (work['library'], cell))
    return [dict(schema='vco.cell_view.v1', library=work['library'], cell=name, view=view) for name, view in views.items()]


def _export_locked(generated, output, work, dut, profile, cancel, log, root):
    """Export the DUT when the library does not have it. Returns a note for the user when the cell already there was
    generated from another design (it is used as it is: only Generate replaces a cell)."""
    from ..kernel import native
    from ..kernel.passive_model import native_export_options
    if cancel is not None and cancel.is_set():
        raise InterruptedError('TB handoff cancelled')
    if root.exists() or root.is_symlink():
        if not all((root / view).is_dir() for view in (dut['view'], dut['symbol_view'])):
            raise FileExistsError('The existing DUT cell is missing schematic or symbol: ' + str(root))
        name = dut['lib'] + '/' + dut['cell']
        state = _library_state(generated, work['library_path'], dut['cell'])
        if state == 'other pins':
            raise ValueError('The DUT %s in the library was generated from an earlier design with other pins (for example '
                             'another number of register bits). Generate the design, then open VCO TB Generator again.' % name)
        if log:
            log('Using existing DUT ' + name)
        # the cell may have been saved since by a session that still held earlier symbols (libcheck)
        from ..kernel import libcheck
        pins = libcheck.check({'workspace': work['cds_lib'], 'library': dut['lib'], 'library_path': work['library_path'],
                               'cell': dut['cell']}, output / 'pin-check', repair=True, profile=profile, cancel_event=cancel)
        for level, line in libcheck.lines(pins):
            if log:
                log(line if level == 'INFO' else level + ' ' + line)
        if pins['status'] == 'mismatch':
            raise ValueError('The DUT %s does not simulate as it is in the library: %s. %s' % (
                name, '; '.join(pins['problems'][:4]), 'Close it in Virtuoso without saving and try again.'
                if pins.get('locked') else 'Generate the design again.'))
        return ('The DUT %s in the library was generated from an earlier version of this design, and the testbench will '
                'simulate that one. Generate the design to update it.' % name) if state == 'other design' else None
    # The exporter uses <workspace>/cds.lib. Overlay the exact selected mapping
    # in this run folder and write only to the library it maps.
    workspace = output / 'dut-workspace'
    workspace.mkdir()
    (workspace / 'cds.lib').write_text('INCLUDE ' + json.dumps(work['cds_lib']) + '\n')
    target = dict(worklib.native_target(dict(work, workspace=str(workspace)), dut['cell']),
                  library_path=work['library_path'], existing_library=True, profile=profile)
    if log:
        log('Exporting DUT into ' + dut['lib'])
    native.export_generated(generated, target, output / 'dut-export', execute=True, cancel_event=cancel,
                            **native_export_options(read_json(Path(generated) / 'project.json')))


def prepare(generated, output, folder, *, open_ui=False, cancel=None, log=None):
    from ..kernel.pdk import load_profile
    generated, output = Path(generated).resolve(), Path(output).resolve()
    project = read_json(generated / 'project.json')
    work = _work_library(project)
    output.mkdir(parents=True, exist_ok=False)
    classified = _classify(folder, generated, output)
    profile = load_profile(fallback=read_json(generated / 'binding.json').get('profile'))
    runtime = {key: profile[key] for key in ('virtuoso', 'environment_script', 'timeout_seconds', 'min_free_bytes')
               if profile.get(key)}
    lock = site_lock(work['library'])
    request = build_request(generated, output, classified, work, runtime=runtime, lock=lock)
    request['corners'] = code_corners(project, request)
    if request['corners'] and log:
        log('Corners from the bias table of the design: ' + ', '.join(c['name'] for c in request['corners']))
    _check_tool(folder, request)
    stale = _export_dut(generated, output, work, request['dut'], profile, lock, cancel, log)
    if cancel is not None and cancel.is_set():
        raise InterruptedError('TB handoff cancelled')
    views = design_cell_views(project, work)
    if views:
        request['cell_views'] = views
        if log:
            log('Testbench views: ' + ', '.join(v['cell'] + ' ' + v['view'] for v in views))
    request_path = output / 'tb-request.json'
    write_json(request_path, request)
    result = dict(tool='tbgen', status='ready', request=str(request_path))
    if stale:
        result['stale_dut'] = stale
        if log:
            log(stale)
    options = read_json(generated / 'manifest.json').get('pre_layout_models') or {}
    if options.get('applied'):
        result['notes'] = ['The testbench uses the pre-layout model options of the PDK (model file %s). Take that file out of '
                           'the model files before the test simulates an extracted view: it would count the extracted '
                           'parasitics twice' % Path(options['file']).name]
        if log:
            log(result['notes'][0])
    if open_ui:
        logfile = output / 'tbgen-ui.log'
        with logfile.open('w') as stream:
            proc = subprocess.Popen(_command('ui', '--request', request_path), cwd=output,
                                    env=_env(folder), stdin=subprocess.DEVNULL, stdout=stream,
                                    stderr=subprocess.STDOUT, start_new_session=True)
        result.update(status='opened', pid=proc.pid, log=str(logfile))
    return result


def cli_register(sub):
    parser = sub.add_parser('tb', help='export the work-library DUT and prepare a TB Generator request')
    parser.add_argument('--project', required=True)
    parser.add_argument('--open-ui', action='store_true')
    parser.add_argument('--output', type=Path, help='new handoff directory')


def cli_dispatch(args):
    if args.command != 'tb':
        return None
    folder = discover()
    if folder is None:
        raise FileNotFoundError(_NOT_FOUND + '. Set VCO_TBGEN_PATH or tools.tbgen in the site profile.')
    from ..kernel.generator import generate
    output = (args.output or site.runs_root() / 'tb' / uuid.uuid4().hex[:12]).resolve()
    output.mkdir(parents=True, exist_ok=False)
    generated = output / 'generated'
    generate(read_json(args.project), generated)
    return prepare(generated, output / 'handoff', folder, open_ui=args.open_ui), 0
