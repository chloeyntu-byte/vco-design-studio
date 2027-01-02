"""Build fresh private OA hierarchy and require physical-connectivity readback."""
from __future__ import annotations
import copy
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
from . import bank_device, cdfprobe, cellguard, pdkparams, prelayout, receiptio, symcheck
from .common import si_text
from .vendored import cdslib
from .pdk import NativeWorkerError, ROOT, sq, load_profile, inspect_masters, workspace_mapping
from . import pdk as _pdk

IDEAL = {
 'short':{'cell':'iprobe','model':'iprobe','terminals':{'p':'PLUS','n':'MINUS'},'parameter_map':{}},
 'cap':{'cell':'cap','model':'capacitor','terminals':{'p':'PLUS','n':'MINUS'},'parameter_map':{'c':'c','m':'m'}},
 'res':{'cell':'res','model':'resistor','terminals':{'p':'PLUS','n':'MINUS'},'parameter_map':{'r':'r','m':'m'}},
 'ind':{'cell':'ind','model':'inductor','terminals':{'p':'PLUS','n':'MINUS'},'parameter_map':{'l':'l','r':'r','m':'m'}},
 'mutual':{'cell':'mind','model':'mutual_inductor','terminals':{},'parameter_map':{'coupling':'k','ind1':'ind1','ind2':'ind2','l1':'ind1','l2':'ind2'}},
 'vsource':{'cell':'vsource','model':'vsource','terminals':{'p':'PLUS','n':'MINUS'},'parameter_map':{'dc':'vdc','type':'srcType'}},
 'isource':{'cell':'isource','model':'isource','terminals':{'p':'PLUS','n':'MINUS'},'parameter_map':{'dc':'idc','type':'srcType'}},
}


def run_skill(workspace, body, folder, profile=None, **options):
    """``pdk.run_skill`` of the native workers (build, config, geometry, netlist, AUCDL): the Virtuoso child runs under
    the command wrapper of resource ``virtuoso`` (contract v1.5 item 4: --command-wrapper / VCO_COMMAND_WRAPPER, else
    the site sim_lock_command; an empty wrapper means no prefix); inside a block that already holds it, directly."""
    options.setdefault('lock', _pdk.site_lock())
    return _pdk.run_skill(workspace, body, folder, profile, **options)


def _derived_props(inst, b):
    """Fallback SKILL for masters without CDF callbacks:
    binding role 'native_derived' = {field: {'copy': param} | {'from': param, 'map': {value: text}} |
    {'product': [params]}}. Examples: a poly resistor's sumL/sumW (auCdl writes l/w from them), a MIM 'capacitor' text
    from mimflag, a MOS totalW = wr*nr."""
    out = ''
    p = inst.get('parameters', {})
    for field, rule in (b.get('native_derived') or {}).items():
        value = None
        if 'copy' in rule and rule['copy'] in p:
            value = p[rule['copy']]
        elif 'from' in rule and rule['from'] in p:
            key = rule['from']
            raw = p[key]
            value = rule['map'].get(str(int(raw)) if isinstance(raw, (int, float)) and float(raw).is_integer() else str(raw))
        elif 'product' in rule and all(k in p for k in rule['product']):
            value = 1.0
            for k in rule['product']:
                value *= float(p[k])
        elif rule.get('resistance') == 'segment' and b.get('resistance_model') and {'l', 'w'} <= set(p):
            # one segment's resistance from the binding's model card fit (a pcell whose Spectre wrapper passes
            # r=segR, which the resistor takes over l / w)
            from .resistors import sheet_resistance
            value = sheet_resistance(float(p['l']), float(p['w']), b['resistance_model'])
        if value is None:
            continue
        text = value if isinstance(value, str) else '%.12g' % float(value)
        out += 'dbReplaceProp(i %s "string" %s)\n' % (sq(field), sq(text))
    return out


def role_binding(inst, binding):
    role = inst['role']
    if inst.get('ideal') or role in ('mutual','vsource','isource'):
        if role not in IDEAL:
            raise ValueError('No ideal primitive for '+role)
        return dict(IDEAL[role], library='analogLib', view='symbol', defaults={})
    role = inst.get('binding_role') or role
    if role not in binding.get('roles',{}):
        raise ValueError('Missing PDK binding for role '+role)
    resolved = binding['roles'][role]
    if not all(resolved.get(k) for k in ('library','cell','terminals')):
        raise ValueError('Native binding requires live master/CDF discovery for '+role)
    if any(value is None for value in resolved.get('terminals',{}).values()):
        raise ValueError('Unresolved PDK terminals for '+role)
    return resolved


def _name(value):
    if not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', value):
        raise ValueError('Unsafe OA identifier: '+str(value))
    return value


def _graphs(graph):
    entries = {g['name']:g for g in graph.get('subcircuits',[])}
    entries[graph['name']] = graph
    ordered, visiting, visited = [], set(), set()
    def visit(g):
        if g['name'] in visiting:
            raise ValueError('Recursive hierarchy: '+g['name'])
        if g['name'] in visited:
            return
        visiting.add(g['name'])
        for inst in g.get('instances',[]):
            if inst['role']=='subckt':
                if inst['master'] not in entries:
                    raise ValueError('Missing subcircuit '+inst['master'])
                visit(entries[inst['master']])
        visiting.remove(g['name']); visited.add(g['name']); ordered.append(g)
    visit(graph)
    return ordered


def _native_value(value, params):
    value = si_text(value)
    # Parent parameters are explicit inherited OA expressions.
    if params:
        pattern = r'\b('+'|'.join(re.escape(k) for k in sorted(params,key=len,reverse=True))+r')\b'
        value = re.sub(pattern,lambda m:'pPar("'+m.group(1)+'")',value)
    return value


def _instance_writes(inst, device, parent_parameters, cell):
    direct = inst['role'] == 'subckt' or inst.get('ideal') or inst['role'] in ('mutual', 'vsource', 'isource')
    values = inst.get('parameters', {})
    if not direct:
        values = pdkparams.native_values(device, values)
    writes = {}
    for key, value in values.items():
        actual = cdfprobe.actual_name(device, key)
        if actual is None:
            raise ValueError('Unmapped parameter %s for %s (%s)' % (key, inst['name'], device['cell']))
        writes[actual] = _native_value(value, parent_parameters)
    for name, value in (inst.get('cdf_fixed') or {}).items():
        # fixed CDF fields of the module's device settings (device_params.py); a boolean stays a boolean
        writes.setdefault(name, value if isinstance(value, bool) else _native_value(value, parent_parameters))
    if direct:
        return ''.join('dbReplaceProp(i %s "string" %s)\n' % (sq(name), sq(value))
                       for name, value in writes.items())
    writes.update(cdfprobe.model_write(device))
    return cdfprobe.write_sequence(inst['role'], writes, cell, inst['name'], fallback=_derived_props(inst, device),
                                   guarded=inst.get('cdf_fixed') or ())


def _cdf_receipt(folder, graph, binding, mapping, receipt, source_graph=None):
    from .array_scaling import instances, sizing

    source_rows = {(cell['name'], inst['name']): info for cell, inst, info in instances(source_graph or graph)}

    devices, array_rows, roles = {}, {}, {}
    for g in _graphs(graph):
        for inst in g['instances']:
            if inst.get('ideal') or inst['role'] in ('subckt', 'mutual', 'vsource', 'isource'):
                continue
            device = role_binding(inst, binding)
            source = inst.get('provenance', {}).get('cdf_source', [g['name'], inst['name']])
            actual = {cdfprobe.actual_name(device, key): key for key in inst['parameters']}
            # A synthesized fin count does not have a direct inverse to the requested finger width.
            key = mapping[g['name']], inst['name']
            devices[key] = device, source, actual
            roles[key] = inst['role']
            info = sizing(inst) or source_rows.get(tuple(source))
            if info:
                array_rows[key] = info
    # the first / second parameter of an array split are the scaling parameters; whatever else the PDK changes it
    # fixes (a MOS length allowed only at the PDK's value): kept silently, an INFO note
    scaling = {key: cdfprobe.scaling_names(info, roles[key], set(devices[key][2]),
                                           {cdfprobe.actual_name(devices[key][0], 'l')} - {None})
               for key, info in array_rows.items()}
    notes = []
    rows, warnings = cdfprobe.receipt(Path(folder) / 'cdf-readback.tsv', devices, scaling=scaling, notes=notes)
    receipt['cdf_readback'] = rows
    if warnings:
        receipt.setdefault('warnings', []).extend(warnings)
    if notes:
        receipt.setdefault('notes', []).extend(notes)
    for row in rows:
        key = row['cell'], row['instance']
        if key in array_rows:
            row['array_sizing'] = array_rows[key]
    receipt['array_sizing'] = [dict(row['array_sizing'], source=row['source'])
                               for row in rows if 'array_sizing' in row]
    for row in rows:
        device = devices[row['cell'], row['instance']][0]
        # PDK callbacks never block the build: the OA keeps the PDK's values, the netlist check compares against
        # them, and the receipt names the array bits they moved (with the bit-weight error of a scaling value)
        if 'array_sizing' in row and (row['callback_errors'] or any(
                pair['changed'] and not cdfprobe.snapped(binding, device, name, pair)
                for name, pair in row['parameters'].items())):
            changed = {name: pair for name, pair in row['parameters'].items()
                       if pair['changed'] and not cdfprobe.snapped(binding, device, name, pair)}
            sizing_param = row['array_sizing'].get('param')
            for name, pair in changed.items():
                if name == sizing_param:
                    error = cdfprobe._weight_error(row['array_sizing'], pair.get('canonical'),
                                                   pair['requested'], pair['actual'])
                    if error is not None:
                        pair['weight_error_rel'] = error
            row['pdk_changed'] = sorted(changed)
            fixed = {name: pair for name, pair in changed.items()
                     if name not in scaling.get((row['cell'], row['instance']), ())}
            if fixed and not row['callback_errors']:
                receipt.setdefault('notes', []).append(
                    'PDK-set values kept at %s/%s (%s)' % (row['cell'], row['instance'], ', '.join(
                        '%s %s -> %s' % (name, pair['requested'], pair['actual']) for name, pair in sorted(fixed.items()))))
                changed = {name: pair for name, pair in changed.items() if name not in fixed}
                if not changed:
                    continue
            receipt.setdefault('warnings', []).append(
                'Array CDF readback differs at %s/%s (%s); the PDK values are kept, see the native receipt' %
                (row['cell'], row['instance'], ', '.join('%s %s -> %s%s' % (
                    name, pair['requested'], pair['actual'],
                    ' (bit weight error %+.3g %%)' % (100 * pair['weight_error_rel'])
                    if 'weight_error_rel' in pair else '') for name, pair in sorted(changed.items()))
                 or 'callback: ' + ', '.join(row['callback_errors'])))
    return {(row['cell'], row['instance']): row for row in rows}


