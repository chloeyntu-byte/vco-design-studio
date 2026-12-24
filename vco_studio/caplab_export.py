"""Cap Array Lab: decomposition of a measured Y matrix and a workbook of the generated design.

``analyze`` runs in the process of the tool (toolrun.py); the other functions start it and return its receipt.
"""
from __future__ import annotations

import copy
from pathlib import Path
import sys

from . import toolrun
from .exttools import module, source
from .static_z import passives
from .toolrun import digest, write


def execute(spec, cancel_event=None, log=None):
    return toolrun.action(spec, lambda data, output: toolrun.run(output, cancel_event), cancel_event, log)


def caplab_analyze(generated_dir, samples, output_dir, port, sample_provenance):
    return execute(toolrun.action_spec('caplab', generated_dir, output_dir, samples=samples, port=list(port),
                                       sample_provenance=sample_provenance))


def export_caplab(generated_dir, output_dir, port, **options):
    return execute(toolrun.action_spec('caplab', generated_dir, output_dir, port=list(port), **options))


def analyze(data, output, port, samples=None, sample_provenance=None, selected_instances=None):
    if samples is not None and (not sample_provenance or sample_provenance.get('source_graph_hash') != data['graph_hash'] or sample_provenance.get('port') != list(port)):
        raise ValueError('Y sample provenance must bind exact source_graph_hash and port')
    decomposition = module('caplab', 'caplab.decomposition')
    resonance = module('caplab', 'caplab.resonance')
    workbook = module('caplab', 'caplab.workbook')
    devices = module('caplab', 'caplab.devices')
    model = module('caplab', 'caplab.model')
    chosen, omitted = passives(data, port, selected_instances)
    project = model.new_project()
    project.update(workspace=data['project'].get('workspace', ''), library=data['project'].get('target_library', ''),
                   reference={}, private=None, studio_source_graph=data['graph'], studio_registers=data['graph'].get('registers', []))
    project['settings'].update(vdd=str(data['graph'].get('parameters', {}).get('vdd', 1)), vcm='0', bits=0,
                               codes='0', frequencies='1G', decomposition=True)
    ids = {}
    for index, part in enumerate(chosen):
        if part['kind'] == 'K':
            continue
        cell, key, scale = {'R': ('res', 'r', 1), 'C': ('capq', 'c', 1e-15), 'L': ('indq', 'l', 1e-12)}[part['kind']]
        props = {key: str(part['value'] * scale)}
        if part['kind'] in ('L', 'C'):
            props['q'] = str(part['q']) if part['q'] != 'inf' else '1e15'
        node = devices.create_passive(project, cell, 250 + (index % 4) * 220, 180 + (index // 4) * 160, props)
        ids[part['id']] = node['id']
        node['studio_instance'] = part['id']
        for terminal, pin in (('PLUS', 'p'), ('MINUS', 'n')):
            net = part['nodes'][pin]
            node['roles'][terminal] = 'P' if net == port[0] else 'N' if net == port[1] else 'VSS' if net == '0' else 'N_' + net
    for part in chosen:
        if part['kind'] == 'K':
            devices.create_passive(project, 'mind', 200, 100, {'ind1': ids[part['l1']], 'ind2': ids[part['l2']], 'k': str(part['value'])})
    book = workbook.workbook(project)
    book['pages'][0]['name'] = data['graph'].get('name', 'Studio') + ' passive projection'
    book['studio'] = {'source_graph_hash': data['graph_hash'], 'port': port, 'omitted_instances': omitted,
                      'qualification': 'static_passive_projection', 'registers': data['graph'].get('registers', [])}
    result = {'sources': [source(decomposition), source(resonance), source(workbook), source(devices)],
              'qualification': 'workbook_export_only', 'port': list(port), 'omitted_instances': omitted,
              'workbook_scope': {'kind': 'static_passive_projection', 'omitted_instances': omitted,
                                 'measurement_data_derived_from_projection': False},
              'measurement_scope': None,
              'limitations': ['Workbook circuit drawing is a passive projection; its omitted MOS/subcircuits do not describe the scope of imported measurement data.',
                             'Ideal L/C use Q=1e15 only in workbook visualization; no simulated measurement is invented.',
                             'Resonance is complex Y interpolation, not a new solver point or HB result.']}
    if samples is not None:
        if not sample_provenance or sample_provenance.get('source_graph_hash') != data['graph_hash'] or sample_provenance.get('port') != list(port):
            raise ValueError('Y sample provenance must bind exact source_graph_hash and port')
        if sample_provenance.get('kind') not in ('native_ac', 'native_sp', 'analytic_fixture', 'external_matrix'):
            raise ValueError('Declare sample kind: native_ac/native_sp/analytic_fixture/external_matrix')
        if not samples:
            raise ValueError('Y samples are empty')
        rows, grouped = [], {}
        for index, sample in enumerate(samples):
            row = copy.deepcopy(sample)
            f = float(row['frequency_Hz'])
            matrix = [complex(float(row['Y' + pair + '_G_S']), float(row['Y' + pair + '_B_S'])) for pair in ('11', '12', '21', '22')]
            split = decomposition.decompose(*matrix, f)
            if split.get('total') is None:
                raise ValueError('Unresolved floating port at sample ' + str(index))
            row.update(split['total'])
            row.update(point=int(row.get('point', row.get('code', 0))), decomposition=split)
            rows.append(row)
            grouped.setdefault(row['point'], []).append(row)
        estimated = {str(code): resonance.find_first_resonance(group) for code, group in grouped.items()}
        book['pages'][0]['name'] = data['graph'].get('name', 'Studio') + ' imported full Y results'
        book['pages'][0]['editor'] = {'tab': 'results'}
        book['pages'][0]['result'] = workbook.cache(rows, digest(sample_provenance), 'cartesian')
        if len(workbook.cached_rows(book['pages'][0]['result'])) != len(rows):
            raise ValueError('CapLab rejected generated result snapshot')
        write(output / 'samples.json', samples)
        write(output / 'sample-provenance.json', sample_provenance)
        write(output / 'analysis.json', {'rows': rows, 'resonances': estimated})
        measurement_scope = {'kind': sample_provenance['kind'], 'representation': 'supplied_complete_terminal_Y_matrix',
                             'port': list(port), 'source_graph_hash': data['graph_hash'],
                             'source_scope': sample_provenance.get('scope'), 'provenance': sample_provenance,
                             'derived_from_workbook_projection': False}
        book['studio']['measurement_scope'] = measurement_scope
        book['pages'][0]['measurement_scope'] = measurement_scope
        result.update(qualification='matrix_postprocessing_' + sample_provenance['kind'], rows=rows, resonances=estimated,
                      sample_provenance=sample_provenance, measurement_scope=measurement_scope)
        if sample_provenance['kind'] in ('native_ac', 'native_sp'):
            result['limitations'].append('Measurement data are native terminal matrices for the source circuit and conditions documented in sample_provenance; they are independent of the exported passive drawing.')
    workbook.workbook(book)  # Roundtrip using the actual tool loader before export.
    path = output / 'caplab-workbook.json'
    write(path, book)
    # Dedicated launcher sets CapLab's runtime ROOT before importing its UI.
    launcher = Path(__file__).resolve().parents[1] / 'integrations' / 'caplab_gui.py'
    result.update(workbook=str(path), launch_action={'argv': [sys.executable, str(launcher), '--project', str(path),
                                                            '--runtime', str(output / 'caplab-runtime')],
                                                  'cwd': str(output), 'explicit_project': True, 'auto_execute': False})
    return result
