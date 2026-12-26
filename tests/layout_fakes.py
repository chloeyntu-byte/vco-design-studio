"""A post-layout netlist package made up for a generated design (no layout, no solver): the contacts of packaged.json,
S-parameters of a given inductance matrix, an active section without devices; and a small element table."""
import hashlib
import json
import math
from pathlib import Path

import numpy as np

from vco_studio.kernel import catalog, generator

F = 10e9


def design(folder, family='class_b', variant='cmos'):
    generator.generate(catalog.default_project(family, variant), folder)
    return Path(folder)


def matrix(n):
    """A differential inductance matrix of ``n`` contacts: symmetric, positive definite, every entry its own."""
    return np.array([[(500 + 10 * min(i, j) + (20 if i == j else 0)) * 1e-12 for j in range(n)] for i in range(n)])


def touchstone(path, order, l_matrix, contacts, freqs=(8e9, 10e9, 12e9), z0=50.0):
    """S-parameters whose differential transfer inductance between the contacts is ``l_matrix``."""
    rows = ['# HZ S RI R %g' % z0]
    for f in freqs:
        z = np.eye(len(order), dtype=complex) * 2.0          # a resistance on every port: nothing in the imaginary part
        for i, a in enumerate(contacts):
            for j, b in enumerate(contacts):
                for sa, x in ((1, 'OUTP'), (-1, 'OUTN')):
                    for sb, y in ((1, 'OUTP'), (-1, 'OUTN')):
                        z[order.index(x + '__' + a), order.index(y + '__' + b)] += 2j * math.pi * f * l_matrix[i][j] * sa * sb / 4
        s = np.linalg.solve((z / z0 + np.eye(len(order))).T, (z / z0 - np.eye(len(order))).T).T
        rows.append(' '.join(['%.12e' % f] + ['%.12e %.12e' % (v.real, v.imag) for v in s.ravel()]))
    path.write_text('\n'.join(rows) + '\n')


def package(design_dir, folder, *, nport=True):
    design_dir, folder = Path(design_dir), Path(folder)
    folder.mkdir(parents=True)
    packaged = json.loads((design_dir / 'packaged.json').read_text())
    graph = json.loads((design_dir / 'graph.json').read_text())
    manifest = json.loads((design_dir / 'manifest.json').read_text())
    ports = [p['name'] for p in graph['ports']]
    passive = packaged['split']['passive_ports']
    name = graph['name']
    text = ['simulator lang=spectre']
    rows = []
    if nport:
        order = [p for p in passive if '__' in p and not p.endswith('__OUT')]
        contacts = [p.split('__', 1)[1] for p in order if p.startswith('OUTP__')]
        file = 'r.s%dp' % len(order)
        touchstone(folder / file, order, matrix(len(contacts)), contacts)
        text += ['subckt PAS %s' % ' '.join(order), '    EM (%s) nport file="%s"' % (' '.join(order), file), 'ends PAS']
        rows = [{'file': file, 'sha256': hashlib.sha256((folder / file).read_bytes()).hexdigest(), 'port_order': order,
                 'reference': 'PGS_GND'}]
    text += ['subckt %s %s' % (name, ' '.join(ports)), '    R0 (%s %s) resistor r=1' % (ports[0], ports[1]), 'ends %s' % name]
    (folder / 'dut.scs').write_text('\n'.join(text) + '\n')
    doc = {'schema': 'vco.post_netlist.v1',
           'dut': {'file': 'dut.scs', 'sha256': hashlib.sha256((folder / 'dut.scs').read_bytes()).hexdigest(), 'subckt': name,
                   'ports': ports},
           'design': {'design_id': manifest['physical_identity']}, 'models': [], 'nport': rows}
    (folder / 'post.json').write_text(json.dumps(doc))
    return folder


def table(path, **more):
    """An element table of class_b: one element that follows the switch of the largest unit, one at its contact."""
    rows = [{'id': 'a', 'type': 'C', 'nodes': ['CT_MAIN/IB3/BOT_P', 'CT_MAIN/IB3/SWG'], 'value': 1e-14, 'source': 'annotated'},
            {'id': 'b', 'type': 'C', 'nodes': ['CT_MAIN/IB3/P', 'VSS'], 'value': 2e-15, 'source': 'annotated'}]
    path = Path(path)
    path.write_text(json.dumps(dict({'schema': 'ic.layout_context.v1', 'includes': ['contact_gate'], 'kept': 1,
                                     'from': {'cdl': {'file': 'x.cdl', 'sha256': '0' * 64}},
                                     'elements': rows}, **more)))
    return path