def build_script(graph, binding, target, folder):
    from .schematic_bus import drawing_graph, is_bus

    graph = drawing_graph(graph)
    lib, top = _name(target['library']), _name(target['cell'])
    graphs = _graphs(graph)
    mapping = {g['name']:(top if g is graph else top+'__'+_name(g['name'])) for g in graphs}
    libpath, existing = _target_library(target, folder)
    body = (ROOT/'native/helpers.il').read_text()
    body += cdfprobe.helpers()
    body += _library_header(lib, libpath, list(mapping.values()), existing, target.get('overwrite'))
    body += 'cdfOut=outfile(%s)\n' % sq(Path(folder) / 'cdf-readback.tsv')
    expected = []
    for g in graphs:
        cell = mapping[g['name']]
        body += 'when(ddGetObj(%s %s) error("Refusing existing target cell"))\ncv=dbOpenCellViewByType(%s %s "schematic" "schematic" "w")\nunless(cv error("Cannot create schematic"))\n' % (sq(lib),sq(cell),sq(lib),sq(cell))
        names=set()
        child_ports=[len(next(x for x in graphs if x['name']==i['master']).get('ports',[])) for i in g.get('instances',[]) if i['role']=='subckt']
        y_pitch=max(5.0,max(child_ports,default=0)*0.5+2.0)
        for index,inst in enumerate(g.get('instances',[])):
            _name(inst['name'])
            if inst['name'] in names:
                raise ValueError('Duplicate instance '+inst['name'])
            names.add(inst['name'])
            if inst['role']=='subckt':
                sub = next(x for x in graphs if x['name']==inst['master'])
                b={'library':lib,'cell':mapping[inst['master']],'view':'symbol','terminals':{p['name']:p['name'] for p in sub.get('ports',[])},'parameter_map':{k:k for k in sub.get('parameters',{})}}
            else:
                b=role_binding(inst,binding)
            # Individual isolated tiles avoid accidental geometric shorting; wire
            # labels establish graph nets. Relative ordering remains deterministic.
            x,y = (index % 8)*5.0, -(index//8)*y_pitch
            orient=inst.get('orientation','R0')
            if orient not in ('R0','R90','R180','R270','MX','MY','MXR90','MYR90'):
                raise ValueError('Invalid orientation '+orient)
            body += 'master=dbOpenCellViewByType(%s %s %s "" "r")\nunless(master error("Missing bound master"))\ni=dbCreateInst(cv master %s list(%s %s) %s)\nunless(i error("Cannot create instance"))\n' % (sq(b['library']),sq(b['cell']),sq(b.get('view','symbol')),sq(inst['name']),x,y,sq(orient))
            if set(inst.get('nodes',{})) != set(b['terminals']):
                raise ValueError('Terminal coverage differs for '+inst['name']+': graph '+str(inst.get('nodes',{}))+' binding '+str(b['terminals']))
            for key,net in inst.get('nodes',{}).items():
                actual=b['terminals'][key]
                net='gnd!' if net=='0' else net
                body += 'vcoStub(cv i %s %s %s)\n' % (sq(actual),sq(net),'0.0625' if is_bus(net) else '0.0')
                expected.append([cell,inst['name'],actual,net])
            body += _instance_writes(inst, b, g.get('parameters', {}) if g is not graph else {}, cell)
        for index,p in enumerate(g.get('ports',[])):
            direction=p.get('direction','inputOutput')
            if direction not in ('input','output','inputOutput'):
                raise ValueError('Invalid port direction '+direction)
            x, orient = (40, 'MY') if direction == 'output' else (-4, 'R0')
            body += 'vcoPort(cv %s %s list(%s %s) %s)\n' % (sq(p['name']),sq(direction),x,-index*1.25,sq(orient))
        body += 'schCheck(cv)\nunless(dbSave(cv) error("Check/save failed"))\ndbClose(cv)\n'
        body += 'cv=dbOpenCellViewByType(%s %s "symbol" "schematicSymbol" "w")\nmaster=dbOpenCellViewByType("basic" "sympin" "symbol" "" "r")\n' % (sq(lib),sq(cell))
        height=max(1,len(g.get('ports',[]))*.25)
        body += 'dbCreateRect(cv list("device" "drawing") list(list(-1 %s) list(1 %s)))\n' % (-height,height)
        for index,p in enumerate(g.get('ports',[])):
            y=height-.25-index*.5
            body += 'schCreateSymbolPin(cv master %s %s list(-1.5 %s) "R0")\ndbCreateLine(cv list("device" "drawing") list(list(-1.5 %s) list(-1 %s)))\n' % (sq(p['name']),sq(p.get('direction','inputOutput')),y,y,y)
        body += 'dbCreateLabel(cv list("device" "label") list(0 0) %s "centerCenter" "R0" "roman" 0.1)\ndbReplaceProp(cv "instNamePrefix" "string" "I")\nunless(dbSave(cv) error("Symbol save failed"))\ndbClose(cv)\n' % sq(g['name'])
        if g.get('parameters'):
            body += 'cdf=cdfCreateBaseCellCDF(ddGetObj(%s %s))\n' % (sq(lib),sq(cell))
            for key,value in g['parameters'].items():
                _name(key)
                body += 'cdfCreateParam(cdf ?name %s ?type "string" ?defValue %s ?parseAsCEL "yes" ?parseAsNumber "yes")\n' % (sq(key),sq(value))
            body += 'cdfSaveCDF(cdf)\n'
    body += 'close(cdfOut)\no=outfile(%s)\n' % sq(Path(folder)/'connectivity.tsv')
    for g in graphs:
        cell=mapping[g['name']]
        body += 'cv=dbOpenCellViewByType(%s %s "schematic" "" "r")\nunless(cv error("Reopen failed"))\nforeach(inst cv~>instances foreach(it inst~>instTerms fprintf(o "NET\\t%%s\\t%%s\\t%%s\\t%%s\\n" %s inst~>name it~>name it~>net~>name)))\nforeach(term cv~>terminals fprintf(o "PORT\\t%%s\\t%%s\\t%%s\\n" %s term~>name term~>direction))\ndbClose(cv)\ncv=dbOpenCellViewByType(%s %s "symbol" "" "r")\nforeach(term cv~>terminals fprintf(o "SYMBOL\\t%%s\\t%%s\\t%%s\\n" %s term~>name term~>direction))\ndbClose(cv)\n' % (sq(lib),sq(cell),sq(cell),sq(cell),sq(lib),sq(cell),sq(cell))
    body += 'close(o)\n'
    body += symcheck.script(lib, list(mapping.values()), Path(folder) / 'symbol-consistency.tsv')
    return body,expected,mapping,str(libpath)


def _verify_readback(folder, expected, graph, mapping):
    rows=[line.split('\t') for line in (Path(folder)/'connectivity.tsv').read_text().splitlines()]
    actual=sorted(row[1:] for row in rows if row[0]=='NET')
    if actual != sorted(expected):
        missing=[r for r in expected if r not in actual]
        extra=[r for r in actual if r not in expected]
        raise RuntimeError('OA physical connectivity mismatch: missing='+str(missing[:10])+' extra='+str(extra[:10]))
    ports=sorted([mapping[g['name']],p['name'],p.get('direction','inputOutput')] for g in _graphs(graph) for p in g.get('ports',[]))
    for kind in ('PORT','SYMBOL'):
        if sorted(row[1:] for row in rows if row[0]==kind) != ports:
            raise RuntimeError(kind+' hierarchy interface differs from graph')
    return {'instance_terminals':len(actual), 'ports':len(ports), 'hierarchy_cells':len(mapping), 'exact_match':True}


def _model_refs(binding):
    """Logical model references of the binding (docs/NEW_PDK.md "Model identity"): the receipt keeps absolute output
    paths for this host and these references for any other."""
    from .identities import portable_view
    return portable_view(binding).get('model_includes', []) if isinstance(binding, dict) else []


def _with_workspace(target, binding):
    """``target`` with the workspace it is built in, as absolute paths: the receipt is read again from any folder."""
    from .pdkreg import workspace_of
    target = dict(target, workspace=target.get('workspace') or workspace_of(binding))
    return dict(target, **{k: os.path.abspath(str(target[k])) for k in ('workspace', 'cds_lib') if target.get(k)})


def _recorded_workspace(receipt):
    """The workspace of a receipt. Older ones may hold a path relative to the folder the export was started in; the
    read-only entry written beside the views includes the same cds.lib by its full path."""
    target = receipt['target']
    source = target.get('cds_lib') or target['workspace']
    if not os.path.isabs(str(source)):
        source = (receipt.get('workspace_entry') or {}).get('cds_lib') or source
    return source


def export(graph, binding, target, output_dir, execute=False, cancel_event=None, confirm=None):
    binding=prelayout.strip(binding)          # native views are what the layout is extracted into
    target=_with_workspace(target,binding)
    ind=binding.get('roles',{}).get('ind')
    if ind and (ind.get('library'),ind.get('cell'))!=('analogLib','ind'):
        raise ValueError('Selected PDK inductor needs a verified magnetic/mutual adapter; refusing silent ideal substitution')
    if binding.get('unresolved'):
        raise ValueError('PDK binding unresolved: '+json.dumps(binding['unresolved']))
    if execute:
        from . import pdkreg
        pdkreg.require(binding,['native'],used_roles=pdkreg.used_roles(graph),what='the native schematic export')
    folder=Path(output_dir).resolve()
    folder.mkdir(parents=True,exist_ok=True)
    if (folder/'native-request.json').exists():
        raise FileExistsError('Native export already exists; select a fresh output directory')
    body,expected,mapping,libpath=build_script(graph,binding,target,folder)
    existing=_target_library(target,folder)[1]
    if Path(libpath).exists() and not existing:
        raise FileExistsError('Refusing existing private library path '+libpath)
    if existing:
        target=dict(target,existing_library=True)
    from .common import electrical_hash
    identity=electrical_hash({'graph':graph,'binding':binding})
    receipt={'schema':'vco.native.v1','status':'prepared','target':dict(target,library_path=libpath),'source_identity':identity,'source_graph_hash':electrical_hash(graph),'hierarchy':mapping,'expected_connections':len(expected),'limitations':['Seed circuit; no performance qualification implied.']}
    from .schematic_bus import control_ports, drawing_graph, member_aliases
    receipt.update(control_ports=control_ports(graph), control_bit_aliases=member_aliases(graph))
    receipt['model_refs']=_model_refs(binding)
    from .packs import record_provenance
    receipt=record_provenance(receipt,graph.get('family'))
    if existing:
        body+=symcheck.users_script(_name(target['library']),list(mapping.values()),_name(target['cell']),folder/'cell-users.tsv')
    (folder/'native-request.json').write_text(json.dumps(receipt,indent=2))
    (folder/'build.il').write_text(body)
    (folder/'expected-connectivity.json').write_text(json.dumps(expected,indent=2))
    if not execute:
        return receipt
    profile=load_profile(target.get('profile'), fallback=binding.get('profile'))
    workspace=target['workspace']
    lib=_name(target['library'])
    plan=cellguard.merge_plans({'cells':list(mapping.values())},cellguard.write_plan(lib,body))
    receipt['planned_writes']=plan
    guard=cellguard.CellGuard(libpath,plan['cells'],folder,existing,target.get('overwrite'),confirm)
    previous=cellguard.generated_cells(libpath,target['cell']) if existing else []
    try:
        guard.prepare()                       # inside: a failed move restores the cells already moved
        if guard.receipt():
            receipt['replaced_cells']=guard.receipt()
        Path(libpath).parent.mkdir(parents=True,exist_ok=True)
        prologue,record=guard.stage(lib,'build')
        try:
            receipt['build']=run_skill(workspace,prologue+body,folder/'build-worker',profile,cancel_event=cancel_event,timeout=600)
        finally:
            guard.claim(record)
        cdf_actual = _cdf_receipt(folder, drawing_graph(graph), binding, mapping, receipt)
        receipt['readback']=_verify_readback(folder,expected,drawing_graph(graph),mapping)
        receipt['symbol_consistency']=symcheck.require(folder/'symbol-consistency.tsv',lib,
                                                       mapping.values(),'native build',manifest=plan)
        if existing:
            _stale_users(folder/'cell-users.tsv',receipt)
        listing, main_netlist = _netlist_layout(folder / 'netlist-worker', 'schematic', graph, binding,
                                                target, libpath, profile, cancel_event)
        receipt['netlisting'] = listing
        netfolder = Path(listing['folder'])
        netlists=list(netfolder.glob('**/netlist'))+list(netfolder.glob('**/input.scs'))
        files=[p for p in netlists if p.is_file()]
        if not files:
            raise RuntimeError('Native netlister returned without a readable netlist')
        receipt['netlists']=[{'path':str(p),'sha256':hashlib.sha256(p.read_bytes()).hexdigest()} for p in files]
        receipt['netlist_verification']=verify_netlist(main_netlist,graph,binding,mapping,cdf_actual=cdf_actual)
        receipt['status']='verified'
        if existing:
            _record_generation(libpath,target['cell'],plan['cells'],previous,folder)
            receipt['virtuoso_refresh']=_refresh_entry(target['library'],plan,libpath,folder,receipt)
        receipt['profile']=profile
        receipt['workspace_entry']=prepare_workspace(receipt,profile,folder/'workspace')
    except BaseException as exc:
        receipt['status']='failed';receipt['error']=str(exc);receipt['rollback']=guard.rollback()
        _rollback_warnings(receipt)
        receiptio.dump(folder/'native-receipt.json',receipt)
        raise
    receiptio.dump(folder/'native-receipt.json',receipt)
    return receipt


def _stale_users(path, receipt):
    """Instances of regenerated cells in other cells of the work library whose connections no longer match: a
    warning each (the build itself is consistent; those cells are the user's or an earlier generation's)."""
    stale = symcheck.check_users(path, receipt.get('orphan_cells') or ())
    receipt['symbol_consistency']['users'] = stale
    if stale:
        receipt.setdefault('warnings', []).extend(symcheck.user_warnings(stale))
    return stale


def _changed_pins(libpath, packaged, mapping):
    """{cell: {'added': [...], 'removed': [...]}} of the cells whose pins differ from the last verified export of this
    design in the library (its packaged graph); {} when there is none."""
    from .symcheck import pin_changes
    top = mapping[packaged['name']]
    try:
        record = json.loads((Path(libpath) / cellguard.RECORD).read_text())['tops'][top]
        old = json.loads((Path(record['receipt']).parent / 'packaged-graph.json').read_text())
    except (OSError, ValueError, KeyError, TypeError):
        return {}
    return pin_changes(old, packaged, mapping)


def _clear_unused(receipt, libpath, target, folder):
    """Move the cells of the previous export that this design no longer uses out of the library
    (``unused-cells`` of the run folder, recoverable). ``orphan_cells`` keeps what could not be moved: open in Virtuoso
    or still named by another cell. Only cells an earlier export recorded are candidates (cellguard.orphan_cells)."""
    unused = receipt.get('orphan_cells') or []
    if not unused or target.get('keep_unused'):
        return
    locked = [c for c in unused if cellguard._locks(Path(libpath) / c)]
    free, backup = [c for c in unused if c not in locked], Path(folder) / 'unused-cells'
    users = cellguard.referenced(libpath, free) if free else {}
    try:
        moved = cellguard.remove_cells(libpath, free, backup, top=target['cell']) if free else []
    except OSError as error:
        receipt.setdefault('warnings', []).append('Cells the design no longer uses stay in the library: %s' % error)
        return
    receipt['orphan_cells'] = [c for c in unused if c not in moved]
    receipt['unused_cells'] = {'moved': moved, 'backup': str(backup), 'locked': locked, 'used_by': users}
    if locked:
        receipt.setdefault('warnings', []).append(
            'No longer used by %s but open in Virtuoso, so still in the library: %s. Close them and generate again.'
            % (target['cell'], ', '.join(locked)))
    for cell in free:
        if cell not in moved:
            receipt.setdefault('warnings', []).append('%s is no longer used by %s; it stays because %s uses it' % (
                cell, target['cell'], ', '.join(users.get(cell, ['another cell']))))


def _rollback_warnings(receipt):
    """One warning per cell the rollback did not touch (someone else's cell of the same name, ...)."""
    rb = receipt.get('rollback') or {}
    lines = ['Rollback left %s in the library: %s' % (r['cell'], r['reason']) for r in rb.get('left_alone', ())]
    if rb.get('not_restored'):
        lines.append('Rollback could not put back %s (their place is taken); they are in %s'
                     % (', '.join(rb['not_restored']['cells']), rb['not_restored']['backup']))
    if lines:
        receipt.setdefault('warnings', []).extend(lines)
    return lines


def _pending_views(mapping, configs, plan):
    """{(cell, view): what produces it} for config bindings to views no native run of this export writes: the
    Active extraction of config_post (rc-annot), an EM model view of the Passive that is attached later."""
    out = {}
    if 'config_post' in configs and 'ACTIVE' in mapping:
        out[(mapping['ACTIVE'], 'av_extracted')] = 'the Active extraction (av_extracted, rc-annot / netlist-post)'
    if 'config_post' in configs and 'PASSIVE' in mapping:
        view = configs['config_post']
        if view not in (plan.get('views') or {}).get(mapping['PASSIVE'], ()):
            out[(mapping['PASSIVE'], view)] = 'the Passive EM model (netlist-post)'
    return out


def _refresh_entry(library, plan, libpath, folder, receipt):
    """The reload script for interactive Virtuoso sessions that still hold the previous cells (symcheck): only the
    cellviews this export wrote (``plan``, cellguard.write_plan), only in a session whose library is this one."""
    path = Path(folder) / 'refresh-virtuoso.il'
    command = symcheck.refresh_script(_name(library), plan.get('views') or {}, path, libpath)
    replaced = bool(receipt.get('replaced_cells'))
    return {'script': str(path), 'ciw': command, 'replaced': replaced,
            'note': 'A Virtuoso session that had cells of %s open keeps the previous symbols and schematics in memory '
                    '(instance masters stay loaded after their window is closed). Run %s in its CIW (or File > '
                    'Refresh...) or reopen Virtuoso, before any Check and Save: saving with the previous symbols drops '
                    'the connections of new pins on disk, and a restart does not bring them back (`launch native '
                    'check` does).' % (library, command)}


def _record_generation(libpath, top, written, previous, folder):
    """Record what this verified export generated in the work library; earlier generated cells still present
    stay recorded until the user removes them."""
    written = list(written)
    earlier = [c for c in previous if c not in written and (Path(libpath) / c).is_dir()]
    try:
        cellguard.record_generation(libpath, top, written + earlier, Path(folder) / 'native-receipt.json')
    except OSError:
        pass                                  # no record: no removal is ever offered


def _fold_series(devices, graph, binding):
    """Undo the PDK netlister's series expansion of a segmented resistor: a schematic resistor ``R`` with N series
    segments is written as N instances named ``R_...`` in a chain whose middle nets only they touch. Returns the
    instances with each such chain as one device ``R`` between the ends of the chain (parameter ``segments`` = N),
    and the middle nets dropped. A group that is not exactly such a chain is left as written, so the comparison
    reports it."""
    wanted = {i['name'] for i in graph['instances']}
    out, dropped = dict(devices), set()
    for inst in graph['instances']:
        name = inst['name']
        if inst['role'] != 'res' or inst.get('ideal') or name in devices:
            continue
        parts = {n: d for n, d in out.items() if n.startswith(name + '_') and n not in wanted}
        if len(parts) < 2:
            continue
        first = next(iter(parts.values()))
        if any((d['model'], d['parameters'], len(d['nets']), d['nets'][2:]) !=
               (first['model'], first['parameters'], len(first['nets']), first['nets'][2:]) for d in parts.values()):
            continue
        uses = {}
        for d in out.values():
            for net in d['nets']:
                uses[net] = uses.get(net, 0) + 1
        names = role_binding(inst, binding)
        order = names.get('netlist_terminal_order') or list(names['terminals'])
        if len(order) != len(first['nets']) or not {'p', 'n'} <= set(order[:2]):
            continue
        ends = [inst['nodes'][t] for t in order[:2]]
        # walk from the first terminal's net to the second's through every part once
        left, node, middle = dict(parts), ends[0], set()
        while left:
            step = [n for n, d in left.items() if node in d['nets'][:2]]
            if len(step) != 1:
                break
            a, b = left.pop(step[0])['nets'][:2]
            node = b if node == a else a
            if left:
                middle.add(node)
        if left or node != ends[1] or any(uses[n] != 2 or n in graph_nets(graph) for n in middle):
            continue
        for n in parts:
            del out[n]
        out[name] = {'nets': ends + first['nets'][2:], 'model': first['model'],
                     'parameters': dict(first['parameters'], segments=str(len(parts))), 'series_parts': sorted(parts)}
        dropped |= middle
    return out, dropped


def graph_nets(graph):
    return {net for i in graph['instances'] for net in i['nodes'].values()} | {p['name'] for p in graph['ports']}


def verify_netlist(path, graph, binding, mapping, names=None, model_overrides=False, cdf_actual=None):
    """Compare native emitted devices, ordered nets, models and explicit values."""
    from .schematic import _evaluate, _resolve_env
    from .schematic_bus import electrical_graph, netlist_member
    graph = electrical_graph(graph)
    text=Path(path).read_text().replace('\\\n',' ')
    headers={}
    actual={}
    current=None
    defaults = {}
    for raw in text.splitlines():
        line=raw.strip()
        if line.startswith('// Cell name:'):
            current=line.split(':',1)[1].strip();actual.setdefault(current,{})
        if line.startswith('parameters '):
            defaults.setdefault(current, {}).update(re.findall(r'(\w+)\s*=\s*(\([^)]*\)|[^\s]+)', line))
            continue
        if line.startswith('subckt '):
            tokens=line.split();headers[tokens[1]]=[netlist_member(net) for net in tokens[2:]]
        if not line or line.startswith(('//','subckt ','ends ')):
            continue
        match=re.match(r'^(\w+)\s+(?:\(([^)]*)\)\s+)?([\w]+)(?:\s+(.*))?$',line)
        if match and current in mapping.values():
            name,nets,model,params=match.groups()
            values=dict(re.findall(r'(\w+)\s*=\s*(\([^)]*\)|[^\s]+)',params or ''))
            actual[current][name]={'nets':[netlist_member(net) for net in (nets or '').split()],'model':model,'parameters':values}
    name_sets = {}
    if names and names['naming'] == 'v2':
        from .names_table import cell_nets
        name_sets = cell_nets(names)
    total=0
    cdf_actual = cdf_actual or {}
    top_env = _resolve_env(graph.get('parameters', {}), {})
    for g in _graphs(graph):
        cell=mapping[g['name']]
        if cell in actual:
            actual[cell], _ = _fold_series(actual[cell], g, binding)
        if name_sets:
            found = set(headers.get(cell, ()))
            for item in actual.get(cell, {}).values():
                found.update(item['nets'])
            suffix = '' if g is graph else g['name']
            wanted = name_sets[suffix]
            if g is graph and cell not in headers:
                # The native Spectre top is emitted flat, without a .subckt header.
                from .lvs_cdl import unused_ports
                wanted = wanted - set(unused_ports(g))
            if found != wanted or any(re.match(r'_?net\d', n, re.IGNORECASE) for n in found):
                raise RuntimeError('Native Spectre net names differ in %s: missing %s, extra %s'
                                   % (cell, sorted(wanted - found), sorted(found - wanted)))

        scope = top_env if g is graph else _resolve_env(g.get('parameters', {}), top_env)
        actual_scope = _resolve_env(defaults.get(cell, {}), top_env)
        if set(actual.get(cell,{})) != {i['name'] for i in g['instances']}:
            raise RuntimeError('Native netlist instance coverage mismatch for '+cell)
        for inst in g['instances']:
            a=actual[cell][inst['name']]
            if inst['role']=='subckt':
                model=mapping[inst['master']]
                order=headers.get(model)
                if order is None:
                    raise RuntimeError('Missing native subcircuit '+model)
                wanted=[inst['nodes'][p] for p in order]
                params=inst.get('parameters',{})
            else:
                b=role_binding(inst,binding);model=b['model']
                if model_overrides:
                    model = inst.get('model_override') or model
                wrapper = b.get('native_spectre') or {}
                # a PDK pcell netlisted through its schematic (e.g. resistors): the OCEAN netlister emits
                # <cell>_pcell_<n> with the pcell's CDF names and ports; the binding declares both
                wrapped = bool(wrapper.get('wrapper')) and re.fullmatch(
                    re.escape(wrapper['wrapper']).replace(re.escape('<n>'), r'\d+'), a['model']) is not None
                if wrapped:
                    model = a['model']
                order=b.get('netlist_terminal_order')
                if order is None:
                    raw=b.get('provenance',{}).get('metadata',{}).get('spectre',{}).get('termOrder')
                    reverse={v:k for k,v in b['terminals'].items()}
                    order=[reverse[x] for x in raw] if raw else list(b['terminals'])
                if wrapped:
                    order = wrapper.get('terminal_order') or order
                wanted=[inst['nodes'][p] for p in order]
                param_map=b.get('netlist_parameter_map',{}) if not inst.get('ideal') and inst['role'] not in ('mutual','vsource','isource') else {}
                if wrapped:
                    param_map = wrapper.get('parameter_map', {})
                read = cdf_actual.get((cell, inst['name']), {})
                changes = read.get('parameters', {})
                # the values the CDF kept (readback), then the netlist form (a derived total = product of them)
                kept = dict(inst.get('parameters', {}))
                for key in list(kept):
                    change = changes.get(cdfprobe.actual_name(b, key), {})
                    if change.get('changed') and change['actual'] is not None:
                        kept[key] = change['actual']
                transfer = pdkparams.netlist_values(b, bank_device.netlist_parameters(inst, b, kept))
                params = {}
                for key, value in transfer.items():
                    # the Studio netlist writes only mapped (or passthrough) fields: an unmapped canonical value such
                    # as a layer choice whose Spectre field another canonical owns is not a netlist parameter
                    if (param_map and not wrapped and key not in param_map
                            and key not in b.get('passthrough_parameters', [])):
                        continue
                    change = changes.get(cdfprobe.actual_name(b, key), {})
                    if key not in kept and change.get('changed') and change['actual'] is not None:
                        value = change['actual']
                    params[param_map.get(key, key)] = value
                if wrapped and wrapper.get('resistance_parameter'):
                    key = wrapper['resistance_parameter']
                    cdf_name = wrapper.get('resistance_cdf') or key
                    derived = read.get('derived_values', {}).get(cdf_name)
                    if derived is not None and not read.get('callback_errors'):
                        params[key] = derived
                    elif b.get('resistance_model') and {'l','w'} <= set(transfer):
                        from .resistors import sheet_resistance
                        params[key] = sheet_resistance(float(transfer['l']), float(transfer['w']), b['resistance_model'])
            wanted=['0' if v=='gnd!' else v for v in wanted]
            if a['model']!=model or a['nets']!=wanted:
                raise RuntimeError('Native netlist model/nets mismatch '+cell+'/'+inst['name']+': '+str(a))
            for key,value in params.items():
                if key not in a['parameters']:
                    raise RuntimeError('Native netlist dropped parameter '+cell+'/'+inst['name']+'/'+key)
                rendered=a['parameters'][key]
                try:
                    lhs=_evaluate(rendered, actual_scope);rhs=_evaluate(value, scope)
                    equal=abs(lhs-rhs)<=max(abs(rhs)*1e-9,1e-30)
                except (ValueError,TypeError,KeyError,SyntaxError):
                    equal=cdfprobe.equal(value, rendered)
                if not equal:
                    raise RuntimeError('Native netlist parameter differs '+cell+'/'+inst['name']+'/'+key+': '+str(value)+' -> '+rendered)
            total+=1
    return {'instances':total,'models_nodes_parameters_match':True,'path':str(path)}


def prepare_workspace(receipt, profile=None, output_dir=None, workspace=None, library_path=None):
    """Create a self-contained, read-only GUI entry without editing shared cds.lib.

    For a moved OA library pass its new path, a destination PDK workspace and
    destination runtime profile. This prepares access; it does not requalify PDKs.
    """
    import shlex
    receipt_file=Path(receipt).resolve() if isinstance(receipt,(str,Path)) else None
    if receipt_file:
        receipt=receiptio.load(receipt_file)
    target=receipt['target']
    if receipt.get('status')!='verified':
        raise ValueError('Only a verified native receipt can produce a GUI entry')
    profile=load_profile(profile, fallback=receipt.get('profile'))
    source=workspace_mapping(workspace or _recorded_workspace(receipt))
    libpath=Path(library_path or target['library_path']).resolve()
    if not source.is_file() or not (libpath/'cdsinfo.tag').is_file():
        raise ValueError('Destination workspace cds.lib or private OA library is unavailable')
    if output_dir is None:
        if receipt_file is None:
            raise ValueError('output_dir is required for an in-memory receipt')
        output_dir=receipt_file.parent/'workspace'
    folder=Path(output_dir).resolve();folder.mkdir(parents=True,exist_ok=True)
    mapping=folder/'cds.lib';script=folder/'open.il';launcher=folder/'open-virtuoso.sh'
    define='' if cds_libraries(source).get(_name(target['library']))==str(libpath) else 'DEFINE '+_name(target['library'])+' '+sq(libpath)+'\n'
    files={mapping:'INCLUDE '+sq(source)+'\n'+define}
    files[script]='''procedure(vcoOpenGenerated()
 let((w)
  w=deOpenCellView(%s %s "schematic" "schematic" nil "r")
  unless(w error("Could not open generated private schematic"))
  printf("VCO_STUDIO_OPEN %%L\\n" w)
 ))
hiEnqueueCmd("vcoOpenGenerated()")
''' % (sq(target['library']),sq(target['cell']))
    lines=['#!/bin/bash','set -e','if [[ -z "${DISPLAY:-}" ]]; then printf "Set DISPLAY to your existing desktop before opening Virtuoso.\\n" >&2; exit 2; fi','vco_cds_set=${CDS_LIC_FILE+x}','vco_cds=${CDS_LIC_FILE-}','vco_lm_set=${LM_LICENSE_FILE+x}','vco_lm=${LM_LICENSE_FILE-}']
    if profile.get('environment_script'):
        lines.append('source '+shlex.quote(profile['environment_script']))
    lines+=['vco_restore_var() { printf -v "$1" %s "$2"; export "$1"; }', 'if [[ "$vco_cds_set" == x ]]; then vco_restore_var CDS_LIC_FILE "$vco_cds"; fi','if [[ "$vco_lm_set" == x ]]; then vco_restore_var LM_LICENSE_FILE "$vco_lm"; fi','export CDS_LOAD_ENV=CWD']
    if receipt.get('flux_inductors'):
        # Virtuoso displays CDF default values on interpreted labels in Analog mode.
        lines.append('export CDS_Netlisting_Mode="${CDS_Netlisting_Mode:-Analog}"')
    if profile.get('prepend_path'):
        lines.append('export PATH='+shlex.quote(':'.join(profile['prepend_path']))+':"$PATH"')
    lines+=['for vco_var in ${!CDS_MPS_@}; do unset "$vco_var"; done','unset CDS_LIB_PATH CDS_LOAD_PATH','cd '+shlex.quote(str(folder)),'exec '+shlex.join([profile['virtuoso'],'-nocdsinit','-cdslib',str(mapping),'-restore',str(script),'-log',str(folder/'gui.log')])]
    files[launcher]='\n'.join(lines)+'\n'
    for path,content in files.items():
        if path.exists():
            if path.read_text()!=content:
                raise FileExistsError('Refusing to overwrite existing workspace entry '+str(path))
        else:
            with path.open('x') as stream:stream.write(content)
    return {'workspace':str(folder),'cds_lib':str(mapping),'open_command':'bash '+shlex.quote(str(launcher)),'mode':'read-only','library_path':str(libpath),'migration_note':'External PDK/model dependencies are not copied; regenerate and verify after a technology change.'}


def main(argv=None):
    import argparse
    parser=argparse.ArgumentParser(prog='launch native', description='Private OA export and standalone Virtuoso entry')
    commands=parser.add_subparsers(dest='command',required=True)
    c=commands.add_parser('export');c.add_argument('generated');c.add_argument('--library',help='target library (default: the project work library, launch worklib set)');c.add_argument('--cell',required=True);c.add_argument('--workspace');c.add_argument('--output',required=True);c.add_argument('--profile');c.add_argument('--execute',action='store_true')
    c.add_argument('--decap-from', '--layout-receipt', dest='decap_from',
                   help='Layout receipt for the DECAP and Flux geometry: the layout tool\'s interface.json '
                        '(vco.interface.v1; also used as --interface when that is not given) or a standalone DECAP receipt')
    c.add_argument('--hierarchy', choices=('flat', 'split'), help='Override generated design packaging')
    c.add_argument('--interface', help='Layout-gen interface.json for split export')
    c.add_argument('--flux-interface', help='Flux interface to cross-check the delivered Active section')
    c.add_argument('--snp', help='Passive_TOP Touchstone file (may be omitted)')
    c.add_argument('--segmented-fit', help='Optional fmp segmented-leg model.json')
    c.add_argument('--magnet-views', choices=('ideal', 'nport', 'em', 'fit', 'em_fit', 'quick', 'both', 'all'),
                   help='per-magnet schematic_nport / schematic_fit / schematic_quick + config_magnet_nport / '
                        'config_magnet_fit / config_magnet_quick from the project simulation.passive_model (both = nport '
                        '+ fit, all = the three; docs/PASSIVE.md); flat or logical split, no interface')
    c.add_argument('--no-layout', action='store_true', help='split: logical split without physical layout')
    c.add_argument('--no-cdf-preflight', action='store_true',
                   help='skip the PDK CDF preflight (escape when its Virtuoso probe cannot run); recorded as a warning')
    c.add_argument('--overwrite', action='store_true', help='export into an existing library of the workspace: replace '
                   'cells of the same names (default: refuse them)')
    c.add_argument('--keep-unused', action='store_true', help='leave the cells of the previous export that the design no '
                   'longer uses in the library (default: moved to <output>/unused-cells)')
    c=commands.add_parser('check', help='compare every instance pin of a generated design in its library, as it is on '
                          'disk, and restore connections a Virtuoso session dropped')
    c.add_argument('--workspace', required=True, help='folder of the cds.lib, or the cds.lib file')
    c.add_argument('--library', required=True)
    c.add_argument('--cell', required=True, help='top cell of the generated design')
    c.add_argument('--output', required=True, help='new folder for the worker files')
    c.add_argument('--no-repair', action='store_true', help='report only')
    c.add_argument('--profile')
    c=commands.add_parser('netlist-post')
    c.add_argument('receipt')
    c.add_argument('--interface', required=True, help='Interface with Active extraction and Passive nport identities')
    c.add_argument('--output', required=True, help='new folder: status.json, netlist-post.json, the netlister\'s run '
                   '(netlist-worker/) and the netlist as a device under test (post_netlist/: dut.scs, post.json)')
    c.add_argument('--extraction', metavar='JSON', help='extract_list.json of the extraction tool: who extracted, from '
                   'which geometry and at which parasitic corner, recorded in post.json')
    c.add_argument('--leg-caps', metavar='JSON', help='capacitance between the coil legs and the Active metal under them '
                   '(vco.layout.leg_over_active.v1 of the layout generator), added to the extracted Active cell; refused when it '
                   'is of another layout')
    c.add_argument('--dry-run', action='store_true', help='Validate the frozen interface, views and models offline')
    c=commands.add_parser('workspace');c.add_argument('receipt');c.add_argument('--output');c.add_argument('--workspace');c.add_argument('--library-path');c.add_argument('--profile')
    args=parser.parse_args(argv)
    if args.command=='export':
        generated=Path(args.generated);graph=json.loads((generated/'graph.json').read_text());binding=json.loads((generated/'binding.json').read_text())
        from .pdkreg import workspace_of
        from . import worklib
        project_file=generated/'project.json'
        wl=worklib.from_project(json.loads(project_file.read_text()) if project_file.is_file() else {})
        library=args.library or (wl or {}).get('library')
        if not library:
            raise ValueError('no target library: give --library, or set the project work library (launch worklib set)')
        into_wl=bool(wl) and library==wl['library']
        target={'library':library,'cell':args.cell,'workspace':args.workspace or (wl['workspace'] if into_wl else None) or workspace_of(binding)}
        if into_wl and Path(target['workspace']).resolve()==Path(wl['workspace']).resolve():
            target['work_library']=True
        if not target['workspace']:
            raise ValueError('no workspace: give --workspace (or set site pdk_workspaces.<pdk>)')
        if args.profile:target['profile']=args.profile
        if args.overwrite:target['overwrite']=True
        if args.keep_unused:target['keep_unused']=True
        from . import artifacts
        from .toolstatus import Run
        # contract v1.5: <output>/status.json with heartbeat; SIGTERM or <output>/control/cancel cancels (exit 3)
        with artifacts.Recorder(args.output) as made, \
                Run(args.output,'native export',stages=[('native_export','Native schematic export','schematic','export')]) as run:
            made.run=run
            run.stage('native_export','running',execute=bool(args.execute))
            result=export_generated(generated,target,args.output,args.execute,decap_from=args.decap_from,
                                    hierarchy=args.hierarchy, interface=args.interface, snp=args.snp,
                                    segmented_fit=args.segmented_fit, flux_interface=args.flux_interface,
                                    magnet_views=args.magnet_views, no_layout=args.no_layout,
                                    no_cdf_preflight=args.no_cdf_preflight)
            run.stage('native_export','done',status=result.get('status'))
            receipt=Path(args.output)/'native-receipt.json'
            run.output(receipt=receipt if receipt.is_file() else None)
            if args.execute:
                _record_export(made,receipt,generated,args)
    elif args.command == 'check':
        import sys
        from . import libcheck
        libpath = existing_library(args.workspace, args.library)
        if not libpath:
            raise ValueError('no library %s in %s' % (args.library, args.workspace))
        result = libcheck.check({'workspace': args.workspace, 'library': args.library, 'library_path': libpath,
                                 'cell': args.cell}, Path(args.output).resolve(), repair=not args.no_repair,
                                profile=load_profile(args.profile))
        for level, text in libcheck.lines(result):
            print('%s: %s' % (level, text), file=sys.stderr)
    elif args.command == 'netlist-post':
        # an invalid input raises ValueError: `launch native` prints the JSON error of every command, exit 2
        if args.dry_run:
            result = netlist_post(args.receipt, args.interface, args.output, dry_run=True, leg_caps=args.leg_caps)
        else:
            from . import artifacts
            from .toolstatus import Run
            output = Path(args.output).resolve()
            if output.exists() and any(output.iterdir()):
                raise FileExistsError('netlist-post writes into a new folder; %s is not empty' % output)
            stages = [('netlist_post', 'Post-layout netlist (config_post)', 'sim', 'netlist')]
            with artifacts.Recorder(output) as made, Run(output, 'native netlist-post', stages=stages) as run:
                made.run = run
                run.stage('netlist_post', 'running')
                result = netlist_post(args.receipt, args.interface, output, extraction=args.extraction, leg_caps=args.leg_caps)
                run.stage('netlist_post', 'done', status=result['status'])
                package = result['package']
                run.output(receipt=output / 'netlist-post.json', netlist=result['path'],
                           post_netlist=package.get('folder'))
                _record_post(made, result)
    else:
        result=prepare_workspace(args.receipt,args.profile,args.output,args.workspace,args.library_path)
    print(json.dumps(result,indent=2,ensure_ascii=False))
    refresh=(result.get('virtuoso_refresh') or {}) if isinstance(result,dict) else {}
    if refresh.get('replaced'):
        import sys
        print('Note: '+refresh['note'],file=sys.stderr)
    if args.command=='check' and result['status'] not in ('ok','repaired'):
        return 1



# ---------------------------------------------------------------- layout-driven export (schematic.py)

def _f(v):
    return '%.6g' % float(v)


def _pt(p):
    return 'list(%s %s)' % (_f(p[0]), _f(p[1]))


def _symbol_body(lib, cell, sym, ports):
    import math as _m
    b = 'cv=dbOpenCellViewByType(%s %s "symbol" "schematicSymbol" "w")\nunless(cv error("Cannot create symbol %s"))\n' % (sq(lib), sq(cell), cell)
    xs, ys = [], []
    for sh in sym['shapes']:
        layer = sh.get('layer', 'device')
        lpp = 'list(%s "drawing")' % sq(layer if layer in ('device', 'instance', 'pin') else 'device')
        if sh['t'] == 'line':
            b += 'dbCreateLine(cv %s list(%s))\n' % (lpp, ' '.join(_pt(p) for p in sh['pts']))
            xs += [p[0] for p in sh['pts']]; ys += [p[1] for p in sh['pts']]
        elif sh['t'] == 'poly':
            b += 'dbCreatePolygon(cv %s list(%s))\n' % (lpp, ' '.join(_pt(p) for p in sh['pts']))
            xs += [p[0] for p in sh['pts']]; ys += [p[1] for p in sh['pts']]
        elif sh['t'] == 'rect':
            x0, y0, x1, y1 = sh['box']
            b += 'dbCreateRect(cv %s list(%s %s))\n' % (lpp, _pt((min(x0, x1), min(y0, y1))), _pt((max(x0, x1), max(y0, y1))))
            xs += [x0, x1]; ys += [y0, y1]
        elif sh['t'] == 'ellipse':
            x0, y0, x1, y1 = sh['box']
            b += 'dbCreateEllipse(cv %s list(%s %s))\n' % (lpp, _pt((min(x0, x1), min(y0, y1))), _pt((max(x0, x1), max(y0, y1))))
        elif sh['t'] == 'arc':
            x0, y0, x1, y1 = sh['box']
            cx, cy, rx, ry = (x0 + x1) / 2, (y0 + y1) / 2, abs(x1 - x0) / 2, abs(y1 - y0) / 2
            pts = [(cx + rx * _m.cos(_m.radians(sh['start'] + (sh['stop'] - sh['start']) * k / 12)),
                    cy + ry * _m.sin(_m.radians(sh['start'] + (sh['stop'] - sh['start']) * k / 12))) for k in range(13)]
            b += 'dbCreateLine(cv %s list(%s))\n' % (lpp, ' '.join(_pt(p) for p in pts))
        elif sh['t'] == 'label':
            text = sh['text']
            purpose = 'drawing' if sh.get('label_type') == 'ILLabel' else 'label'
            layer = 'annotate' if text.startswith('[@') and layer != 'instance' else layer
            if text == '[@instanceName]':
                layer = 'instance'
            b += 'l=dbCreateLabel(cv list(%s %s) %s %s %s %s "stick" %s)\n' % (sq(layer), sq(purpose), _pt(sh['xy']), sq(text), sq(sh.get('just', 'centerCenter')), sq(sh.get('orient', 'R0')), _f(sh.get('h', 0.0625)))
            if sh.get('label_type') == 'ILLabel':
                b += 'l~>labelType="ILLabel"\n'
            elif text.startswith('[@'):
                b += 'l~>labelType="NLPLabel"\n'
    for port in ports:
        name = port['name']
        x, y = sym['pins'][name]
        xs.append(x); ys.append(y)
        b += 'n=dbCreateNet(cv %s)\ntm=dbCreateTerm(n %s %s)\nf=dbCreateRect(cv list("pin" "drawing") list(%s %s))\ndbCreatePin(n f %s)\n' % (
            sq(name), sq(name), sq(port.get('direction', 'inputOutput')), _pt((x - 0.025, y - 0.025)), _pt((x + 0.025, y + 0.025)), sq(name))
    if xs:
        x0, y0, x1, y1 = sym.get('instance_box', [min(xs), min(ys), max(xs), max(ys)])
        b += 'dbCreateRect(cv list("instance" "drawing") list(%s %s))\n' % (_pt((x0, y0)), _pt((x1, y1)))
    b += 'dbReplaceProp(cv "instNamePrefix" "string" "I")\nunless(dbSave(cv) error("Symbol save failed %s"))\ndbClose(cv)\n' % cell
    return b


CONFIGS = {'config_ideal': 'schematic_ideal', 'config_fit': 'schematic_fit'}
STOP_VIEWS = ('spectre', 'veriloga')


def _flux_cdf(lib, cell, graph):
    cdf = graph['flux_inductor']['cdf']
    body = 'cdf=cdfCreateBaseCellCDF(ddGetObj(%s %s))\n' % (sq(lib), sq(cell))
    for param in cdf:
        parse = 'yes' if param['numeric'] else 'no'
        body += ('cdfCreateParam(cdf ?name %s ?prompt %s ?type "string" ?defValue %s '
                 '?display "t" ?editable %s ?parseAsCEL %s ?parseAsNumber %s)\n') % (
            sq(_name(param['name'])), sq(param['group'] + ' / ' + param['prompt']), sq(param['default']),
            sq('t' if param['editable'] else 'nil'), sq(parse), sq(parse))
    labels = ' '.join(p['name'] for p in cdf if p['label'])
    terms = ' '.join("'" + p['name'] for p in graph['ports'])
    body += 'cdf->paramLabelSet=%s\ncdf->paramDisplayMode="parameter"\ncdf->termDisplayMode="none"\n' % sq(labels)
    body += ("cdf->simInfo=list(nil 'spectre list(nil 'termOrder list(%s)))\n" % terms)
    return body + 'unless(cdfSaveCDF(cdf) error("CDF save failed %s"))\n' % cell


def _config_expectations(lib, top, configs, split=False, ideal_fit_cells=(), cell_bindings=None):
    """{config: {'top', 'view_list', 'stop_list', 'bindings': {cell: view}}}: what each config view is written with
    (``_config_script``) and what its saved bindings must read back as (symcheck.read_configs)."""
    out = {}
    for config, selected in configs.items():
        if split:
            bindings = [(top + '_PASSIVE', selected)]
            if selected == 'schematic_fit':
                bindings.extend((cell, 'schematic_ideal') for cell in ideal_fit_cells)
            if config == 'config_post':
                bindings.append((top + '_ACTIVE', 'av_extracted'))
        else:
            bindings = []
        bindings.extend((cell_bindings or {}).get(config, ()))
        out[config] = {'library': lib, 'top': [lib, top, 'schematic'],
                       'view_list': [selected, 'spectre', 'cmos_sch', 'schematic', 'veriloga'],
                       'stop_list': list(STOP_VIEWS), 'bindings': dict(bindings)}
    return out


def _config_script(lib, top, configs, split=False, ideal_fit_cells=(), cell_bindings=None):
    body = ''
    for config, want in _config_expectations(lib, top, configs, split, ideal_fit_cells, cell_bindings).items():
        views = ' '.join(want['view_list'])
        body += ('cfg=hdbOpen(%s %s %s "w")\nunless(cfg error("Cannot open config %s"))\n'
                 'hdbSetTopCellViewName(cfg %s %s "schematic")\n'
                 'hdbSetDefaultViewListString(cfg %s)\nhdbSetDefaultStopListString(cfg %s)\n') % (
            sq(lib), sq(top), sq(config), config, sq(lib), sq(top), sq(views), sq(' '.join(STOP_VIEWS)))
        for cell, view in want['bindings'].items():
            body += ("hdbSetObjBindRule(cfg list(list(%s %s nil nil)) "
                     "list('hdbcBindingRule list(nil nil %s)))\n") % (sq(lib), sq(cell), sq(view))
        body += ('unless(hdbSave(cfg) error("Config save failed %s"))\nhdbClose(cfg)\n'
                 'cfg=hdbOpen(%s %s %s "r")\n'
                 'unless(cfg && hdbGetDefaultViewListString(cfg)==%s error("Config readback failed %s"))\n'
                 'hdbClose(cfg)\n') % (config, sq(lib), sq(top), sq(config), sq(views), config)
    return body


def _copy_view(lib, cell, source, destination):
    return ('cv=dbOpenCellViewByType(%s %s %s "" "r")\n'
            'unless(cv error("Missing source view %s"))\n'
            'alternate=dbCopyCellView(cv %s %s %s nil nil t)\n'
            'unless(alternate error("Cannot create %s"))\n'
            'dbClose(alternate)\ndbClose(cv)\n') % (
                sq(lib), sq(cell), sq(source), source, sq(lib), sq(cell), sq(destination), destination)


def _view_pins(ports, x=-4):
    body = 'pinm=dbOpenCellViewByType("basic" "iopin" "symbol" "" "r")\n'
    for index, port in enumerate(ports):
        body += 'unless(schCreatePin(cv pinm %s "inputOutput" nil %s "R0") error("Cannot create pin"))\n' % (
            sq(port), _pt((x, -index * 0.5)))
    return body


def _spectre_string(value):
    return json.dumps(str(value), ensure_ascii=False)


# Contract §16: wide-grid Flux Touchstone read with Spectre's own data (no BroadbandSPICE fit, which drops Q 4-20 %).
NPORT_READ = (('interp', 'linear'), ('causality', 'fmax'), ('thermalnoise', 'yes'))
# a native export before thermalnoise was written (frozen hz-v5b / cb-v4b, netlist-post of their OA) still verifies:
# interp / causality are required, thermalnoise (Spectre's default yes) when present must be yes
NPORT_READ_REQUIRED = (('interp', 'linear'), ('causality', 'fmax'))


def _nport_view(lib, cell, split, snp, *, view='schematic_nport', kept_ports=None, extra_pins=()):
    """An arbitrary-size Spectre primitive with two terminals per ordered port."""
    from .schematic import symbol_box
    model = cell + ('_SNP' if kept_ports is None else '_SNP_OPEN')
    pins = split['nport_order']
    order = pins if kept_ports is None else kept_ports
    from .split_schematic import nport_term_order
    terms = nport_term_order(order)
    # ansSpectreCompPrim emits the file property literally. Store a Spectre string token.
    file_value = _spectre_string(_spectre_string(snp))
    sym = symbol_box(model, {n: ('L' if n in order else 'R', i // 2) for i, n in enumerate(terms)}, w=2.0)
    body = _symbol_body(lib, model, sym, [{'name': n} for n in terms])
    body += _copy_view(lib, model, 'symbol', 'spectre')
    body += ('cdf=cdfCreateBaseCellCDF(ddGetObj(%s %s))\n'
             'cdfCreateParam(cdf ?name "file" ?prompt "Touchstone file" ?type "string" ?defValue %s)\n'
             + ''.join('cdfCreateParam(cdf ?name "%s" ?prompt "%s" ?type "string" ?defValue "%s")\n' % (k, k, v)
                       for k, v in NPORT_READ) +
             "cdf->simInfo=list(nil 'spectre list(nil 'netlistProcedure 'ansSpectreCompPrim "
             "'componentName \"nport\" 'termOrder list(%s) 'instParameters '(file %s)))\n"
             'unless(cdfSaveCDF(cdf) error("Cannot save nport CDF"))\n') % (
                sq(lib), sq(model), file_value, ' '.join(sq(n) for n in terms),
                ' '.join(k for k, _ in NPORT_READ))
    body += ('cv=dbOpenCellViewByType(%s %s %s "schematic" "w")\n'
             'm=dbOpenCellViewByType(%s %s "symbol" "" "r")\n'
             'i=dbCreateInst(cv m "EM" list(0 0) "R0")\n'
             'unless(i error("Cannot place the Passive nport"))\n'
             'dbReplaceProp(i "file" "string" %s)\n') % (
                sq(lib), sq(cell), sq(view), sq(lib), sq(model), file_value)
    body += ''.join('dbReplaceProp(i "%s" "string" "%s")\n' % (k, v) for k, v in NPORT_READ)
    for name, xy in sym['pins'].items():
        net = name if name in order else (split['nport_reference'] or 'gnd!')
        end = (xy[0] + (-0.375 if name in order else 0.375), xy[1])
        body += ('w=car(schCreateWire(cv "draw" "full" list(%s %s) 0.0625 0.0625 0.0))\n'
                 'schCreateWireLabel(cv w %s %s "lowerLeft" "R0" "stick" 0.0625 nil)\n') % (
                    _pt(xy), _pt(end), _pt(end), sq(net))
    body += _view_pins(pins + ([split['nport_reference']] if split['nport_reference'] else []) + list(extra_pins))
    return body + 'schCheck(cv)\nunless(dbSave(cv) error("Cannot save nport view"))\ndbClose(cv)\n'


def _active_scopes(folder, target, packaged, mapping, native_cdl):
    """Emit complete, independently usable native CDL for each Active scope."""
    from .common import write_json
    active = next(g for g in packaged['subcircuits'] if g['name'] == 'ACTIVE')
    defs = {g['name']: g for g in packaged['subcircuits']}
    cdl = Path(native_cdl).read_text()
    blocks = {m[1]: m[0] for m in re.finditer(r'^\.SUBCKT\s+(\S+)[^\n]*\n.*?^\.ENDS[^\n]*\n',
                                             cdl, re.M | re.I | re.S)}
    scopes = folder / 'active-cdl'
    scopes.mkdir()
    def closure(g):
        yield g['name']
        for i in g['instances']:
            if i['role'] == 'subckt':
                yield from closure(defs[i['master']])
    modules = []
    for name in dict.fromkeys(closure(active)):
        cell = mapping[name]
        path = scopes / (cell + '.cdl')
        path.write_text(''.join(blocks[mapping[k]] + '\n' for k in reversed(list(dict.fromkeys(closure(defs[name]))))))
        modules.append({'cell': cell, 'scope': 'active_top' if name == 'ACTIVE' else 'module',
                        'cdl': str(path)})
    index = folder / 'active-cells.json'
    # ds.active_cells.v1 (docs/INTERFACE_V1.md "Active cells"; data/schemas/ds.active_cells.v1.schema.json)
    write_json(index, {'schema': 'ds.active_cells.v1', 'lib': target['library'], 'top': mapping['ACTIVE'], 'modules': modules,
                       'hcells': sorted(m['cell'] for m in modules), 'cdl': modules[0]['cdl'],
                       'sim_subckt': mapping['ACTIVE']})
    return str(index)


def _segmented_fit_script(fmp, lib, cell, split, model_path, cds_lib):
    if not fmp or not Path(fmp).is_file():
        raise ValueError('Segmented fit requires site tools.fmp with segleg-cell support')
    model = json.loads(Path(model_path).read_text())
    order = split['nport_order']
    ref = split['nport_reference']
    if model['terminals'] != order + ['SUB'] or not ref:
        raise ValueError('Segmented model terminals differ from the ordered Passive interface and reference')
    cmd = [str(fmp), 'segleg-cell', '--library', lib, '--cell', cell, '--model', model_path,
           '--view', 'schematic_fit', '--term', ref + '=SUB', '--cds-lib', str(cds_lib),
           '--dry-run', '--no-netlist-check']
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=60, check=False,
                          env=dict(os.environ, PYTHONDONTWRITEBYTECODE='1'))
    if proc.returncode:
        raise RuntimeError('fmp segleg-cell failed: ' + proc.stderr.strip())
    return json.loads(proc.stdout)['skill_text']


def _fit_template_script(fmp, lib, cell, flux, cds_lib):
    """Wrap an fmp-owned template so SUB stays inside the layout-compatible cell."""
    from .schematic import symbol_box

    model = cell + '_fmp'
    structure = flux['fit_structure']
    argv = [str(fmp), 'views', '--library', lib, '--cell', model, '--structure', structure,
            '--cds-lib', str(cds_lib), '--view', 'schematic_template', '--dry-run', '--no-netlist-check']
    for option, value in flux['fit_options'].items():
        argv += ['--option', '%s=%d' % (option, value)]
    proc = subprocess.run(argv, capture_output=True, text=True, timeout=60, check=False,
                          env=dict(os.environ, PYTHONDONTWRITEBYTECODE='1'))
    if proc.returncode:
        raise RuntimeError('fmp views failed for %s: %s' % (cell, proc.stderr.strip() or proc.stdout.strip()))
    report = json.loads(proc.stdout)
    view = report['views']['schematic_template']
    if (report['cell'], report['topology'], view['kind']) != (model, flux['topology'], 'template'):
        raise RuntimeError('Unexpected fmp model for ' + cell)
    ground = flux.get('ground_port') if flux.get('ground_port') in flux['ports'] else None
    ports = flux['ports']
    fit_port_map = flux.get('fit_port_map') or {port: port for port in ports if port != ground}
    model_ports = [*fit_port_map, 'SUB']
    symbols = symbol_box(model, {port: ('L', index) for index, port in enumerate(model_ports)})
    body = _symbol_body(lib, model, symbols, [{'name': port} for port in model_ports])
    body += view['skill_text']
    body += _copy_view(lib, model, 'schematic_template', 'schematic')
    body += ('cv=dbOpenCellViewByType(%s %s "schematic_fit" "schematic" "w")\n'
             'unless(cv error("Cannot open fit wrapper"))\n'
             'm=dbOpenCellViewByType(%s %s "symbol" "" "r")\n'
             'i=dbCreateInst(cv m "MODEL" list(0 0) "R0")\n'
             'unless(i error("Cannot place fmp model"))\n'
             'dbClose(m)\n') % (sq(lib), sq(cell), sq(lib), sq(model))
    for port in model_ports:
        # fmp: PGS / ring were fixed ground pins at the SUB reference in EMX -> SUB goes to the shield's ground
        # (the cell's GND pin); an unshielded coil keeps SUB on the global ground (EMX stack-bottom reference)
        body += 'fmpStub(cv i %s %s)\n' % (sq(port), sq((ground or 'gnd!') if port == 'SUB' else fit_port_map[port]))
    body += _view_pins(ports, x=-5)
    body += ('dbReplaceProp(cv "fmpGeneratedFor" "string" %s)\n'
             'schCheck(cv)\nunless(dbSave(cv) error("Cannot save fit wrapper"))\ndbClose(cv)\n') % sq(cell)
    return body


def _magnet_nport_script(lib, cell, model, cell_ports):
    """Per-magnet ``schematic_nport`` (docs/PASSIVE.md "Electrical model"): the DS Spectre nport primitive
    ``<cell>_SNP`` (interp=linear causality=fmax, as the DS pre-simulation), t_k on the cell pin of the k-th
    Touchstone port, every reference on the cell's GND (shielded) else gnd! (EMX stack bottom). Cell pins the
    Touchstone does not have (a centre tap that is not brought out) stay open."""
    ground = 'GND' if 'GND' in cell_ports else None
    roles = list(model['port_roles'])
    extra = [p for p in cell_ports if p not in roles and p != ground]
    return _nport_view(lib, cell, {'nport_order': roles, 'nport_reference': ground}, model['touchstone'],
                       extra_pins=extra)


def _magnet_fit_script(fmp, lib, cell, model, cell_ports, cds_lib, view='schematic_fit', suffix='_FIT'):
    """Per-magnet ``schematic_fit`` (``schematic_quick`` with suffix ``_QM`` for the quick model): fmp segleg-cell
    builds the helper cell ``<cell><suffix>`` (symbol + schematic of the element model, pins = model terminals) and
    a DS wrapper in the magnet cell places it: SUB on the cell's GND (shielded) else gnd!, the other terminals on
    the same-name pins; pins the model lacks stay open."""
    helper = cell + suffix
    argv = [str(fmp), 'segleg-cell', '--model', model['model_json'], '--library', lib, '--cell', helper,
            '--cds-lib', str(cds_lib), '--dry-run', '--no-netlist-check']
    proc = subprocess.run(argv, capture_output=True, text=True, timeout=120, check=False,
                          cwd=str(Path(fmp).resolve().parent.parent), env=dict(os.environ, PYTHONDONTWRITEBYTECODE='1'))
    if proc.returncode:
        raise RuntimeError('fmp segleg-cell failed for %s: %s' % (cell, proc.stderr.strip() or proc.stdout.strip()))
    body = json.loads(proc.stdout)['skill_text']
    ground = 'GND' if 'GND' in cell_ports else None
    terms = list(model['terminals'])
    body += ('cv=dbOpenCellViewByType(%s %s %s "schematic" "w")\n'
             'unless(cv error("Cannot open magnet model wrapper"))\n'
             'm=dbOpenCellViewByType(%s %s "symbol" "" "r")\n'
             'unless(m error("Missing %s symbol"))\n'
             'i=dbCreateInst(cv m "MODEL" list(0 0) "R0")\n'
             'unless(i error("Cannot place magnet fit model"))\n'
             'dbClose(m)\n') % (sq(lib), sq(cell), sq(view), sq(lib), sq(helper), helper)
    if 'fmpStub' not in body:
        raise RuntimeError('fmp segleg-cell SKILL has no fmpStub helper')
    for t in terms:
        body += 'fmpStub(cv i %s %s)\n' % (sq(t), sq((ground or 'gnd!') if t == 'SUB' else t))
    body += _view_pins(cell_ports, x=-5)
    body += ('dbReplaceProp(cv "dsMagnetModel" "string" %s)\n'
             'schCheck(cv)\nunless(dbSave(cv) error("Cannot save magnet fit wrapper"))\ndbClose(cv)\n') % sq(model['subckt'])
    return body


ANALOGLIB_NPORT_MAX = 4


def _fmp_magnet_view(tool, which, lib, cell, model, cell_ports, cds_lib, cls):
    """(skill_text, writer) of fmp's own view writer for a magnet cell (fmp ds-views 7b5ea0d: ``views --snp
    --reference gnd! --open-pin``, ``segleg-cell --view``, ``quick-cell --view``), or (None, None) when the fmp in use
    does not have it (the DS writers are the fallback). Reference: the cell's GND pin when shielded, else gnd!;
    cell pins the model lacks are open pins."""
    feature = {'nport': 'views_ref', 'fit': 'segleg_ref', 'quick': 'quick_cell'}[which]
    if not tool.get(feature) or (which == 'quick' and not model.get('result')):
        return None, None
    if which == 'nport' and not tool.get('nport_read') and len(model['port_roles']) > ANALOGLIB_NPORT_MAX:
        # an fmp without --nport-read places analogLib n<N>port; IC618 analogLib has n1port .. n4port only
        return None, 'ds nport primitive (analogLib has n1port..n%dport only)' % ANALOGLIB_NPORT_MAX
    ground = 'GND' if 'GND' in cell_ports else None
    roles = list(model['port_roles'])
    opens = [p for p in cell_ports if p not in roles and p != ground]
    tail = sum((['--open-pin', p] for p in opens), []) + ['--cds-lib', str(cds_lib), '--dry-run', '--no-netlist-check']
    if which == 'nport':
        # the structure only names fmp's topology; the nport view is the Touchstone (columns = snp-ports, by name)
        argv = ['views', '--library', lib, '--cell', cell,
                '--structure', 'coplanar_transformer' if cls == 'transformer' else 'differential_inductor',
                '--view', 'schematic_nport', '--snp', model['touchstone'], '--snp-ports', ','.join(roles),
                '--reference', ground or 'gnd!']
        writer = 'fmp views --snp'
        if tool.get('nport_read'):
            # fmp 4694b6c: the Spectre nport primitive for every port count, read like the DS / Passive nport
            argv += ['--nport-read', ' '.join('%s=%s' % kv for kv in NPORT_READ)]
            writer += ' --nport-read'
    elif which == 'fit':
        argv = ['segleg-cell', '--model', model['model_json'], '--library', lib, '--cell', cell, '--view', 'schematic_fit']
        writer = 'fmp segleg-cell --view'
    else:
        argv = ['quick-cell', '--result', model['result'], '--library', lib, '--cell', cell, '--view', 'schematic_quick']
        writer = 'fmp quick-cell --view'
    if which != 'nport':
        argv += ['--term', 'GND=SUB'] if ground else ['--reference', 'gnd!']
    proc = subprocess.run([tool['script'], *map(str, argv + tail)], capture_output=True, text=True, timeout=120,
                          check=False, cwd=tool['root'], env=dict(os.environ, PYTHONDONTWRITEBYTECODE='1'))
    if proc.returncode:
        raise RuntimeError('%s failed for %s: %s' % (writer, cell, proc.stderr.strip()[-600:] or proc.stdout.strip()[-600:]))
    doc = json.loads(proc.stdout)
    text = doc.get('skill_text') or ((doc.get('views') or {}).get('schematic_nport') or {}).get('skill_text')
    if not text:
        raise RuntimeError('%s gave no SKILL for %s' % (writer, cell))
    return text, writer


def _subckt_blocks(text):
    blocks = {}
    for m in re.finditer(r'^subckt\s+(\S+)[^\n]*\n.*?^ends\b[^\n]*\n', text, re.M | re.S):
        blocks[m[1]] = m[0]
    return blocks


def _magnet_check(path, design, cell, model, cell_ports, freqs, cancel_event=None):
    """Netlist of a config_magnet_* : the magnet cell uses its model view, and its subckt (with the model cells
    it calls) loads in Spectre: SP with a 50-ohm port per Touchstone role (GND / reference on 0) at f0 and 2 f0 (an
    nport: the Touchstone's own samples nearest them), written as Touchstone and compared (differential L / Q) with
    the DS model."""
    freqs = model.get('freqs') or freqs
    from . import site
    from .passive_metrics import snp_metrics
    from .runner import run_bounded, wrap_env
    view = 'schematic_' + design.rsplit('_', 1)[1]
    text = _require_views(path, view, [cell]).replace('\\\n', ' ')
    blocks = _subckt_blocks(text)
    if cell not in blocks:
        raise RuntimeError('No subckt %s in %s' % (cell, path))
    need, todo = [], [cell]
    while todo:
        name = todo.pop()
        if name in need:
            continue
        need.append(name)
        body = blocks[name].split('\n', 1)[1]
        todo += [b for b in blocks if b not in need and re.search(r'\)\s*%s(\s|$)' % re.escape(b), body, re.M)]
    if design.endswith('nport') and not re.search(r'\bnport\b', ''.join(blocks[n] for n in need)):
        raise RuntimeError('No nport in the %s netlist of %s' % (design, cell))
    folder = Path(path).parent / ('magnet-check-' + cell)
    folder.mkdir()
    roles = list(model['port_roles'])
    head = re.search(r'^subckt\s+\S+\s+(.*)$', blocks[cell], re.M)[1].replace('(', ' ').replace(')', ' ').split()
    nodes = ['0' if p == 'GND' else ('n_' + p) for p in head]
    deck = ['simulator lang=spectre', 'global 0'] + [blocks[n] for n in reversed(need)]
    deck.append('X0 (%s) %s' % (' '.join(nodes), cell))
    deck += ['PORT%d (n_%s 0) port r=50 num=%d' % (i, r, i + 1) for i, r in enumerate(roles)]
    deck.append('sp1 sp ports=[%s] values=[%s] file="dut.s%dp" datafmt=touchstone' % (
        ' '.join('PORT%d' % i for i in range(len(roles))), ' '.join('%.10g' % f for f in freqs), len(roles)))
    (folder / 'input.scs').write_text('\n'.join(deck) + '\n')
    solver = site.spectre()
    if not solver:
        raise FileNotFoundError('Spectre is required for the magnet model check')
    command = [str(solver), '-64', 'input.scs', '+mt=1', '-format', 'psfascii', '-raw', 'psf', '+log', 'spectre.log']
    outcome = run_bounded(wrap_env(command, site.cadence_env(), 'native-magnet-sp'), folder, 180,
                          folder / 'stdout.log', cancel_event=cancel_event)
    out = folder / ('dut.s%dp' % len(roles))
    if outcome['exit_code'] or not out.is_file():
        raise RuntimeError('Spectre load of %s (%s) failed: %s' % (cell, design, folder / 'spectre.log'))
    cls = 'transformer' if 'P1' in roles else 'inductor'
    got = snp_metrics(out, roles, cls, freqs)
    res = {'path': str(path), 'cell': cell, 'view': view, 'subckts': need, 'spectre_log': str(folder / 'spectre.log'),
           'metrics': got['points'], 'model_metrics': model.get('metrics')}
    ref = None
    if model.get('scs') and model.get('subckt'):
        # the DS model itself (the subckt circuit.scs uses), same SP: the native view must reproduce it
        rdir = folder / 'ds-model'
        rdir.mkdir()
        text = Path(model['scs']).read_text()
        rdeck = ['simulator lang=spectre', 'global 0', text.strip(),
                 'X0 (%s) %s' % (' '.join('0' if t == 'SUB' else 'n_' + t for t in model['terminals']), model['subckt'])]
        rdeck += [l for l in deck if l.startswith(('PORT', 'sp1 '))]
        (rdir / 'input.scs').write_text('\n'.join(rdeck) + '\n')
        oc = run_bounded(wrap_env(command, site.cadence_env(), 'native-magnet-sp'), rdir, 180, rdir / 'stdout.log',
                         cancel_event=cancel_event)
        rout = rdir / ('dut.s%dp' % len(roles))
        if oc['exit_code'] or not rout.is_file():
            raise RuntimeError('Spectre run of the DS model %s failed: %s' % (model['subckt'], rdir / 'spectre.log'))
        ref = snp_metrics(rout, roles, cls, freqs)['points']
    elif model.get('touchstone'):
        ref = snp_metrics(model['touchstone'], roles, cls, freqs)['points']
    if ref is not None:
        res['ds_metrics'] = ref
        keys = ('L_h', 'Q') if cls == 'inductor' else ('L1_h', 'L2_h', 'Q1', 'Q2')
        res['max_rel_diff'] = max(abs(a[k] - b[k]) / abs(b[k]) for a, b in zip(got['points'], ref) for k in keys
                                  if isinstance(a.get(k), (int, float)) and isinstance(b.get(k), (int, float)) and b[k])
    return res


def _fit_audit_script(lib, cells, out):
    body = 'o=outfile(%s)\n' % sq(out)
    for cell in cells:
        model = cell + '_fmp'
        for name, view, owner_view, owner in (
            (cell, 'schematic_fit', 'schematic_fit', cell),
            (model, 'schematic', 'schematic', model),
            (model + '_eq', 'schematic', 'symbol', model),
        ):
            body += ('owner=dbOpenCellViewByType(%s %s %s "" "r")\n'
                     'unless(owner && dbGetPropByName(owner "fmpGeneratedFor")~>value==%s error("Missing fmp owner %s"))\n'
                     'dbClose(owner)\n'
                     'cv=dbOpenCellViewByType(%s %s %s "" "r")\n'
                     'unless(cv error("Missing fmp view %s"))\n'
                     'foreach(m cv~>markers fprintf(o "MARKER\\t%%s\\t%%s\\t%%L\\n" %s m~>severity m~>msg))\n'
                     'dbClose(cv)\n') % (
                sq(lib), sq(name), sq(owner_view), sq(owner), name, sq(lib), sq(name), sq(view), name, sq(name + '/' + view))
    return body + 'close(o)\n'


def build_script_layout(packaged, layout, binding, target, folder):
    """SKILL for a packaged graph + layout (schematic.build_layout)."""
    from .schematic import _on_segment
    from .schematic_bus import drawing_graph

    packaged = drawing_graph(packaged)
    lib, top = _name(target['library']), _name(target['cell'])
    graphs = _graphs(packaged)
    mapping = {g['name']: (top if g is packaged else top + '_' + _name(g['name'])) for g in graphs}
    libpath, existing = _target_library(target, folder)
    body = (ROOT / 'native/helpers.il').read_text()
    body += cdfprobe.helpers()
    body += _library_header(lib, libpath, list(mapping.values()), existing, target.get('overwrite'))
    body += 'cdfOut=outfile(%s)\n' % sq(Path(folder) / 'cdf-readback.tsv')
    body += 'iopinMaster=dbOpenCellViewByType("basic" "iopin" "symbol" "" "r")\n'
    expected = []
    # symbols first (any order: symbols reference no masters)
    for g in graphs:
        sym = layout['cells'][g['name']]['symbol']
        body += _symbol_body(lib, mapping[g['name']], sym, g['ports'])
    for g in graphs:
        cell = mapping[g['name']]
        lay = layout['cells'][g['name']]['schematic']
        view = 'schematic_ideal' if 'flux_inductor' in g or g.get('kind') == 'passive_top' else 'schematic'
        body += 'cv=dbOpenCellViewByType(%s %s %s "schematic" "w")\nunless(cv error("Cannot create schematic"))\n' % (sq(lib), sq(cell), sq(view))
        byname = {i['name']: i for i in g['instances']}
        if sorted(item['name'] for item in lay['instances']) != sorted(byname):
            raise ValueError('Schematic placement does not cover every instance in ' + g['name'])
        for item in lay['instances']:
            inst = byname[item['name']]
            _name(inst['name'])
            if inst['role'] == 'subckt':
                sub = next(x for x in graphs if x['name'] == inst['master'])
                b = {'library': lib, 'cell': mapping[inst['master']], 'view': 'symbol',
                     'terminals': {p['name']: p['name'] for p in sub.get('ports', [])},
                     'parameter_map': {k: k for k in sub.get('parameters', {})}}
            else:
                b = role_binding(inst, binding)
            nodes = dict(inst.get('nodes', {}))
            if inst['role'] in ('cap', 'res') and 'b' in nodes and 'b' not in b['terminals']:
                nodes.pop('b')      # a 2-terminal PDK passive (no substrate pin) for the graph's p/n/b device
            if set(nodes) != set(b['terminals']):
                raise ValueError('Terminal coverage differs for %s: graph %s, master %s/%s %s (binding roles.%s.terminals)'
                                 % (inst['name'], sorted(nodes), b.get('library'), b.get('cell'), sorted(b['terminals']),
                                    inst.get('binding_role') or inst['role']))
            body += 'master=dbOpenCellViewByType(%s %s %s "" "r")\nunless(master error("Missing bound master"))\ni=dbCreateInst(cv master %s %s %s)\nunless(i error("Cannot create instance"))\n' % (
                sq(b['library']), sq(b['cell']), sq(b.get('view', 'symbol')), sq(inst['name']), _pt(item['xy']), sq(item.get('orient', 'R0')))
            for key, net in nodes.items():
                expected.append([cell, inst['name'], b['terminals'][key], 'gnd!' if net == '0' else net])
            body += _instance_writes(inst, b, g.get('parameters', {}) if g is not packaged else {}, cell)
        segs = []
        for w in lay['wires']:
            for a, c in zip(w['pts'], w['pts'][1:]):
                segs.append((a, c, w))
        for k, (a, c, w) in enumerate(segs):
            width = '0.0625' if w.get('bus') else '0.0'
            body += ('w%d=car(schCreateWire(cv "draw" "full" list(%s %s) 0.0625 0.0625 %s))\n'
                     'unless(w%d error("Wire creation failed"))\n') % (k, _pt(a), _pt(c), width, k)
        for lab in lay['labels']:
            k = next((k for k, (a, c, w) in enumerate(segs) if w.get('net') == lab['net'] and
                      _on_segment(tuple(lab['xy']), tuple(a), tuple(c))), None)
            if k is None:
                raise ValueError('Label %s not on a wire in %s' % (lab['net'], cell))
            net = 'gnd!' if lab['net'] == '0' else lab['net']
            xy, just, orient, height = _pt(lab['xy']), sq(lab.get('just', 'lowerLeft')), sq(lab.get('orient', 'R0')), _f(lab.get('h', 0.0625))
            body += 'l=schCreateWireLabel(cv w%d %s %s %s %s "stick" %s nil)\n' % (k, xy, sq(net), just, orient, height)
            if lab.get('hidden') or lab.get('display'):
                body += 'l~>isVisible=nil\n'
            if lab.get('display'):
                body += 'dbCreateLabel(cv list("annotate" "drawing") %s %s %s %s "stick" %s)\n' % (xy, sq(lab['display']), just, orient, height)
        for p in lay['pins']:
            body += 'unless(schCreatePin(cv iopinMaster %s %s nil %s %s) error("Cannot create pin %s"))\n' % (
                sq(p['name']), sq(p.get('direction', 'inputOutput')), _pt(p['xy']), sq(p.get('orient', 'R0')), p['name'])
        if g.get('floating'):
            body += 'nc=dbOpenCellViewByType("basic" "noConn" "symbol" "" "r")\n'
            for inst_name, term in g['floating']:
                item = next(i for i in lay['instances'] if i['name'] == inst_name)
                body += 'unless(dbCreateInst(cv nc %s %s "R0") error("Cannot place CT no-connect"))\n' % (
                    sq('NC_' + inst_name + '_' + term), _pt(item['pins'][term]))
        body += 'schCheck(cv)\nunless(dbSave(cv) error("Check/save failed"))\ndbClose(cv)\n'
        if g.get('kind') == 'passive_top':
            body += _copy_view(lib, cell, 'schematic_ideal', 'schematic')
            body += 'cv=dbOpenCellViewByType(%s %s "schematic_lvs" "schematic" "w")\n' % (sq(lib), sq(cell))
            body += _view_pins([p['name'] for p in g['ports']])
            body += 'schCheck(cv)\nunless(dbSave(cv) error("Cannot save Passive LVS view"))\ndbClose(cv)\n'
        if 'flux_inductor' in g:
            body += _flux_cdf(lib, cell, g)
            # Ordinary ADE switch lists and existing TB exports still descend into schematic.
            body += ('cv=dbOpenCellViewByType(%s %s "schematic_ideal" "" "r")\n'
                     'alternate=dbCopyCellView(cv %s %s "schematic" nil nil t)\n'
                     'unless(alternate error("Cannot copy ideal fallback schematic"))\n'
                     'dbClose(alternate)\ndbClose(cv)\n') % (sq(lib), sq(cell), sq(lib), sq(cell))
        elif g.get('parameters') and g is not packaged:
            body += 'cdf=cdfCreateBaseCellCDF(ddGetObj(%s %s))\n' % (sq(lib), sq(cell))
            for key, value in g['parameters'].items():
                _name(key)
                body += 'cdfCreateParam(cdf ?name %s ?type "string" ?defValue %s ?parseAsCEL "yes" ?parseAsNumber "yes")\n' % (sq(key), sq(value))
            body += 'cdfSaveCDF(cdf)\n'
    body += 'close(cdfOut)\no=outfile(%s)\n' % sq(Path(folder) / 'connectivity.tsv')
    for g in graphs:
        cell = mapping[g['name']]
        view = 'schematic_ideal' if 'flux_inductor' in g or g.get('kind') == 'passive_top' else 'schematic'
        body += 'cv=dbOpenCellViewByType(%s %s %s "" "r")\nunless(cv error("Reopen failed"))\nforeach(inst cv~>instances unless(inst~>libName=="basic" && inst~>cellName=="noConn" foreach(it inst~>instTerms fprintf(o "NET\\t%%s\\t%%s\\t%%s\\t%%s\\n" %s inst~>name it~>name it~>net~>name))))\nforeach(term cv~>terminals fprintf(o "PORT\\t%%s\\t%%s\\t%%s\\n" %s term~>name term~>direction))\nforeach(m cv~>markers fprintf(o "MARKER\\t%%s\\t%%s\\t%%L\\n" %s m~>severity m~>msg))\ndbClose(cv)\ncv=dbOpenCellViewByType(%s %s "symbol" "" "r")\nforeach(term cv~>terminals fprintf(o "SYMBOL\\t%%s\\t%%s\\t%%s\\n" %s term~>name term~>direction))\ndbClose(cv)\n' % (
            sq(lib), sq(cell), sq(view), sq(cell), sq(cell), sq(cell), sq(lib), sq(cell), sq(cell))
        if 'flux_inductor' in g:
            body += ('cdf=cdfGetBaseCellCDF(ddGetObj(%s %s))\n'
                     'foreach(p cdf~>parameters fprintf(o "CDF\\t%%s\\t%%s\\t%%s\\n" %s p~>name p~>defValue))\n') % (
                         sq(lib), sq(cell), sq(cell))
    body += 'close(o)\n'
    body += symcheck.script(lib, list(mapping.values()), Path(folder) / 'symbol-consistency.tsv')
    return body, expected, mapping, str(libpath)


def probe_master_geometry(packaged, binding, workspace, folder, profile=None, cancel_event=None):
    """Read pin centres and bounding boxes of every bound master actually used (read-only worker)."""
    from .schematic import _master_key
    views = {}
    for g in _graphs(packaged):
        for inst in g['instances']:
            if inst['role'] != 'subckt':
                b = role_binding(inst, binding)
                key = _master_key(inst, binding)
                view = b.get('view', 'symbol')
                if views.setdefault(key, view) != view:
                    raise ValueError('Master %s is bound with two views (%s, %s)' % (key, views[key], view))
    keys = sorted(views)
    out = Path(folder) / 'master-geometry.tsv'
    body = 'o=outfile(%s)\n' % sq(out)
    for key in keys:
        lib, cell = key.split('/', 1)
        body += ('cv=dbOpenCellViewByType(%s %s %s "" "r")\nunless(cv error("Missing master %s"))\n'
                 'fprintf(o "MASTER\\t%%s\\t%%L\\n" %s cv~>bBox)\n'
                 'foreach(tm cv~>terminals foreach(pn tm~>pins fprintf(o "PIN\\t%%s\\t%%s\\t%%L\\n" %s tm~>name if(pn~>fig pn~>fig~>bBox car(pn~>figs)~>bBox))))\n'
                 'dbClose(cv)\n') % (sq(lib), sq(cell), sq(views[key]), key, sq(key), sq(key))
    body += 'close(o)\n'
    receipt = run_skill(workspace, body, Path(folder) / 'geometry-worker', profile, cancel_event=cancel_event, timeout=300)
    nums = lambda t: [float(x) for x in re.findall(r'-?\d+(?:\.\d+)?(?:e-?\d+)?', t)]
    geo = {}
    for line in out.read_text().splitlines():
        parts = line.split('\t')
        if parts[0] == 'MASTER':
            geo[parts[1]] = {'pins': {}, 'bbox': nums(parts[2])}
        elif parts[0] == 'PIN':
            v = nums(parts[3])
            if len(v) == 4 and parts[2] not in geo[parts[1]]['pins']:
                geo[parts[1]]['pins'][parts[2]] = [round((v[0] + v[2]) / 2, 6), round((v[1] + v[3]) / 2, 6)]
    missing = [k for k in keys if k not in geo]
    if missing:
        raise RuntimeError('Master geometry probe incomplete: ' + str(missing))
    return geo, receipt


def relayout_with_geometry(prep, geometry):
    """Rebuild the layout of a prepared design with probed master geometry and re-check it."""
    from .schematic import build_layout, check_layout, master_symbols
    base = master_symbols()
    merged = {}
    for key, g in geometry.items():
        merged[key] = dict(g, shapes=base.get(key, {}).get('shapes', []) if base.get(key, {}).get('pins') == g['pins'] else [])
    for key, g in base.items():
        merged.setdefault(key, g)
    layout = build_layout(prep['packaged'], prep['spec'], prep['binding'], merged)
    conn = check_layout(layout)
    if not conn['ok']:
        bad = {k: v['errors'][:3] for k, v in conn['cells'].items() if not v['ok']}
        raise ValueError('Layout with the actual master geometry fails connectivity: ' + json.dumps(bad)[:600])
    return dict(prep, layout=layout, connectivity=conn, geometry_source='probed')


def _without_cdl(packaged, binding):
    """Devices ('role (cell)') of the circuit that have no CDL line: no mapping in the binding, or an ideal element; the magnets are no LVS devices."""
    from .lvs_cdl import is_magnetic
    roles, out = binding.get('roles') or {}, {}
    for graph in _graphs(packaged):
        if graph is not packaged and (is_magnetic(graph) or graph.get('kind') == 'passive_top'):
            continue
        for inst in graph['instances']:
            if inst['role'] == 'subckt':
                continue
            key = inst.get('binding_role') or inst['role']
            role = roles.get(key) or {}
            if inst.get('ideal'):
                out['ideal ' + inst['role']] = None
            elif not role.get('cdl'):
                out[key] = role.get('cell')
    return ['%s (%s)' % (name, cell) if cell else name for name, cell in sorted(out.items())]


def _export_aucdl(folder, workspace, binding, packaged, names, target, profile, cancel_event, split=False):
    """Run Cadence's auCdl netlister against the private library and verify the contract."""
    from .common import sha256
    from .lvs_cdl import build, compare, verify_names
    from .runner import run_bounded, wrap_env
    import os
    import shutil

    if split:
        packaged = copy.deepcopy(packaged)
        next(g for g in packaged['subcircuits'] if g.get('kind') == 'passive_top')['instances'] = []
    source = build(packaged, binding, target['cell'])
    if source['problems']:
        raise ValueError('Cannot verify native auCdl: ' + '; '.join(source['problems']))
    folder.mkdir()
    shutil.copyfile(workspace, folder / 'cds.lib')
    expected = folder / 'source.cdl'
    expected.write_text(source['text'])
    netlist = folder / 'native.cdl'
    view_list, stop_list = "'" + '("auCdl" "schematic")', "'" + '("auCdl")'
    if split:
        view_list = "'(\"auCdl\" \"schematic_lvs\" \"schematic\")"
    options = {'simLibName': sq(target['library']), 'simCellName': sq(target['cell']), 'simViewName': '"schematic"',
               'simSimulator': '"auCdl"', 'simRunDir': sq(folder), 'hnlNetlistFileName': sq(netlist.name),
               'simNotIncremental': "'t", 'simNetlistHier': "'t", 'displayPININFO': "'t",
               'simViewList': view_list, 'simStopList': stop_list,
               'cdlSimViewList': view_list, 'cdlSimStopList': stop_list,
               'checkScale': '"meter"', 'preserveCAP': "'t", 'checkCAPVAL': "'t", 'preserveRES': "'t",
               'checkRESVAL': "'t", 'shortRES': '2000', 'globalGndSig': '""', 'globalPowerSig': '""',
               'shrinkFACTOR': '0', 'preserveDIO': "'nil", 'checkDIOAREA': "'nil", 'checkDIOPERI': "'nil",
               'checkCAPAREA': "'nil", 'checkCAPPERI': "'nil", 'checkRESSIZE': "'nil", 'resistorModel': '""',
               'pinMAP': "'nil", 'checkLDD': "'nil", 'connects': '""', 'setEQUIV': '""', 'incFILE': '""'}
    (folder / 'si.env').write_text(''.join('%s = %s\n' % item for item in options.items()))
    si = Path(profile.get('si') or Path(profile['virtuoso']).with_name('si'))
    env = dict(os.environ, CDS_Netlisting_Mode='Analog', CDS_LOAD_ENV='CWD', LC_ALL='C')      # si uses no display
    argv = [str(si), '-batch', '-command', 'netlist']
    from .runner import held_lock
    lock = None if held_lock() else _pdk.site_lock()        # contract v1.5: si runs under the virtuoso wrapper
    run = run_bounded(list(lock or []) + wrap_env(argv, profile.get('environment_script')), folder,
                      600 + (7200 if lock else 0), folder / 'stdout.log', cancel_event=cancel_event, env=env)
    if run['exit_code'] or not netlist.is_file():
        raise RuntimeError('Native auCdl netlisting failed: ' + str(folder / 'stdout.log'))
    boxes = [b['cell'] for b in source['black_boxes']]
    connectivity = compare(expected, netlist, boxes)
    if split:
        suffixes = {c[len(target['cell']) + 1:] for c in source['hierarchy'].values()} | {''}
        wanted_paths = {i['packaged'] for i in names['instances'] if i.get('cell') in suffixes} | {''}
        names = dict(names, cells=[c for c in names['cells'] if c['suffix'] in suffixes],
                     instances=[i for i in names['instances'] if i['packaged'] in wanted_paths],
                     nets=[n for n in names['nets'] if n['path'] in wanted_paths])
    net_names = verify_names(netlist.read_text(), names, black_boxes=boxes if split else ())
    return {'path': str(netlist), 'sha256': sha256(netlist), 'comparison_path': str(netlist),
            'devices': connectivity, 'names': net_names}

def _require_no_errors(markers):
    errors = [m for m in markers if m.split('\t')[2].strip('"').lower() in ('error', 'criticalerror', 'fatal')]
    if errors:
        raise RuntimeError('Schematic check reported errors: ' + '; '.join(errors[:5]))


def cds_libraries(cds_lib):
    """{library: path} of a cds.lib tree, read with the vendored vco-shared ``cdslib.read`` (Virtuoso IC 6.1.8 rules:
    DEFINE / SOFTDEFINE / UNDEFINE, INCLUDE / SOFTINCLUDE followed, $VARS expanded, paths relative to the file as
    named, '#' a comment only where Virtuoso treats it as one); paths resolved (realpath). A missing file gives {};
    an INCLUDEd file that is missing or cannot be read is skipped (its libraries are not offered); an unreadable
    top-level file raises ValueError('cannot read ...'), as worklib.cds_entries does."""
    path = os.path.expanduser(os.path.expandvars(str(cds_lib)))
    if not os.path.isfile(path):
        return {}
    try:
        doc = cdslib.read(path)
    except cdslib.CdsLibError as error:
        cause = getattr(error.__context__, 'strerror', None)
        raise ValueError('cannot read %s (%s)' % (path, cause or error)) from error
    return {name: os.path.realpath(lib) for name, lib in doc['libs'].items()}


def existing_library(workspace, library):
    """Path of ``library`` when the workspace cds.lib already defines it (export into an existing library), else None."""
    if not workspace:
        return None
    return cds_libraries(workspace_mapping(workspace)).get(library)


def _target_library(target, folder):
    """(library path, existing): an existing library of the workspace is used as it is (only its cells are
    protected); else a new private library under ``folder/oa``."""
    lib = _name(target['library'])
    if target.get('library_path'):
        return Path(target['library_path']).resolve(), bool(target.get('existing_library'))
    found = existing_library(target.get('cds_lib') or target.get('workspace'), lib)
    if found:
        return Path(found).resolve(), True
    return (Path(folder) / 'oa' / lib).resolve(), False


def _library_header(lib, libpath, cells, existing, overwrite=False):
    """SKILL that opens the target library: create a new private one (refuse one that exists), or use the existing
    library of the workspace; the cells this export writes must not exist. An agreed replacement (``overwrite`` or
    the confirmation) has already moved them aside (cellguard): a cell of that name now is someone else's and stops
    the build; the build never deletes a cell."""
    if not existing:
        body = '\nwhen(ddGetObj(' + sq(lib) + ') error("Refusing pre-existing target library (not found in the workspace cds.lib)"))\n'
        body += 'unless(ddCreateLib(' + sq(lib) + ' ' + sq(libpath) + ') error("Cannot create private library"))\n'
        return body
    body = '\nunless(ddGetObj(' + sq(lib) + ') error("Target library is not defined in the workspace"))\n'
    for cell in cells:
        body += 'when(ddGetObj(%s %s) error(%s))\n' % (sq(lib), sq(cell), sq('Refusing existing target cell ' + cell +
                                                                             (' (it appeared after the replaced cell was '
                                                                              'moved aside)' if overwrite else
                                                                              ' (use --overwrite)')))
    return body


def _private_mapping(netfolder, workspace, library, libpath):
    netfolder.mkdir()
    text = 'INCLUDE ' + sq(workspace_mapping(workspace)) + '\n'
    if existing_library(workspace, library) != str(Path(libpath).resolve()):
        text += 'DEFINE ' + library + ' ' + sq(libpath) + '\n'
    (netfolder / 'cds.lib').write_text(text)


def _require_views(path, view, cells):
    text = Path(path).read_text()
    views = dict(re.findall(r'^// Cell name: (\w+)\n// View name: (\w+)$', text, re.M))
    for cell in cells:
        if views.get(cell) != view:
            raise RuntimeError('Native config did not select %s/%s' % (cell, view))
    return text


def _verify_fit(path, view, cells):
    text = _require_views(path, view, cells)
    for cell in cells:
        model = cell + '_fmp'
        for instance, master in (('MODEL', model), ('X0', model + '_eq')):
            if not re.search(r'^\s*' + instance + r' \([^)]*\) ' + re.escape(master) + r'(?:\s|$)', text, re.M):
                raise RuntimeError('No fmp equivalent model call to ' + master)
    return {'path': str(path), 'selected_view': view,
            'templates': {cell: flux['topology'] for cell, flux in cells.items()}}


def _nport_instance(text, cell):
    section = text.split('// Cell name: ' + cell + '\n', 1)[1].split('// Cell name: ', 1)[0]
    matches = re.findall(r'^\s*EM\s+\(([^)]*)\)\s+(nport\b[^\n]*)', section, re.M)
    if len(matches) != 1:
        raise RuntimeError('Expected one native nport in ' + cell)
    return matches[0]


def _verify_nport(path, cell, split, snp, *, view='schematic_nport', kept_ports=None):
    text = _require_views(path, view, [cell]).replace('\\\n', ' ')
    nodes, params = _nport_instance(text, cell)
    pins = split['nport_order']
    kept = pins if kept_ports is None else kept_ports
    order = [n for name in kept for n in (name, split['nport_reference'] or '0')]
    file_param = r'(?:^|\s)file\s*=\s*' + re.escape(_spectre_string(snp)) + r'(?=\s|$)'
    if nodes.split() != order or not re.search(file_param, params):
        raise RuntimeError('Native nport changed the quoted Touchstone path or ordered signal/reference terminals')
    for key, value in NPORT_READ:
        present = re.search(r'(?:^|\s)%s\s*=' % key, params)
        if (key, value) not in NPORT_READ_REQUIRED and not present:
            continue
        if not re.search(r'(?:^|\s)%s\s*=\s*%s(?=\s|$)' % (key, value), params):
            raise RuntimeError('Native nport must read the Touchstone with %s=%s (contract §16; no BroadbandSPICE fit)'
                               % (key, value))
    return {'path': str(path), 'touchstone': snp, 'ports': len(kept),
            'port_order': kept, 'selected_view': view, 'read': dict(NPORT_READ)}


def _accept_nport(path, cell, split, reduction, cancel_event=None):
    """Run a short SP analysis with the native nport and 50-ohm terminations."""
    from . import site
    from .common import sha256
    from .runner import run_bounded, wrap_env

    if sha256(reduction['touchstone']) != reduction['reduced_sha256']:
        raise ValueError('Solver Touchstone SHA-256 changed before native SP verification')
    result = _verify_nport(path, cell, split, reduction['touchstone'],
                           view=_nport_sim_view(reduction), kept_ports=reduction['kept_ports'])
    text = Path(path).read_text().replace('\\\n', ' ')
    _, model = _nport_instance(text, cell)
    folder = Path(path).parent / 'nport-sp'
    folder.mkdir()
    nodes = ['P%d' % (i + 1) for i in range(result['ports'])]
    terms = ' '.join(n + ' 0' for n in nodes)
    deck = ['simulator lang=spectre', 'global 0',
            'EM (%s) %s' % (terms, model),
            'Z1 (%s 0) port r=50 num=1' % nodes[0]]
    deck.extend('RL_%s (%s 0) resistor r=50' % (n, n) for n in nodes[1:])
    deck.extend(['opts options save=selected', 'save ' + nodes[0],
                 'probeSP sp ports=[Z1] start=9.9G stop=10G lin=2'])
    (folder / 'input.scs').write_text('\n'.join(deck) + '\n')
    solver = site.spectre()
    if not solver:
        raise FileNotFoundError('Spectre is required for native nport SP acceptance')
    command = [str(solver), '-64', 'input.scs', '+mt=1', '-format', 'psfascii',
               '-raw', 'psf', '+log', 'spectre.log']
    outcome = run_bounded(wrap_env(command, site.cadence_env(), 'native-nport-sp'), folder, 120,
                          folder / 'stdout.log', cancel_event=cancel_event)
    if outcome['exit_code'] or not (folder / 'psf' / 'probeSP.sp').is_file():
        raise RuntimeError('Native nport Spectre SP acceptance failed: ' + str(folder / 'spectre.log'))
    result['spectre_sp'] = {'log': str(folder / 'spectre.log'), 'exit_code': outcome['exit_code']}
    return result


def _config_model_overrides(packaged, binding, mapping):
    """Identify graph model overrides by native cell or the Calibre Active device path."""
    graphs = {g['name']: g for g in _graphs(packaged)}

    def override(inst, cell, name):
        return {'cell': cell, 'instance': name, 'pdk_model': role_binding(inst, binding)['model'],
                'graph_model': inst['model_override']}

    schematic = [override(inst, mapping[g['name']], inst['name'])
                 for g in graphs.values() for inst in g['instances'] if inst.get('model_override')]

    def extracted(graph, prefix=''):
        for inst in graph['instances']:
            name = prefix + 'X' + inst['name']
            if inst['role'] == 'subckt':
                yield from extracted(graphs[inst['master']], name + '_')
            elif inst.get('model_override'):
                # Calibre may split one schematic device into fingers-sharing pieces NAME, NAME__2, ...
                row = override(inst, mapping['ACTIVE'], name)
                params = inst.get('parameters') or {}
                if params.get('nf') is not None:
                    row['fingers'] = float(params['nf']) * float(params.get('m', 1) or 1)
                row['split'] = True
                yield row

    return {'schematic': schematic, 'av_extracted': list(extracted(graphs['ACTIVE']))}


def _apply_config_model_overrides(path, overrides):
    if not overrides:
        return
    by_cell = {}
    for row in overrides:
        by_cell.setdefault(row['cell'], []).append(row)
    edits = {}
    for deck in (path, path.with_name('input.scs')):
        # OCEAN may put the circuit inline in input.scs or include the separate netlist.
        text = deck.read_text()
        if deck != path and re.search(r'^include\s+"(?:\./)?netlist"\s*$', text, re.M):
            continue
        sections = re.split(r'(?m)^// Cell name: (\w+)\n', text)
        seen = set()
        for index in range(1, len(sections), 2):
            cell = sections[index]
            for row in by_cell.get(cell, ()):
                name = re.escape(row['instance']) + (r'(?:__\d+)?' if row.get('split') else '')
                pattern = (r'(?m)^([ \t]*' + name + r'\s+\([^)]*\)'
                           r'(?:\s|\\\n)+)' + re.escape(row['pdk_model']) + r'(?=\s|$)((?:\\\n|[^\n])*)')
                calls = []

                def swap(match, row=row, calls=calls):
                    calls.append(match[2])
                    return match[1] + row['graph_model'] + match[2]
                sections[index + 1], count = re.subn(pattern, swap, sections[index + 1])
                key = (cell, row['instance'])
                if (count < 1 or (count > 1 and not row.get('split'))) or key in seen:
                    raise RuntimeError('Expected one PDK model call for %s/%s in %s' % (*key, deck))
                if count > 1 and row.get('fingers') is not None:
                    total = 0.0
                    for params in calls:
                        nr = re.search(r'(?:^|\s)nr=([0-9.eE+-]+)', params)
                        mult = re.search(r'(?:^|\s)m=([0-9.eE+-]+)', params)
                        if not nr:
                            raise RuntimeError('Split device %s/%s has no nr in %s' % (*key, deck))
                        total += float(nr[1]) * (float(mult[1]) if mult else 1.0)
                    if abs(total - row['fingers']) > 1e-6:
                        raise RuntimeError('Split device %s/%s: %g fingers in the extraction, %g in the graph (%s)'
                                           % (*key, total, row['fingers'], deck))
                seen.add(key)
        if len(seen) != len(overrides):
            raise RuntimeError('Native config is missing graph model overrides in ' + str(deck))
        edits[deck] = sections[0] + ''.join('// Cell name: ' + sections[i] + '\n' + sections[i + 1]
                                            for i in range(1, len(sections), 2))
    for deck, updated in edits.items():
        deck.write_text(updated)


def _netlist_layout(netfolder, design, packaged, binding, target, libpath, profile, cancel_event,
                    model_overrides=()):
    """A netlister writes only in its own folder: after a crash (once) or a stall (pdk.STALL_RETRIES times) it runs again in a
    new one (``-retry``, ``-retry2``)."""
    folder, failed = netfolder, []
    while True:
        try:
            listing, path = _netlist_attempt(folder, design, packaged, binding, target, libpath, profile, cancel_event)
            break
        except (NativeWorkerError, _pdk.WorkerStalled) as exc:
            crash = isinstance(exc, NativeWorkerError)
            if (crash and not exc.sigsegv) or (cancel_event is not None and cancel_event.is_set()) \
                    or sum(f['reason'] == ('SIGSEGV' if crash else 'stalled') for f in failed) >= (1 if crash else _pdk.STALL_RETRIES):
                raise
            failed.append({'reason': 'SIGSEGV' if crash else 'stalled', 'returncode': exc.returncode if crash else None,
                           'folder': str(folder)})
            folder = netfolder.with_name('%s-retry%s' % (netfolder.name, len(failed) if len(failed) > 1 else ''))
    if failed:
        listing['retry'] = dict(failed[0], count=len(failed)) if len(failed) > 1 else failed[0]
    _apply_config_model_overrides(path, model_overrides)
    return listing, path


def _netlist_attempt(netfolder, design, packaged, binding, target, libpath, profile, cancel_event):
    workspace = target.get('cds_lib') or target['workspace']
    _private_mapping(netfolder, workspace, target['library'], libpath)
    netbody = "envSetVal(\"asimenv.startup\" \"projectDir\" 'string %s)\nsimulator('spectre)\ndesign(%s %s %s)\nresultsDir(%s)\n" % (sq(netfolder / 'simulation'), sq(target['library']), sq(target['cell']), sq(design), sq(netfolder / 'simulation'))
    if design == 'schematic':
        netbody += 'envOption(\'switchViewList list("spectre" "cmos_sch" "schematic" "veriloga") \'stopViewList list("spectre"))\n'
    for key, value in packaged.get('parameters', {}).items():
        netbody += 'desVar(%s %s)\n' % (sq(key), sq(value))
    if binding.get('model_includes'):
        pairs = ' '.join('list(' + sq(m['path']) + ' ' + sq(m.get('section', '')) + ')' for m in binding['model_includes'])
        netbody += 'modelFile(' + pairs + ')\n'
    netbody += 'net=createNetlist(?recreateAll t)\nunless(net error("Native Spectre netlisting failed"))\no=outfile(%s) fprintf(o "%%L\\n" net) close(o)\n' % sq(netfolder / 'netlist-path.txt')
    listing = run_skill(workspace, netbody, netfolder, profile, cancel_event=cancel_event, ocean=True, timeout=600,
                        idle_stall=_pdk.START_SILENCE)
    main_netlist = netfolder / 'simulation' / target['cell'] / 'spectre' / design / 'netlist/netlist'
    return listing, main_netlist


def _stage_touchstone(post, folder):
    """Spectre treats literal backslashes as separators even in a quoted filename."""
    from .common import sha256

    source = post.get('snp')
    if not source or '\\' not in source:
        return post
    if '\\' in str(folder):
        raise ValueError('Use a native output directory without backslashes to stage this Touchstone')
    staged = Path(tempfile.mkdtemp(prefix='touchstone-', dir=folder)) / ('response' + Path(source).suffix)
    shutil.copyfile(source, staged)
    if sha256(staged) != post['touchstone_identity']['sha256']:
        raise ValueError('Passive Touchstone SHA-256 changed while staging the release')
    return dict(post, snp=str(staged), snp_source=source)


def _nport_sim_view(reduction):
    return 'schematic_nport_sim' if reduction and reduction['eliminated_ports'] else 'schematic_nport'


def _freeze_passive(post, packaged):
    from .nport_presim import freeze_open_model
    from .split_schematic import passive_open_ports

    identity = post['touchstone_identity']
    reduction = freeze_open_model(post['snp'], identity, passive_open_ports(packaged, identity))
    return dict(post, reduction=reduction, passive_view=_nport_sim_view(reduction))


def _config_plan(prep, binding, target, folder, mapping, flux_cells, magnet_cells, magnet_models, receipt):
    """The model views and configs of a split / Flux / magnet-model export (the second native run): computed
    before anything is written, so its cells (``_SNP``, ``_SNP_OPEN``, fmp helpers, ``_FIT``, ``_QM`` ...) are
    part of the replace confirmation and of the transaction (cellguard)."""
    worker = folder / 'config-worker'
    from . import site
    fmp = target.get('fmp') or site.tool_path('fmp')
    from .pdkreg import fit_calibration
    calibrated, why = fit_calibration(binding)
    if not calibrated and not prep.get('segmented_fit'):
        # the fmp magnetic fit is calibrated per technology (Flux / fmp: demo_a only): on another PDK no
        # schematic_fit / config_fit is built rather than one that looks valid (docs/NEW_PDK.md)
        fmp = None
        receipt['schematic_fit'] = {'status': 'skipped', 'reason': why}
        receipt['limitations'].append('schematic_fit and config_fit omitted: ' + why + '; config_ideal and '
                                      'config_nport are built')
    configs = {'config_ideal': CONFIGS['config_ideal']}
    model_body = ''
    # a magnet cell with a per-magnet fit gets the real model as its schematic_fit (no template)
    fit_cells = {c for c, r in magnet_cells.items() if 'fit' in r}
    template_cells = {c: f for c, f in flux_cells.items() if c not in fit_cells}
    if fmp and Path(fmp).is_file() and not prep.get('segmented_fit'):
        for cell, flux in template_cells.items():
            model_body += _fit_template_script(fmp, target['library'], cell, flux, worker / 'cds.lib')
        model_body += _fit_audit_script(target['library'], template_cells, folder / 'fit-markers.tsv')
        configs['config_fit'] = CONFIGS['config_fit']
    else:
        if not prep.get('split') and calibrated:
            receipt['limitations'].append('schematic_fit and config_fit omitted: site tools.fmp is unavailable.')
    split = prep.get('split')
    fit = calibrated or bool(prep.get('segmented_fit'))
    ideal_fit_cells = tuple(flux_cells) if split and fit and not prep.get('segmented_fit') else ()
    if split:
        if fit:
            configs['config_fit'] = CONFIGS['config_fit']
        passive = mapping['PASSIVE']
        if not fit:
            pass
        elif prep.get('segmented_fit'):
            model_body += _segmented_fit_script(fmp, target['library'], passive, split,
                                                prep['segmented_fit'], worker / 'cds.lib')
        else:
            model_body += _copy_view(target['library'], passive, 'schematic_ideal', 'schematic_fit')
            receipt['limitations'].append('Passive fit uses lumped magnetic models and ideal leg ties. '
                                          'Supply a compatible segmented fit to model individual legs.')
        model_body += _nport_view(target['library'], passive, split, prep['post']['snp'])
        reduction = prep['post'].get('reduction')
        selected = _nport_sim_view(reduction)
        if selected == 'schematic_nport_sim':
            model_body += _nport_view(target['library'], passive, split, reduction['touchstone'],
                                      view=selected, kept_ports=reduction['kept_ports'])
        post_view = prep['post']['passive_view']
        if not fit and post_view == 'schematic_fit':
            post_view = 'schematic_ideal'      # no fit view on an uncalibrated PDK (receipt schematic_fit)
            receipt['schematic_fit']['config_post'] = post_view
        configs.update(config_nport=selected, config_post=post_view)
    cell_bindings = {}
    if magnet_cells:
        from .passive_model import fmp_tool
        ftool = fmp_tool()
        if ftool.get('warnings'):
            receipt.setdefault('warnings', []).extend(w for w in ftool['warnings'] if w not in receipt['warnings'])
        mfmp = ftool.get('script') or target.get('fmp') or site.tool_path('fmp')
        writers = receipt['magnet_models'].setdefault('writers', {})
        for which in ('nport', 'fit', 'quick'):
            cells = {c: r for c, r in magnet_cells.items() if which in r}
            if not cells:
                continue
            for cell, row in cells.items():
                # fmp's own writer when the fmp in use has it (gnd! reference, open pins, quick-cell),
                # else the DS writers below
                text, writer = _fmp_magnet_view(ftool, which, target['library'], cell, row[which], row['ports'],
                                                worker / 'cds.lib', row['class'])
                if text is not None:
                    model_body += text
                    writers.setdefault(cell, {})[which] = writer
                    continue
                writers.setdefault(cell, {})[which] = writer or ('ds nport primitive' if which == 'nport' else
                                                                 'ds wrapper + fmp segleg-cell helper')
                if which == 'nport':
                    model_body += _magnet_nport_script(target['library'], cell, row['nport'], row['ports'])
                else:
                    if not mfmp or not Path(mfmp).is_file():
                        raise ValueError('Per-magnet fit / quick views need site tools.fmp (segleg-cell)')
                    model_body += _magnet_fit_script(mfmp, target['library'], cell, row[which], row['ports'],
                                                     worker / 'cds.lib', view='schematic_' + which,
                                                     suffix='_FIT' if which == 'fit' else '_QM')
            # Passive_TOP (split) and every other cell stay ideal: only the magnet cells are rebound
            configs['config_magnet_' + which] = 'schematic_ideal'
            cell_bindings['config_magnet_' + which] = [(c, 'schematic_' + which) for c in cells]
    text = model_body + _config_script(target['library'], target['cell'], configs, split=bool(split),
                                       ideal_fit_cells=ideal_fit_cells, cell_bindings=cell_bindings)
    return {'worker': worker, 'fmp': fmp, 'template_cells': template_cells, 'ideal_fit_cells': ideal_fit_cells,
            'configs': configs, 'cell_bindings': cell_bindings, 'split': split, 'text': text,
            'expected': _config_expectations(target['library'], target['cell'], configs, split=bool(split),
                                             ideal_fit_cells=ideal_fit_cells, cell_bindings=cell_bindings)}


def export_layout(prep, target, output_dir, execute=False, cancel_event=None, confirm=None):
    """Export in a private OA library, retaining previous generations and their logs."""
    from .common import write_json

    output = Path(output_dir).resolve()
    output.mkdir(parents=True, exist_ok=True)
    with (output / '.native-export.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        folder = output
        root_request = output / 'native-request.json'
        if root_request.exists():
            prior = json.loads(root_request.read_text())['target']
            if (prior['library'], prior['cell']) != (target['library'], target['cell']):
                raise FileExistsError('Output directory belongs to a different native library/cell')
        if root_request.exists() or (output / 'geometry-worker').exists():
            folder = Path(tempfile.mkdtemp(prefix='native-export-', dir=output))
        if prep.get('post'):
            post = _stage_touchstone(prep['post'], folder)
            if post['snp']:
                post = _freeze_passive(post, prep['packaged'])
            prep = dict(prep, post=post)
        receipt = _export_layout(prep, target, folder, execute, cancel_event, confirm)
        if folder != output:
            write_json(root_request, json.loads((folder / 'native-request.json').read_text()))
            if execute:
                receiptio.dump(output / 'native-receipt.json', receipt)
        return receipt


def _export_layout(prep, target, folder, execute, cancel_event, confirm=None):
    """Native export of schematic.prepare() output; netlist is verified against the packaged graph
    and the packaged graph is proven equivalent to the electrical graph."""
    packaged, layout, binding = prep['packaged'], prep['layout'], prelayout.strip(prep['binding'])
    if not prep['equivalence']['equivalent']:
        raise ValueError('Packaged hierarchy is not equivalent to the electrical graph: ' + json.dumps(prep['equivalence'])[:400])
    if not prep['connectivity']['ok']:
        bad = {k: v['errors'][:3] for k, v in prep['connectivity']['cells'].items() if not v['ok']}
        raise ValueError('Layout connectivity check failed: ' + json.dumps(bad)[:600])
    target = _with_workspace(target, binding)
    if binding.get('unresolved'):
        raise ValueError('PDK binding unresolved: ' + json.dumps(binding['unresolved']))
    if execute:
        # binding capabilities of the native export (docs/NEW_PDK.md): the validator's text, before Virtuoso starts
        from . import pdkreg
        pdkreg.require(binding, ['native'], used_roles=pdkreg.used_roles(packaged), what='the native schematic export')
    libpath, existing = _target_library(target, folder)
    if libpath.exists() and not existing:
        raise FileExistsError('Refusing existing private library path ' + str(libpath))
    if existing:
        target = dict(target, existing_library=True)
    workspace = target.get('cds_lib') or target['workspace']
    if execute:
        profile = load_profile(target.get('profile'), fallback=binding.get('profile'))
        # pin positions differ between PDK masters: lay out with the masters actually bound
        geometry, _probe = probe_master_geometry(packaged, binding, workspace, folder,
                                                 profile, cancel_event)
        (folder / 'master-geometry.json').write_text(json.dumps(geometry, indent=1))
        prep = relayout_with_geometry(prep, geometry)
        layout = prep['layout']
    body, expected, mapping, libpath = build_script_layout(packaged, layout, binding, target, folder)
    from .common import electrical_hash, sha256, write_json
    from .names_table import receipt_aliases
    from .schematic_bus import control_ports, member_aliases
    names = dict(prep['names'], top=target['cell'])
    names_path = folder / 'names.json'
    write_json(names_path, names)
    receipt = {'schema': 'vco.native.v2', 'status': 'prepared', 'target': dict(target, library_path=libpath),
               'source_graph_hash': electrical_hash(prep['graph']), 'packaged_graph_hash': electrical_hash(packaged),
               'naming': names['naming'], 'aliases': receipt_aliases(prep['graph'], prep['spec']),
               'names': str(names_path), 'names_sha256': sha256(names_path),
               'packaging': prep['spec'].get('id'), 'equivalence': prep['equivalence'], 'hierarchy': mapping,
               'expected_connections': len(expected), 'limitations': ['Seed circuit; no performance qualification implied.'],
               'model_refs': _model_refs(binding), 'control_ports': control_ports(packaged),
               'control_bit_aliases': member_aliases(packaged)}
    from .packs import record_provenance
    receipt = record_provenance(receipt, prep['graph'].get('family'))
    flux_cells = {mapping[g['name']]: g['flux_inductor'] for g in _graphs(packaged) if 'flux_inductor' in g}
    if prep.get('decap_override') is not None:
        receipt['decap_override'] = prep['decap_override']
        receipt['equivalence_basis'] = 'original graph before layout DECAP override'
    if prep.get('split'):
        receipt['hierarchy_mode'] = 'split'
        receipt['switch_device'] = prep.get('switch_device')
        receipt['registers'] = prep.get('registers', {})
        receipt['vdd_bank'] = prep['graph'].get('parameters', {}).get('vdd_bank')
        receipt['post'] = prep['post']
        receipt['measurement_points'] = prep['split']['measurement_points']
        receipt['model_includes'] = binding.get('model_includes', [])
        receipt['config_model_overrides'] = _config_model_overrides(packaged, binding, mapping)
        if prep.get('interface'):
            receipt['interface'] = str(folder / 'interface.json')
            write_json(folder / 'interface.json', prep['interface'])
        else:
            receipt['limitations'].append('Schematic-only split; no physical interface available for LVS or extraction.')
        receipt['configs'] = {**CONFIGS, 'config_nport': _nport_sim_view(prep['post'].get('reduction')),
                              'config_post': prep['post']['passive_view']}
    if flux_cells:
        receipt['flux_inductors'] = flux_cells
        receipt['magnetic_geometry_source'] = prep['magnetic_geometry_source']
    if prep.get('magnet_ports'):
        # magnetic port revision (docs/PASSIVE.md "GND pin"): a shielded magnet cell has GND (flat: VSS, split: PGS_GND)
        receipt['magnet_ports'] = prep['magnet_ports']
    if prep.get('em_status'):
        # cross-tool EM freshness as Flux reports it (missing / current / stale / unknown): recorded, not enforced
        receipt['em_status'] = prep['em_status']
    if prep.get('cross_tool_warnings'):
        receipt.setdefault('warnings', []).extend(prep['cross_tool_warnings'])
    if prep.get('passive_selection'):
        # docs/PASSIVE.md: the magnetic structure selection, its own digest (not in any identity)
        receipt['passive_selection'] = prep['passive_selection']
        if prep['passive_selection'].get('applied') == 'not_applied':
            receipt['limitations'].append('Passive structure selection without a layout (flat or logical split): the '
                                          'magnet symbols and GND pins follow the selected structure, their electrical '
                                          'content is the ideal winding; the structure switch is a layout step '
                                          '(per-magnet model views: --magnet-views).')
    magnet_models = prep.get('magnet_models')
    magnet_cells = {}
    if magnet_models:
        graphs_by_name = {g['name']: g for g in _graphs(packaged)}
        for cell, row in magnet_models['cells'].items():
            if cell not in graphs_by_name or cell not in mapping:
                raise ValueError('No magnet cell %s in the packaged design' % cell)
            magnet_cells[mapping[cell]] = dict(row, ports=[q['name'] for q in graphs_by_name[cell]['ports']])
        receipt['magnet_models'] = {
            'cells': {c: dict(r) for c, r in magnet_cells.items()},
            'configs': sorted('config_magnet_' + w for w in ('nport', 'fit', 'quick')
                              if any(w in r for r in magnet_cells.values())),
            'reference': 'GND pin of a shielded magnet cell, else gnd! (EMX stack bottom)',
            'note': 'Single-magnet models: one port per leg end, the other leg contacts ideally tied; no coupling '
                    'between magnets. Not a post-layout result.'}
        if magnet_models.get('skipped'):
            receipt['magnet_models']['skipped'] = magnet_models['skipped']
    if prep.get('no_layout'):
        receipt['logical_split'] = 'requested (--no-layout)'
    from .schematic import drawing_record
    drawing = folder / 'schematic-layout.json'
    write_json(drawing, drawing_record(layout))
    receipt['schematic_layout'] = str(drawing)
    scan = existing and not magnet_cells
    if scan:
        body += cellguard.reference_scan(target['library'], target['cell'], folder / 'cell-references.tsv')
    if existing:
        # the library's other cells (a testbench, an earlier generation) that instantiate a regenerated cell
        body += symcheck.users_script(target['library'], list(mapping.values()), target['cell'],
                                      folder / 'cell-users.tsv')
    (folder / 'native-request.json').write_text(json.dumps(receipt, indent=2))
    (folder / 'build.il').write_text(body)
    (folder / 'expected-connectivity.json').write_text(json.dumps(expected, indent=2))
    (folder / 'packaged-graph.json').write_text(json.dumps(packaged, indent=1))
    if not execute:
        return receipt
    # the model views / configs of the second native run, and with them every cell / view this export writes
    config_plan = (_config_plan(prep, binding, target, folder, mapping, flux_cells, magnet_cells, magnet_models,
                                receipt) if flux_cells or prep.get('split') or magnet_cells else None)
    build_plan = cellguard.write_plan(target['library'], body)
    plan = cellguard.merge_plans({'cells': list(mapping.values())}, build_plan,
                                 cellguard.write_plan(target['library'], config_plan['text']) if config_plan else {})
    written = plan['cells']
    config_new = [c for c in written if c not in set(mapping.values()) | set(build_plan['cells'])]
    receipt['planned_writes'] = plan
    # every validation above has passed: only now ask about the cells this build really writes (auxiliaries included)
    guard = cellguard.CellGuard(libpath, written, folder, existing, target.get('overwrite'), confirm)
    # removal candidates come only from the cells the previous verified export recorded
    previous = cellguard.generated_cells(libpath, target['cell']) if existing else []
    try:
        guard.prepare()                       # inside: a failed move restores the cells already moved
        if guard.receipt():
            receipt['replaced_cells'] = guard.receipt()
        Path(libpath).parent.mkdir(parents=True, exist_ok=True)
        prologue, record = guard.stage(target['library'], 'build')
        try:
            receipt['build'] = run_skill(workspace, prologue + body, folder / 'build-worker', profile,
                                         cancel_event=cancel_event, timeout=900)
        finally:
            guard.claim(record)
        if scan:
            receipt['orphan_cells'] = cellguard.orphan_cells(folder / 'cell-references.tsv', target['library'],
                                                             target['cell'], mapping.values(), previous)
        from .schematic_bus import drawing_graph
        cdf_actual = _cdf_receipt(folder, drawing_graph(packaged), binding, mapping, receipt,
                                  prep.get('array_source'))
        receipt['readback'] = _verify_readback(folder, expected, drawing_graph(packaged), mapping)
        rows = (folder / 'connectivity.tsv').read_text().splitlines()
        markers = [row for row in rows if row.startswith('MARKER\t')]
        receipt['check_markers'] = markers
        _require_no_errors(markers)
        # every generated cell: symbol terminals == schematic pins, every instance terminal on an existing net
        receipt['symbol_consistency'] = symcheck.require(folder / 'symbol-consistency.tsv', target['library'],
                                                         mapping.values(), 'native build', manifest=build_plan)
        if existing:
            _stale_users(folder / 'cell-users.tsv', receipt)
        if config_plan:
            readback = {cell: {} for cell in flux_cells}
            for row in rows:
                if row.startswith('CDF\t'):
                    _, cell, key, value = row.split('\t', 3)
                    readback[cell][key] = value
            for cell, flux in flux_cells.items():
                expected_cdf = {p['name']: str(p['default']) for p in flux['cdf']}
                if readback[cell] != expected_cdf:
                    raise RuntimeError('Native CDF defaults differ for ' + cell)
            receipt['flux_cdf_readback'] = readback
            worker, fmp = config_plan['worker'], config_plan['fmp']
            template_cells, ideal_fit_cells = config_plan['template_cells'], config_plan['ideal_fit_cells']
            configs, split = config_plan['configs'], config_plan['split']
            _private_mapping(worker, workspace, target['library'], libpath)
            consistency = folder / 'symbol-consistency-config.tsv'
            prologue, record = guard.stage(target['library'], 'config', refuse=config_new)
            try:
                receipt['config_build'] = run_skill(
                    workspace, prologue + config_plan['text'] + symcheck.script(target['library'], written, consistency),
                    worker, profile, cancel_event=cancel_event, timeout=900)
            finally:
                guard.claim(record)
            receipt['configs'] = dict(configs)
            # every generated cell against the generation manifest: each view written (schematic_fit, schematic_nport,
            # the nport / fit helpers ...), symbol terminals == schematic pins, each config's saved bindings
            receipt['symbol_consistency'] = dict(symcheck.require(
                consistency, target['library'], written, 'config build', manifest=plan,
                configs=symcheck.read_configs(libpath, target['cell'], config_plan['expected']),
                pending=_pending_views(mapping, configs, plan)),
                users=receipt['symbol_consistency'].get('users', []))
            if template_cells and fmp and Path(fmp).is_file() and not prep.get('segmented_fit'):
                fit_markers = (folder / 'fit-markers.tsv').read_text().splitlines()
                receipt['check_markers'].extend(fit_markers)
                _require_no_errors(fit_markers)
        else:
            configs = {'schematic': 'schematic'}
        for design, selected in configs.items():
            if design == 'config_post' or (design == 'config_nport' and not Path(prep['post']['snp']).is_file()):
                continue
            netfolder = folder / ('netlist-worker' if design in ('schematic', 'config_ideal') else design + '-netlist-worker')
            listing, main_netlist = _netlist_layout(
                netfolder, design, packaged, binding, target, libpath, profile, cancel_event,
                receipt.get('config_model_overrides', {}).get('schematic', ()))
            if design == 'config_fit':
                receipt['fit_netlisting'] = listing
                if prep.get('segmented_fit'):
                    receipt['fit_verification'] = {'path': str(main_netlist), 'segmented_model': prep['segmented_fit']}
                elif ideal_fit_cells:
                    _require_views(main_netlist, 'schematic_ideal', ideal_fit_cells)
                    receipt['fit_verification'] = {'path': str(main_netlist), 'magnetic_view': 'schematic_ideal'}
                elif fmp and Path(fmp).is_file():
                    receipt['fit_verification'] = _verify_fit(main_netlist, selected, template_cells)
                else:
                    receipt['fit_verification'] = {'path': str(main_netlist)}
                if prep.get('split'):
                    _require_views(main_netlist, selected, [mapping['PASSIVE']])
            elif design.startswith('config_magnet_'):
                which = design.rsplit('_', 1)[1]
                if prep.get('split'):
                    _require_views(main_netlist, 'schematic_ideal', [mapping['PASSIVE']])
                checks = {}
                for cell, row in magnet_cells.items():
                    if which in row:
                        checks[cell] = _magnet_check(main_netlist, design, cell, row[which], row['ports'],
                                                     magnet_models['freqs'], cancel_event)
                receipt.setdefault('magnet_verification', {})[design] = {'netlisting': listing, 'cells': checks}
            elif design == 'config_nport':
                receipt['nport_netlisting'] = listing
                receipt['nport_verification'] = _accept_nport(main_netlist, mapping['PASSIVE'], prep['split'],
                                                             prep['post']['reduction'], cancel_event)
            else:
                if prep.get('split'):
                    _require_views(main_netlist, selected, [mapping['PASSIVE']])
                if flux_cells:
                    _require_views(main_netlist, selected, flux_cells)
                receipt['netlisting'] = listing
                receipt['netlist_verification'] = verify_netlist(main_netlist, packaged, binding, mapping, names,
                                                                 model_overrides=bool(prep.get('split')), cdf_actual=cdf_actual)
        unmapped = _without_cdl(packaged, binding)
        if names['naming'] == 'v2' and any(r.get('cdl') for r in binding['roles'].values()) and unmapped:
            # a device chosen in the window that the PDK entry has no CDL mapping for: the schematic and its netlist are
            # verified, only the comparison with the auCdl netlist (for LVS) is left out
            reason = 'no CDL mapping of ' + ', '.join(unmapped)
            receipt['aucdl_verification'] = {'status': 'unavailable', 'reason': reason}
            receipt.setdefault('warnings', []).append('The LVS source netlist was not checked: %s. Simulation is not affected.' % reason)
        elif names['naming'] == 'v2' and any(r.get('cdl') for r in binding['roles'].values()):
            source_mapping = Path(receipt['netlisting']['folder']) / 'cds.lib'
            aucdl = _export_aucdl(folder / 'aucdl-worker', source_mapping, binding, packaged, names,
                                  target, profile, cancel_event, split=bool(prep.get('split')))
            receipt['aucdl_verification'] = aucdl
            if not (aucdl['devices']['equal'] and aucdl['names']['equal']):
                differences = aucdl['devices']['differences'] + aucdl['names']['differences']
                raise RuntimeError('Native auCdl differs: ' + '; '.join(differences[:6]))
            if prep.get('split'):
                receipt['active_cells'] = _active_scopes(folder, target, packaged, mapping, aucdl['path'])
        elif names['naming'] == 'v2':
            receipt['aucdl_verification'] = {'status': 'unavailable', 'reason': 'PDK binding has no CDL mappings'}
        receipt['status'] = 'verified'
        if existing:
            changed = _changed_pins(libpath, packaged, mapping)
            _record_generation(libpath, target['cell'], written, previous, folder)
            _clear_unused(receipt, libpath, target, folder)
            receipt['virtuoso_refresh'] = _refresh_entry(target['library'], plan, libpath, folder, receipt)
            if changed:
                receipt['virtuoso_refresh']['changed_pins'] = changed
        receipt['profile'] = profile
        receipt['workspace_entry'] = prepare_workspace(receipt, profile, folder / 'workspace')
    except BaseException as exc:
        receipt['status'] = 'failed'
        receipt['error'] = str(exc)
        receipt['rollback'] = guard.rollback()
        _rollback_warnings(receipt)
        receiptio.dump(folder / 'native-receipt.json', receipt)
        raise
    receiptio.dump(folder / 'native-receipt.json', receipt)
    return receipt


def _post_interface_changes(new, old, touchstone=False):
    """([refusals], [warnings]) of the interface netlist-post reads against the one the export froze. The layout
    identity of a section is its ``geometry_hash`` (with its connection points); only an interface without one falls
    back to the section ``hash``. Anything else that changed (keepouts' provisional flag, clearance text, revisions,
    a later Flux delivery of the Passive) is a warning. The Passive ports must be the same; their order matters only
    for a frozen Touchstone model (else a warning)."""
    changed, notes = [], []
    if new['top'] != old['top']:
        changed.append('top')
    for key in ('active', 'top_assembly'):
        a, b = new.get(key) or {}, old.get(key) or {}
        if a.get('geometry_hash') and b.get('geometry_hash'):
            if a['geometry_hash'] != b['geometry_hash']:
                changed.append('%s geometry_hash' % key)
            elif a.get('connection_points') != b.get('connection_points'):
                changed.append('%s connection points' % key)
            elif a.get('hash') != b.get('hash'):
                notes.append('the interface %s section changed outside its geometry (%s); geometry_hash unchanged'
                             % (key, ', '.join(sorted(k for k in set(a) | set(b)
                                                      if a.get(k) != b.get(k) and k != 'hash'))))
        elif a.get('hash') != b.get('hash'):
            changed.append('%s hash' % key)
    ports, frozen = list((new.get('passive') or {}).get('port_order') or []), list((old.get('passive') or {}).get('port_order') or [])
    if sorted(ports) != sorted(frozen):
        changed.append('Passive ports')
    elif ports != frozen:
        (changed if touchstone else notes).append('Passive port order' + (' (the frozen Touchstone model uses the '
                                                                           'exported order)' if touchstone else
                                                                           ' changed (same ports)'))
    return changed, notes


def _record_export(made, path, generated, args):
    """The artifacts of an executed export: its receipt, which stands for the OA library, and the Active cells the
    extraction reads (the hash covers their CDL files; the index beside them names folders)."""
    from . import artifacts
    receipt = receiptio.load(path)
    made.about = receipt.get('design')
    if receipt.get('status') != 'verified':
        made.result = str(receipt.get('status'))
        return
    target, origin = receipt['target'], [artifacts.design_source(generated)]
    origin += [artifacts.source(kind, given) for kind, given in
               (('layout_interface', args.interface), ('passive_nport', args.snp)) if given]
    row = artifacts.file_row(made.folder, 'native_export', 'native_export', path, schema=receipt['schema'],
                             stage='native_export', made_from=origin,
                             facts={'lib': target['library'], 'cell': target['cell'],
                                    'cds_lib': (receipt.get('workspace_entry') or {}).get('cds_lib'),
                                    'library_path': target.get('library_path'), 'configs': receipt.get('configs')})
    made.rows.append(row)
    if receipt.get('active_cells'):
        index = Path(receipt['active_cells'])
        listed = json.loads(index.read_text())
        folder = Path(listed['cdl']).parent
        made.rows.append(artifacts.files_row(
            made.folder, 'active_cells', 'active_cells', folder, [Path(m['cdl']).name for m in listed['modules']],
            schema=listed['schema'], stage='native_export',
            made_from=[{'kind': row['kind'], 'hash': row['hash'], 'id': row['id']}],
            facts={'index': artifacts.relative(index, made.folder), 'lib': listed['lib'], 'top': listed['top']}))


def _record_post(made, result):
    """The package of a netlist-post run as its artifact. Its hash covers what is simulated (dut.scs and the Touchstone
    files); post.json, which names model files of this machine, has its own hash in ``facts``."""
    from . import artifacts, postpack
    from .common import read_json, sha256
    if result['package']['status'] != 'written':
        made.result = 'failed'
        return
    folder, inputs = Path(result['package']['folder']), result['inputs']
    post = read_json(folder / 'post.json')
    made.about = post['design']
    origin = [artifacts.source('native_export', inputs['receipt']), artifacts.source('layout_interface', inputs['interface'])]
    if inputs.get('touchstone'):
        origin.append(artifacts.source('passive_nport', inputs['touchstone']))
    if inputs.get('extraction'):
        origin.append(artifacts.source('extraction', inputs['extraction']))
    if inputs.get('leg_caps'):
        origin.append(artifacts.source('leg_caps', inputs['leg_caps']))
    made.rows.append(artifacts.files_row(
        made.folder, 'post_netlist', 'post_netlist', folder, postpack.simulated_files(post),
        schema=post['schema'], stage='netlist_post', made_from=origin, identity={'design_id': post['design'].get('design_id'), 'layout_id': post['layout_id']},
        facts={'subckt': post['dut']['subckt'], 'post': artifacts.relative(folder / 'post.json', made.folder),
               'post_sha256': sha256(folder / 'post.json'), 'em_status': post['em_status'],
               'corners': sorted(post['pvt']['process']), 'extraction_corner': (post['extraction'].get('corner') or {}).get('name'),
               'warnings': result['warnings'],
               **({'leg_caps': {k: post['leg_caps'][k] for k in ('capacitors', 'total_f')}} if post.get('leg_caps') else {})}))


def _post_design(receipt, interface):
    """Identity of the design a post-layout netlist belongs to: the generated folder the export was made from; for an
    export that did not record it, the design the layout interface names."""
    if receipt.get('design'):
        return dict(receipt['design'])
    family, _, variant = str(receipt.get('packaging') or '').partition('/')
    return {'design_id': (interface.get('versions') or {}).get('physical_identity'), 'source': 'layout interface',
            'graph_hash': receipt.get('design_graph_hash') or receipt.get('source_graph_hash'),
            'family': family or None, 'variant': variant or None, 'pdk': None}


def netlist_post(receipt_file, interface_file, output, *, dry_run=False, extraction=None, leg_caps=None):
    """The post-layout netlist of a verified split export whose Active view is extracted. ``output`` gets the
    netlister's run (``netlist-worker``), the netlist as a device under test (``post_netlist``, kernel/postpack.py) and
    the result as ``netlist-post.json``."""
    from .common import read_json, sha256
    from .identities import graph_hashes
    from .nport_presim import freeze_open_model
    from .split_schematic import passive_open_ports, post_status, validate_active_identity, verify_frozen_touchstone

    receipt_file, interface_file = Path(receipt_file).resolve(), Path(interface_file).resolve()
    receipt = receiptio.load(receipt_file)
    if receipt.get('status') != 'verified' or receipt.get('hierarchy_mode') != 'split':
        raise ValueError('config_post needs a verified split native export')
    if not receipt.get('interface'):
        raise ValueError('config_post needs a physical interface; this export is schematic-only')
    interface = read_json(interface_file)
    em = validate_active_identity(interface)       # EM freshness: warning + em_status (cross-tool, principle 3)
    if leg_caps:
        from . import legcaps
        given = legcaps.load(leg_caps)
        leg_caps = (given, receipt['hierarchy']['ACTIVE'], legcaps.check(given, interface))
    frozen_interface = Path(receipt['interface'])
    old = read_json(frozen_interface)
    post = receipt['post']
    if post['snp']:
        verify_frozen_touchstone(interface, post['snp'], post.get('touchstone_identity'))
    changed, notes = _post_interface_changes(interface, old, touchstone=bool(post['snp']))
    if changed:
        raise ValueError('config_post interface geometry or ports changed (%s). Regenerate native views.'
                         % '; '.join(changed))
    reduction = None
    if post['snp'] and not post.get('reduction'):
        raise ValueError('config_post has no frozen Passive reduction receipt. Regenerate native views.')
    packaged = read_json(frozen_interface.with_name('packaged-graph.json'))
    if receipt['packaged_graph_hash'] not in graph_hashes(packaged):
        raise ValueError('config_post packaged graph differs from the frozen release')
    if post['snp']:
        identity = post['touchstone_identity']
        opened = passive_open_ports(packaged, identity)
        reduction = freeze_open_model(post['snp'], identity, opened, frozen=post['reduction'])
    target = receipt['target']
    libpath = Path(target['library_path'])
    active = libpath / receipt['hierarchy']['ACTIVE'] / 'av_extracted'
    attached = post_status(interface, interface_file.parent, snp=post['snp'] or None,
                           av_extracted=(active / 'master.tag').is_file(), em=em)
    cross = {'em_status': em['em_status'], 'warnings': list(em['warnings']) + notes}
    if reduction:
        cross['warnings'] += [w for w in identity.get('warnings', ()) if w not in cross['warnings']]
    if attached['status'] == 'blocked':
        raise ValueError(attached['reason'])
    selected = _nport_sim_view(reduction) if reduction else attached['passive_view']
    if selected != receipt['configs']['config_post']:
        raise ValueError('config_post Passive view changed. Regenerate native views for this Touchstone file.')
    if dry_run:
        return {'status': 'ready', 'view': selected, 'output': str(Path(output).resolve()),
                'active': str(active), 'reduction': reduction, **cross}
    binding = {'model_includes': receipt.get('model_includes', [])}
    target = dict(target, cds_lib=_recorded_workspace(receipt))
    output = Path(output).resolve()
    output.mkdir(parents=True, exist_ok=True)
    listing, path = _netlist_layout(output / 'netlist-worker', 'config_post', packaged, binding,
                                    target, libpath, receipt['profile'], None,
                                    receipt.get('config_model_overrides', {}).get('av_extracted', ()))
    _require_views(path, 'av_extracted', [receipt['hierarchy']['ACTIVE']])
    result = {'status': 'verified', 'path': str(path), 'worker': listing, **cross}
    if reduction:
        split = {'nport_order': identity['port_order'],
                 'nport_reference': identity['ring']['nport_reference']}
        result['reduction'] = reduction
        result['nport_verification'] = _accept_nport(path, receipt['hierarchy']['PASSIVE'], split, reduction)
    else:
        _require_views(path, selected, [receipt['hierarchy']['PASSIVE']])
        magnetic_view = receipt.get('fit_verification', {}).get('magnetic_view')
        if selected == 'schematic_fit' and magnetic_view:
            _require_views(path, magnetic_view, receipt['flux_inductors'])
    from . import postpack
    folder = output / postpack.FOLDER
    try:
        record = postpack.write(path, folder, packaged, _post_design(receipt, interface),
                                nport={'port_order': reduction['kept_ports'], 'reference': split['nport_reference']}
                                if reduction else None, em_status=em['em_status'],
                                extraction=postpack.extraction_record(extraction, receipt['hierarchy']['ACTIVE']) if extraction else None,
                                leg_caps=leg_caps)
        result['package'] = {'status': 'written', 'folder': str(folder), 'dut': str(folder / 'dut.scs'),
                             'post': str(folder / 'post.json'), 'sha256': record['dut']['sha256']}
    except (ValueError, OSError) as exc:
        if leg_caps:
            raise                    # asked for with the leg capacitances: nothing without them stands for it
        # the netlist itself is good; without the package the measurements cannot take it as their circuit
        result['package'] = {'status': 'failed', 'error': str(exc)}
        result['warnings'].append('no post-layout netlist package: ' + str(exc))
    result['inputs'] = {'receipt': str(receipt_file), 'receipt_sha256': sha256(receipt_file),
                        'interface': str(interface_file), 'interface_sha256': sha256(interface_file),
                        **({'touchstone': str(post['snp']), 'touchstone_sha256': sha256(post['snp'])} if post['snp'] else {}),
                        **({'extraction': str(Path(extraction).resolve()), 'extraction_sha256': sha256(extraction)}
                           if extraction else {}),
                        **({'leg_caps': leg_caps[0]['path'], 'leg_caps_sha256': leg_caps[0]['sha256']} if leg_caps else {})}
    receiptio.dump(output / 'netlist-post.json', result)
    return result


def _selection_applied(specs, interface, project):
    """Report whether an external interface implements the selected magnet structures: (applied, mismatches).
    A difference between the selection and what the layout drew is a cross-tool rule (principle 3): the export
    goes on with the interface's magnets, applied = 'mismatch' and each difference listed (the caller warns)."""
    if not specs:
        return 'stock', []
    if interface is None:
        return 'not_applied', []
    drawn = {m['name']: m.get('structure') or (m.get('design') or {}).get('model')
             for m in (interface.get('passive') or {}).get('magnets') or []}
    wrong = {k: (v['structure'], drawn.get(k)) for k, v in specs.items() if drawn.get(k) != v['structure']}
    if wrong:
        return 'mismatch', ['the layout interface does not draw the selected magnet structure: %s selected %s / '
                            'interface %s' % (k, a, b) for k, (a, b) in sorted(wrong.items())]
    from . import passive_select
    bad = passive_select.interface_mismatch(project, specs, interface)
    if bad:
        return 'mismatch', ['the layout interface differs from the magnetic selection: ' + x for x in bad]
    return 'interface', []


def _magnetic_requests(report):
    requests = {'IND_TANK': report['inductor']['flux']}
    requests.update({'IND_TAIL': row['flux'] for row in report.get('tail', []) if row['instance'] == 'L_TAIL'})
    return requests


def _drawn_magnets(project, graph):
    """passive_select.drawn_magnets of a generated design; {} when the magnets cannot be told (the cells then keep the
    symbol of the structure pack, without a GND pin)."""
    from . import naming, passive_select
    try:
        return passive_select.drawn_magnets(dict(project, naming=naming.version(graph)),
                                            passive_select._lib_or_none(project))
    except (ValueError, KeyError, OSError):
        return {}


def _passive_selection(project):
    """Return the selection record and the specs used to check an external interface."""
    if not project.get('magnetics'):
        return None, {}
    from . import fluxlink, passive_select
    try:
        lib = passive_select.library_for(project)
    except (fluxlink.FluxUnavailable, OSError):
        lib = None
    rec = passive_select.record(project, lib)
    if rec is None:
        return None, {}
    if lib is None:
        rec['flux'] = None
    specs = passive_select.switch_specs(project, lib)
    return rec, specs


# canonical parameters whose value changes the drawn layout (device geometry, counts, capacitor / resistor geometry)
LAYOUT_PARAMETERS = frozenset({'l', 'w', 'nf', 'm', 'nfin', 'nx', 'ny', 'nh', 'nv', 'c', 's', 'r', 'parallel',
                               'segments', 'mf', 'lr', 'wr', 'nr', 'fingers', 'multi', 'nfinger', 'area', 'length',
                               'width', 'spacing'})


def preflight_changes(before, after):
    """([layout-relevant changes], [other changes]) between the generated graph and the one the CDF preflight
    regenerated: 'cell/instance.parameter old -> new'. A changed master / model, an added or removed instance or a
    LAYOUT_PARAMETERS value changes the layout; any other parameter (a statistics or model switch) does not."""
    def index(g):
        return {(c['name'], i['name']): i for c in [g, *g.get('subcircuits', [])] for i in c['instances']}
    a, b = index(before), index(after)
    layout, other = [], []
    for key in sorted(set(a) ^ set(b)):
        layout.append('%s/%s %s' % (key[0], key[1], 'removed' if key in a else 'added'))
    for key in sorted(set(a) & set(b)):
        x, y = a[key], b[key]
        for field in ('master', 'model', 'model_override', 'binding_role', 'role'):
            if x.get(field) != y.get(field):
                layout.append('%s/%s.%s %s -> %s' % (key[0], key[1], field, x.get(field), y.get(field)))
        px, py = x.get('parameters') or {}, y.get('parameters') or {}
        for name in sorted(set(px) | set(py)):
            if px.get(name) != py.get(name):
                (layout if name in LAYOUT_PARAMETERS else other).append(
                    '%s/%s.%s %s -> %s' % (key[0], key[1], name, px.get(name), py.get(name)))
    return layout, other


def readback_free_hashes(project, graph, binding):
    """Graph hashes of the design without the PDK values an earlier build wrote into the project
    (``cdf_parameter_overrides``): a layout made for that design still fits. Empty when one of the values changes the layout."""
    if not project.get('cdf_parameter_overrides'):
        return set()
    from .generator import make_graph
    from .identities import graph_hashes
    before = {k: v for k, v in project.items() if k != 'cdf_parameter_overrides'}
    plain, _ = make_graph(dict(before, binding={k: v for k, v in binding.items() if k != 'cdf_limits'}))
    return set() if preflight_changes(plain, graph)[0] else graph_hashes(plain, binding)


def _preflight_reason(layout_changes):
    if not layout_changes:
        return ''
    shown = layout_changes[:12]
    return ('; the CDF preflight changed layout parameters (%s%s), so the layout must be redrawn from the resolved '
            'design (or export with --no-cdf-preflight)' % ('; '.join(shown),
                                                            ' and %d more' % (len(layout_changes) - 12)
                                                            if len(layout_changes) > 12 else ''))


def export_generated(generated, target, output_dir, execute=False, cancel_event=None, flat=False, decap_from=None,
                     hierarchy=None, interface=None, snp=None, segmented_fit=None, flux_interface=None,
                     magnet_views=None, no_layout=False, confirm=None, no_cdf_preflight=False):
    """Export a generated design directory. Uses the packaged hierarchy (schematic.py) when the
    family/variant has a packaging spec, else the legacy flat tile export."""
    from .common import write_json
    from .identities import graph_hashes
    from .lvs_cdl import decap_from as read_decap
    from .schematic import prepare
    generated = Path(generated)
    from . import runner
    if not runner._LIBRARY['name'] and target.get('library'):
        runner.set_lock_library(target['library'])      # {library} of the site lock in CLI runs
    graph = json.loads((generated / 'graph.json').read_text())
    # the extracted layout is netlisted from these views: never with the PDK's pre-layout model options
    binding = pdkparams.heal_models(prelayout.strip(json.loads((generated / 'binding.json').read_text())))
    project = json.loads((generated / 'project.json').read_text())
    # the design the caller named, whatever the preflight does (source_graph_hash is the graph actually exported)
    manifest = generated / 'manifest.json'
    recorded = json.loads(manifest.read_text()) if manifest.is_file() else {}
    design_hash = recorded.get('graph_hash')
    named_design = {'design_id': recorded.get('physical_identity'), 'graph_hash': design_hash, 'family': graph.get('family'),
                    'variant': graph.get('variant'), 'pdk': (binding.get('pdk') or {}).get('id') or project.get('pdk')}
    adjusted = None
    source_hashes = set()           # graph hashes of the design as generated, accepted when the preflight changed no layout
    layout_changes, other_changes = [], []
    preflight_notes = []
    preflight_info = []
    cross_warnings = []             # cross-tool rules (principle 3): warnings in the receipt, never a refusal
    if execute and no_cdf_preflight:
        preflight_notes.append('CDF preflight skipped (--no-cdf-preflight): array and device CDF values were not '
                               'probed in the PDK; the schematic uses the generated values')
    elif execute:
        from .common import electrical_hash
        from .generator import generate
        from .pdkreg import workspace_of

        mapping = target.get('workspace') or cdfprobe.workspace(binding) or workspace_of(binding)
        if mapping and (cdfprobe.array_cases(graph, binding)[0] or cdfprobe.device_cases(graph, binding)):
            out = Path(output_dir).resolve()
            profile = load_profile(target.get('profile'), fallback=binding.get('profile'))
            try:
                revised, resolved = cdfprobe.preflight_arrays(graph, dict(project, binding=binding),
                                                              mapping=mapping, profile=profile,
                                                              runtime=out / 'cdf-preflight',
                                                              cancel_event=cancel_event, warnings=preflight_notes,
                                                              notes=preflight_info)
            except (ValueError, OSError, RuntimeError) as error:
                slow = isinstance(error, TimeoutError)        # run it again; leaving the check out is no answer to a busy host
                receiptio.dump(out / 'native-receipt.json', {'status': 'failed', 'stage': 'array CDF preflight',
                                                        'error': str(error), **({} if slow else {'escape': '--no-cdf-preflight'}),
                                                        'design_graph_hash': design_hash,
                                                        'preflight_changes': {'layout': [], 'other': []}})
                if error.args and isinstance(error.args[0], str) and not slow:
                    error.args = (error.args[0] + ' (the CDF preflight could not run; --no-cdf-preflight exports '
                                  'without it, with a warning)',) + error.args[1:]
                raise
            if electrical_hash(revised) != electrical_hash(graph):
                from uuid import uuid4
                adjusted = out / ('resolved-design-' + uuid4().hex[:8])
                generate(resolved, adjusted)
                generated = adjusted
                source_graph, source_binding = graph, binding
                graph = json.loads((generated / 'graph.json').read_text())
                project = json.loads((generated / 'project.json').read_text())
                layout_changes, other_changes = preflight_changes(source_graph, graph)
                if not layout_changes:
                    # only values that do not change the layout (a statistics / model switch, ...): an interface or
                    # layout receipt made from the design as generated still belongs to it
                    source_hashes = graph_hashes(source_graph, source_binding)
                    if other_changes:
                        preflight_info.append('CDF preflight adopted PDK values that do not change the layout (%s); '
                                              'a layout interface of the generated design is accepted'
                                              % ', '.join(other_changes))
            binding = prelayout.strip(resolved['binding'])
            if interface is not None or decap_from is not None:
                source_hashes = set(source_hashes) | readback_free_hashes(project, graph, binding)
            if binding.get('cdf_limits'):
                write_json(out / 'resolved-binding.json', binding)
    from .resistors import require_faithful_export
    require_faithful_export(graph, binding)
    fam, var = project.get('family'), project.get('variant')
    from . import split_schematic
    from .hierarchy import mode_of
    mode = mode_of(graph, hierarchy)
    # Program-built models have no PDK master. Split config decks restore them
    # during netlisting. Other exports retain their existing model advisory.
    over = sorted({'%s/%s -> %s' % (g['name'], i['name'], i['model_override'])
                   for g in _graphs(graph) for i in g['instances'] if i.get('model_override')})
    if over and (flat or mode != 'split'):
        Path(output_dir).mkdir(parents=True, exist_ok=True)
        (Path(output_dir) / 'MODEL_OVERRIDES.txt').write_text(
            'Simulated with program-built models that have no PDK master; the native schematic uses the PDK device of '
            'the role instead (re-simulate natively before sign-off):\n' + '\n'.join(over) + '\n')
    selection, switch_specs = _passive_selection(project)
    if mode == 'split' and not flat and not split_schematic.supports_split(graph):
        raise ValueError('Split schematic needs a naming-v2 graph with supported magnetic roles')
    if (interface is not None or snp or segmented_fit or flux_interface is not None) and (flat or mode != 'split'):
        raise ValueError('Interface, Touchstone and segmented fit require split schematic export')
    if no_layout and (flat or mode != 'split' or any(x is not None for x in
                                                    (interface, snp, segmented_fit, flux_interface))):
        raise ValueError('--no-layout chooses the logical split: hierarchy split without interface / Passive snp / fit')
    magnet_models = None
    if magnet_views and magnet_views != 'ideal':
        # per-magnet views (docs/PASSIVE.md "Electrical model"): need no interface; the Passive-level --snp /
        # --segmented-fit still do
        from .passive_model import native_models
        magnet_models = native_models(project, {'em': 'nport', 'em_fit': 'fit'}.get(magnet_views, magnet_views))
    if flat or not (fam and var):
        if magnet_models:
            raise ValueError('Per-magnet views require a packaged hierarchy')
        if decap_from is not None:
            raise ValueError('A layout DECAP receipt requires hierarchical native export')
        res = export(graph, binding, target, output_dir, execute, cancel_event, confirm=confirm)
    else:
        source = json.loads(Path(decap_from).read_text()) if isinstance(decap_from, (str, Path)) else decap_from
        report = (source.get('report') or source) if source else {}
        design = report.get('design') or {}
        if design and (
            (design.get('family'), design.get('variant')) != (fam, var)
            or (design.get('graph_hash') is not None
                and design['graph_hash'] not in graph_hashes(graph, binding) | source_hashes)
        ):
            raise ValueError('Layout receipt belongs to a different generated design'
                             + _preflight_reason(layout_changes))
        decap = read_decap(source)
        if mode == 'split' and not no_layout:
            if interface is None and (source or {}).get('schema') == 'vco.interface.v1':
                interface = decap_from
            if interface is None and isinstance(decap_from, (str, Path)):
                candidate = Path(decap_from).with_name('interface.json')
                if candidate.is_file():
                    interface = candidate
            if interface is None and (generated / 'interface.json').is_file():
                interface = generated / 'interface.json'
        interface_dir = None
        em = None
        if isinstance(interface, (str, Path)):
            path = Path(interface).resolve()
            interface = json.loads(path.read_text())
            interface_dir = path.parent
        if interface is not None:
            if mode != 'split':
                raise ValueError('The schematic interface requires hierarchy split')
            try:
                em = split_schematic.validate_interface(interface, graph, target['cell'], binding=binding,
                                                        accept=source_hashes)
            except ValueError as error:
                if 'graph_hash' in str(error) and layout_changes:
                    raise ValueError(str(error) + _preflight_reason(layout_changes)) from error
                raise
        logical_split = mode == 'split' and interface is None
        requests = {}
        geometry_source = 'Ideal magnetic graph'
        if mode != 'split' and 'inductor' in report:
            # Existing flat receipt inputs carry per-magnet requests directly.
            from . import packs
            fab = graph.get('fabrication', {})
            styles = (packs.setting(fam, 'native', 'magnetic_styles', {}) or {}).get(var) or ()
            if (styles and fab.get('status') == 'applied' and fab.get('capacitor', {}).get('array') == 'mom'
                    and all(b['style'] in styles for b in graph.get('bank_style', {}).values())):
                requests = _magnetic_requests(report)
                expected = set(packs.setting(fam, 'native', 'expected_magnets', ['IND_TANK']))
                if requests.keys() != expected:
                    raise ValueError('Layout receipt is missing magnetic cells: ' + ', '.join(sorted(expected - requests.keys())))
        if logical_split and (snp or segmented_fit or flux_interface is not None):
            raise ValueError('Supply a vco.interface.v1 from the external layout tool using --interface')
        if interface:
            if flux_interface is not None:
                from .common import read_json
                flux = read_json(flux_interface) if isinstance(flux_interface, (str, Path)) else flux_interface
                em = split_schematic.validate_active_identity(interface, flux)
            delivered_decap = read_decap(interface)
            if decap is not None and decap != delivered_decap:
                raise ValueError('Layout DECAP receipt differs from interface.active.decap')
            decap = delivered_decap
        for cell in _graphs(graph):
            for inst in cell['instances']:
                provenance = inst.setdefault('provenance', {})
                provenance['cdf_source'] = [cell['name'], inst['name']]
        prep = prepare(fam, var, graph=graph, binding=binding, magnetic_requests=requests, decap=decap,
                       magnets=None if interface else _drawn_magnets(project, graph), split_interface=interface, logical_split_cell=target['cell'] if logical_split else None)
        if prep['split']:
            from . import bank_device
            switch = bank_device.selection(project)
            if switch is None:
                # Old generated projects store the effective choice in device
                # bindings rather than the project field.
                devices = [i for g in _graphs(graph) for i in g['instances'] if i['name'] == 'MSW']
                switch = (bank_device.MODEL if any(i.get('binding_role') == bank_device.ROLE for i in devices)
                          else bank_device.LEGACY if any(i.get('model_override') for i in devices) else bank_device.RF)
            prep['switch_device'] = switch
            prep['registers'] = project.get('registers', {})
            geometry_source = ('Passive geometry and leg constraints from the layout interface' if interface
                               else 'Ideal magnetic graph and logical split contacts')
            prep['post'] = (split_schematic.post_status(interface, interface_dir, snp, em=em) if interface else
                            {'status': 'blocked', 'reason': 'Supply vco.interface.v1 from the external layout tool for post-layout netlisting.',
                             'passive_view': 'schematic_fit', 'snp': ''})
            if prep['post']['snp']:
                prep['post']['touchstone_identity'] = split_schematic.touchstone_identity(interface, prep['post']['snp'])
            if segmented_fit:
                prep['segmented_fit'] = str(Path(segmented_fit).resolve())
        prep['array_source'] = graph
        prep['magnetic_geometry_source'] = geometry_source
        if magnet_models:
            prep['magnet_models'] = magnet_models
        if no_layout:
            prep['no_layout'] = True
        if em is not None:
            # cross-tool EM freshness (principle 3): recorded, never refused here
            prep['em_status'] = em['em_status']
            cross_warnings.extend(em['warnings'])
        if cross_warnings:
            prep['cross_tool_warnings'] = list(dict.fromkeys(cross_warnings))
        if selection is not None:
            selection['applied'], mismatch = _selection_applied(switch_specs, interface, project)
            if mismatch:
                selection['mismatch'] = mismatch
                cross_warnings.extend('Passive selection: ' + x for x in mismatch)
            prep['passive_selection'] = selection
        res = export_layout(prep, target, output_dir, execute, cancel_event, confirm=confirm)
    if over and isinstance(res, dict) and res.get('hierarchy_mode') != 'split':
        res.setdefault('warnings', []).append('%d instance(s) simulated with program-built models; native schematic uses '
                                              'the PDK device (MODEL_OVERRIDES.txt)' % len(over))
    if isinstance(res, dict):
        res['design_graph_hash'] = design_hash
        res['design'] = named_design
        res['preflight_changes'] = {'layout': layout_changes, 'other': other_changes}
    if isinstance(res, dict) and preflight_notes:
        res.setdefault('warnings', []).extend(preflight_notes)
    if isinstance(res, dict) and preflight_info:
        # non-scaling values the PDK sets: adopted silently (INFO lines, no warning)
        res.setdefault('notes', []).extend(preflight_info)
    if adjusted is not None:
        res['resolved_design'] = str(adjusted)
        if project.get('cdf_parameter_overrides'):
            # the PDK values the preflight adopted: the project of the resolved design carries them
            res['cdf_parameter_overrides'] = project['cdf_parameter_overrides']
    if isinstance(res, dict) and res.get('status') != 'failed':
        # MCO variable profile next to the receipt (docs/NATIVE.md "MCO variable profile"); never blocks the export
        from . import mco_profile
        mco_profile.attach(res, output_dir, generated, binding=binding)
    receipt_file = Path(output_dir) / 'native-receipt.json'
    if execute and isinstance(res, dict):            # a dry export writes no receipt
        receiptio.dump(receipt_file, res)
    return res


if __name__ == '__main__':
    main()
