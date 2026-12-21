"""Hand off the selected work-library DUT to a separate TB Generator process."""
import fcntl
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import uuid

from . import site, worklib
from .common import evaluate_expression, read_json, write_json
from .runner import site_lock, site_locked
from .schematic_bus import interface_ports, member_name

SCHEMA = 'vco.tb-request.v1'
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


def _voltage(parameters, key):
    return float(evaluate_expression(parameters[key], parameters))


def build_request(generated, output, classified, work, *, runtime=None, lock=None):
    """Build a fixture request from the generated electrical interface and work library."""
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
                supplies.append(dict(entry, domain='bank' if name == 'VDDB' else name.lower()))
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
                                harmonics=15, offsets_hz=[10000.]))
    if runtime:
        result['runtime'] = runtime
    if lock:
        result['lock_command'] = lock
    return result


def _model_rows(binding):
    """Model includes as the TB Generator reads them: {'path'} plus 'section' only when it is a non-empty string."""
    from .site import ROOT
    rows = []
    for item in binding.get('model_includes', []):
        item = {'path': item} if isinstance(item, str) else item
        row = {'path': str(item['path']).replace('@repo', str(ROOT))}
        if isinstance(item.get('section'), str) and item['section']:
            row['section'] = item['section']
        rows.append(row)
    return rows


def apply_native_control_ports(spec, receipt):
    """Adapt the delivery fixture to the port names of the DUT in its native receipt."""
    aliases = receipt.get('control_bit_aliases', {})
    if not aliases:
        return
    for port in spec['ports']:
        for key in ('name', 'net'):
            port[key] = aliases.get(port[key], port[key])
    for register in spec.get('registers', []):
        register['members_lsb_first'] = [aliases.get(net, net) for net in register['members_lsb_first']]
    buses = {port: bits for port, bits in receipt['control_ports'].items() if len(bits) > 1}
    spec['source'].setdefault('port_buses', {}).update(buses)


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
            _export_locked(generated, output, work, dut, profile, cancel, log, root)
        finally:
            os.close(fd)


def _export_locked(generated, output, work, dut, profile, cancel, log, root):
    from . import native
    if cancel is not None and cancel.is_set():
        raise InterruptedError('TB handoff cancelled')
    if root.exists() or root.is_symlink():
        if not all((root / view).is_dir() for view in (dut['view'], dut['symbol_view'])):
            raise FileExistsError('The existing DUT cell is missing schematic or symbol: ' + str(root))
        if log:
            log('Using existing DUT ' + dut['lib'] + '/' + dut['cell'])
        return
    # The exporter uses <workspace>/cds.lib. Overlay the exact selected mapping
    # in this run folder and write only to the library it maps.
    workspace = output / 'dut-workspace'
    workspace.mkdir()
    (workspace / 'cds.lib').write_text('INCLUDE ' + json.dumps(work['cds_lib']) + '\n')
    target = dict(worklib.native_target(dict(work, workspace=str(workspace)), dut['cell']),
                  library_path=work['library_path'], existing_library=True, profile=profile)
    if log:
        log('Exporting DUT into ' + dut['lib'])
    native.export_generated(generated, target, output / 'dut-export', execute=True, cancel_event=cancel)


def prepare(generated, output, folder, *, open_ui=False, cancel=None, log=None):
    from .pdk import load_profile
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
    _export_dut(generated, output, work, request['dut'], profile, lock, cancel, log)
    if cancel is not None and cancel.is_set():
        raise InterruptedError('TB handoff cancelled')
    request_path = output / 'tb-request.json'
    write_json(request_path, request)
    result = dict(tool='tbgen', status='ready', request=str(request_path))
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
    from .generator import generate
    output = (args.output or site.runs_root() / 'tb' / uuid.uuid4().hex[:12]).resolve()
    output.mkdir(parents=True, exist_ok=False)
    generated = output / 'generated'
    generate(read_json(args.project), generated)
    return prepare(generated, output / 'handoff', folder, open_ui=args.open_ui), 0
