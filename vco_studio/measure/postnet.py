"""The post-layout netlist package as the device under test of ``run_tests(post=DIR)``.

``DIR`` is the folder ``native netlist-post`` writes (``vco.post_netlist.v1``, kernel.postpack): ``dut.scs`` with the
extracted circuit as the subcircuit of the design (same name, same ports in the same order), ``post.json``, and the
S-parameter files of the magnets.  Only the DUT netlist, the port map and the model sections come from it; fixture,
registers, excitation, states and conditions stay those of the design directory.

    package = load(DIR, facts)              # facts: points.design_facts(design_dir); PostError before anything runs
    package['layout_id']                    # the one post.json states; None for a package without it
    request = restate(tb_request, package)  # the TB request of the design with the package as its DUT

Measured on it: ``TESTS``.  The other tests ask for nodes or parts an extracted circuit does not have (the core without
its transconductance, the bank alone, the second-harmonic return path, the bias replica): they are not applicable there,
their row has the status ``skipped`` and no solver process starts."""
import copy
import re
from pathlib import Path

from ..kernel.common import read_json, sha256
from ..kernel.postpack import SCHEMA, simulated_files
from ..kernel.vendored import artifacts

TESTS = ('OSC_HB', 'OSC_PN', 'OSC_START')
_FILE = re.compile(r'(?<![\w.\\])file[ \t]*=[ \t]*"([^"\n]+)"')
UNKNOWN_CORNER = 'not stated'
UNKNOWN_LAYOUT = 'unknown'


class PostError(ValueError):
    """The package cannot stand for the design (invalid input)."""


def _header(text, name):
    found = re.search(r'(?m)^[ \t]*subckt[ \t]+%s(?![\w.\\])((?:\\\n|[^\n])*)' % re.escape(name), text)
    return None if found is None else found[1].replace('\\\n', ' ').split()


def load(folder, facts):
    """The checked package of a design (module docstring): {'folder', 'dut', 'subckt', 'ports', 'layout_id', 'files'
    ({name: sha256} of what is simulated: dut.scs and the S-parameter files), 'content' (the hash over them),
    'post_sha256', 'models', 'pvt', 'corners_missing', 'parasitic_corner', 'parameters_written', 'em_status', 'nets'}."""
    folder = Path(folder).resolve()
    path = folder / 'post.json'
    if not path.is_file():
        raise PostError('%s holds no post-layout netlist package (post.json is missing; native netlist-post writes it '
                        'to <output>/post_netlist)' % folder)
    try:
        doc = read_json(path)
        if doc.get('schema') != SCHEMA:
            raise PostError('%s: schema %r, not %s' % (path, doc.get('schema'), SCHEMA))
        dut, design = doc['dut'], doc['design']
        name, subckt, ports, models = dut['file'], dut['subckt'], [str(p) for p in dut['ports']], doc['models']
        nport = [(row['file'], row['sha256']) for row in doc.get('nport') or []]
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        if isinstance(exc, PostError):
            raise
        raise PostError('%s cannot be read (%s: %s)' % (path, type(exc).__name__, exc)) from exc
    # a design with EM magnets differs from the exported one only by the magnets, which the package has itself
    if design.get('design_id') not in (facts['design_id'], facts.get('ideal_magnet_id') or facts['design_id']):
        raise PostError('the post-layout netlist belongs to another design: design_id %s in %s, %s in %s'
                        % (design.get('design_id'), path, facts['design_id'], facts['design_dir']))
    for row, digest in [(name, dut.get('sha256'))] + nport:
        if Path(row).name != row or not (folder / row).is_file():
            raise PostError('file of the post-layout netlist is missing: %s' % (folder / row))
        if sha256(folder / row) != digest:
            raise PostError('%s is not the file post.json names (its sha256 differs)' % (folder / row))
    graph = read_json(Path(facts['design_dir']) / 'graph.json')
    want = [port['name'] for port in graph['ports']]
    if subckt != graph.get('name', subckt) or ports != want:
        raise PostError('the ports of the post-layout netlist are not those of the design: %s (%s) in post.json, %s (%s) in '
                        'graph.json' % (subckt, ' '.join(ports), graph.get('name'), ' '.join(want)))
    text = (folder / name).read_text()
    if _header(text, subckt) != ports:
        raise PostError('%s does not define the subcircuit %s with the ports of post.json' % (folder / name, subckt))
    loose = sorted(set(_FILE.findall(text)) - {row for row, _digest in nport})
    if loose:
        raise PostError('%s names files that are not part of the package: %s' % (folder / name, ', '.join(loose[:3])))
    files = artifacts.listing(folder, simulated_files(doc))
    content = artifacts.files_hash(files)
    if doc.get('layout_id') not in (None, content):
        raise PostError('the files of %s are not those of its layout_id (%s, now %s): the package was changed'
                        % (folder, doc['layout_id'], content))
    corner = (doc.get('extraction') or {}).get('corner') or {}
    return {'folder': str(folder), 'dut': str(folder / name), 'subckt': subckt, 'ports': ports, 'files': files,
            'layout_id': doc.get('layout_id'), 'content': content, 'post_sha256': sha256(path), 'models': copy.deepcopy(models),
            'pvt': copy.deepcopy(doc.get('pvt') or {}), 'corners_missing': dict(doc.get('corners_missing') or {}),
            'parasitic_corner': {'name': corner.get('name') or UNKNOWN_CORNER, 'source': corner.get('source'),
                                 'rules_sha256': corner.get('rules_sha256')},
            'parameters_written': dict(doc.get('parameters_written') or {}), 'em_status': doc.get('em_status'),
            'leg_caps': copy.deepcopy(doc.get('leg_caps')), 'nets': set(ports) | set(dut.get('internal_nets') or [])}


