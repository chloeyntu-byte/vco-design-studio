"""ISF Explorer handoff: generate, export DUT, delegate TB and ISF preparation."""
import copy
import json
from pathlib import Path
import uuid
from ..kernel.common import read_json


def cli_register(sub):
    parser=sub.add_parser('isf',help='prepare the selected design for ISF Explorer through VCO TB Generator')
    parser.add_argument('--project',required=True)
    parser.add_argument('--code',action='append',default=[],metavar='BANK=INTEGER')
    parser.add_argument('--output')
    parser.add_argument('--level', choices=('L-a', 'L-b', 'L-c', 'L-d'), default='L-d',
                        help='DUT export, TB fixture, oscillator Maestro test, or ISF Explorer preparation')
    parser.add_argument('--open-ui',action='store_true')
    parser.add_argument('--gm',default=None,help='single gm occurrence; absent selection remains a blocking UI input')


def cli_dispatch(args):
    if args.command!='isf':return None
    if args.level != 'L-d' and (args.open_ui or args.gm):
        raise ValueError('--gm and --open-ui require --level L-d')
    from . import integrations
    from ..kernel.generator import generate, resolve_project, set_codes
    from ..kernel import site
    project=resolve_project(read_json(args.project));codes={}
    integrations.require_isf(args.level)
    for text in args.code:
        key,value=text.split('=',1)
        if key in codes:raise ValueError('duplicate bank code: '+key)
        codes[key]=int(value)
    project=set_codes(project,codes)
    output=Path(args.output or site.runs_root()/'isf'/uuid.uuid4().hex[:12]).resolve()
    if output.exists() and any(output.iterdir()):raise FileExistsError('ISF output must be new or empty')
    generate(project,output/'generated')
    result=integrations.prepare_isf(output/'generated',output/'explorer',open_ui=args.open_ui,gm=args.gm,completeness=args.level)
    return result,0 if result['status'] in ('dut_ready', 'fixture_ready', 'prepared', 'ready') or args.open_ui and result.get('ui',{}).get('status')=='opened' else 2


def _source_cds(project, binding, native_profile):
    """The cds.lib that defines the libraries of the design's PDK: the binding's own, the project's work library, the
    workspace of the PDK on this host, then the site's isf_native.cds_lib."""
    from ..kernel import worklib
    from ..kernel.pdkreg import workspace_of
    workspace = workspace_of(binding)
    chosen = worklib.from_project(project, site_fallback=False) or {}
    for path in (binding.get('cds_lib'), chosen.get('cds_lib'), workspace and str(Path(workspace) / 'cds.lib'),
                 native_profile.get('cds_lib')):
        if path and Path(path).is_file():
            return Path(path).resolve()
    raise ValueError('No readable cds.lib for this PDK: choose a work library (launch worklib set), or set '
                     'pdk_workspaces.<pdk id> or isf_native.cds_lib in the site profile')


