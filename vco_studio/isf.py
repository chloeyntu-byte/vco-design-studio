"""ISF Explorer handoff: generate, export DUT, delegate TB and ISF preparation."""
from pathlib import Path
import uuid
from .common import read_json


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
    from .generator import generate, resolve_project, set_codes
    from . import site
    project=resolve_project(read_json(args.project));codes={}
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