def summary(package):
    """What a receipt and the manifest of the table keep of a package."""
    return dict({key: package[key] for key in ('folder', 'content', 'files', 'post_sha256', 'parasitic_corner', 'parameters_written',
                                               'em_status', 'corners_missing')}, layout_id=package['layout_id'] or UNKNOWN_LAYOUT,
                **({'leg_caps': package['leg_caps']} if package.get('leg_caps') else {}))


def check_process(package, process, nominal):
    """PostError for a process corner the package has no model sections for."""
    if process != nominal and process not in (package['pvt'].get('process') or {}):
        raise PostError('the post-layout netlist has no model sections for the process corner %s (%s)'
                        % (process, package['corners_missing'].get(process) or 'not listed in post.json'))


def restate(request, package):
    """The TB request of the design with the package as its DUT: netlist, nominal model sections, and a structure section
    without the parts that name nodes or devices of the generated circuit.  A start-up kick on a net the package does
    not have is left out (Spectre drops such a line without a word); one with no net left is refused."""
    out = copy.deepcopy(request)
    out['netlist'] = dict(out.get('netlist') or {}, file=package['dut'], subckt=package['subckt'])
    out['models'] = copy.deepcopy(package['models'])
    structure = dict(out.get('structure') or {}, cm_modes=[], two_f={'sweep_register': None})
    for key in ('core', 'internal_nodes', 'banks'):
        structure.pop(key, None)
    if structure.get('bias'):
        structure['bias'] = {k: v for k, v in structure['bias'].items() if k != 'replica'}
    if 'structure' in out:
        out['structure'] = structure
    kick = out.get('initial_conditions') or {}
    kept = {node: value for node, value in kick.items() if node.split('DUT.', 1)[-1] in package['nets'] or '.' not in node}
    if kick and not kept:
        raise PostError('no net of the start-up kick (%s) exists in the post-layout netlist' % ', '.join(sorted(kick)))
    if kick:
        out['initial_conditions'] = kept
    return out