def prepare(data, output, open_ui=False, gm=None, native_binding=None, completeness='L-d'):
    """Export a private DUT and build the requested VCO testbench level. Runs in the process of the tool (toolrun.py)."""
    from ..kernel import site, native
    from ..kernel.pdk import load_profile
    from ..kernel.exttools import module, root
    from ..kernel.toolrun import write
    generated=Path(data['generated_dir'])
    tbroot=root('tbgen')
    binding=copy.deepcopy(native_binding or json.loads((generated/'binding.json').read_text()))
    native_profile=site.load().get('isf_native',{})
    if any(not row.get('library') for row in binding.get('roles',{}).values()):
        if not native_profile.get('binding'):raise ValueError('Select a native PDK binding in site.isf_native.binding')
        resolved=json.loads(Path(native_profile['binding']).read_text())
        resolved['model_includes']=binding['model_includes'];binding=resolved
    source_cds=_source_cds(data['project'],binding,native_profile)
    token=uuid.uuid4().hex[:12]
    dutlib='ISF_DUT_'+token; tblib='ISF_TB_'+token
    dutpath=output/'dut'/'oa'/dutlib
    dutpath.parent.mkdir(parents=True)
    # The validated native flat exporter preserves occurrence names from tb.scs.
    graph=json.loads((generated/'graph.json').read_text())
    export=output/'dut';target=dict(library=dutlib,cell='VCO_DUT',library_path=str(dutpath))
    body,expected,mapping,_=native.build_script(graph,binding,target,export)
    # VCO TB Generator owns the private native process and resource locks.
    tbgen = module('tbgen', 'vco_tbgen')
    from vco_tbgen.native import execute
    profile = load_profile(fallback=binding.get('profile'))
    runtime = {key: profile[key] for key in ('virtuoso', 'environment_script', 'timeout_seconds', 'min_free_bytes')
               if key in profile}
    runtime['min_free_bytes'] = max(2 * 1024**3, runtime.get('min_free_bytes', 0))
    receipt = execute("simulator('spectre)\n" + body, export/'native', str(source_cds), dutlib, runtime=runtime)
    from ..kernel.schematic_bus import control_ports, drawing_graph, member_aliases
    from ..kernel.schematic_bus import apply_native_control_ports
    receipt['connectivity'] = native._verify_readback(export, expected, drawing_graph(graph), mapping)
    # the DUT's control words are OA buses (MAIN<n:0>); the fixture spec follows its member names
    receipt.update(control_ports=control_ports(graph), control_bit_aliases=member_aliases(graph))
    write(export/'export-receipt.json', receipt)
    cds = output/'source-cds.lib'
    cds.write_text('INCLUDE '+json.dumps(str(source_cds))+'\nDEFINE '+dutlib+' '+json.dumps(str(dutpath))+'\n')
    dut = dict(lib=dutlib, cell='VCO_DUT', view='schematic')
    maestro = dict(lib=tblib, cell='VCO_ISF' if completeness == 'L-d' else 'VCO_TB',
                   view='maestro', test='HB_ISF' if completeness == 'L-d' else 'HB_OSCILLATOR')
    if completeness == 'L-a':
        prepared = tbgen.dut_only(dut, str(cds), workspace=output, runtime=runtime)
    elif completeness in ('L-b', 'L-c'):
        spec = tbgen.from_design_lab(generated, dut=dut, workspace=output, cds_lib=cds,
                                     library_path=output/'oa'/tblib, maestro=maestro, completeness=completeness)
        apply_native_control_ports(spec, receipt)
        spec['runtime'] = runtime
        write(output/'tbgen-spec.json', spec)
        prepared = tbgen.materialize(spec)
    else:
        prepared = None
    if prepared is not None:
        write(output/'tbgen-prepared.json', prepared)
        return dict(schema='vco.tb-handoff.v1', tool='tbgen', status=prepared['status'],
                    completeness=completeness, output=str(output), dut=dut, prepared=prepared)

    api = module('isf', 'isf_tool.api')
    overrides = dict(extensions=dict(tbgen_spec=dict(runtime=runtime)))
    if gm:overrides['gm']=dict(target_instance=gm)
    isf_spec = tbgen.from_design_lab(generated, dut=dut, workspace=output, cds_lib=cds,
                                     library_path=output/'oa'/tblib, maestro=maestro, completeness='L-b')
    apply_native_control_ports(isf_spec, receipt)
    response=api.prepare_from_design_lab(str(generated),workspace=str(output),dut=dut,
            cds_lib=str(cds),library_path=str(output/'oa'/tblib),maestro=maestro,
            tbgen_root=str(tbroot),overrides=overrides,tbgen_spec=isf_spec)
    write(output/'isf-prepare.json',response)
    result=dict(schema='vco.isf-handoff.v1',tool='isf',status=response['status'],prepare=response,output=str(output),completeness=completeness)
    if response['status'] == 'ready':
        prepared = api.materialize(response['spec_path'], spec_hash=response['spec_hash'])
        write(output/'isf-materialized.json', prepared)
        result['materialized'] = prepared
        if prepared['status'] != 'prepared':
            result['status'] = 'failed'
    if open_ui and result['status'] != 'failed':
        result['ui']=api.open_ui(response['spec_path'],workspace=str(output))
        if result['ui']['status']!='opened':result['status']='failed'
    return result
