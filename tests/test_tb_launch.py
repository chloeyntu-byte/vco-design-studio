import fixture_env  # noqa: F401
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from synthetic_topology import use_two_banks
from vco_studio import catalog, generator, schematic_bus, tb_launch
from vco_studio.common import evaluate_expression, read_json
from vco_studio.measure.tb import supply_roles
from vco_studio.schematic_bus import BIT, BUS, interface_ports


class HandoffTests(unittest.TestCase):
    def test_generated_class_b_and_aux_registers(self):
        for variant, auxiliary in (('nmos', False), ('tail', False), ('tail', True)):
            with self.subTest(variant=variant, aux=auxiliary), TemporaryDirectory() as tmp, ExitStack() as stack:
                if auxiliary:
                    use_two_banks(stack)
                root = Path(tmp)
                generated = root/'generated'
                project = catalog.default_project('class_b', variant)
                project.update(target_cell='DUT')
                project['parameters'].update(temp_c=40)
                generator.generate(project, generated)
                ports = [dict(port, suggested_role='external', members=[
                    f'{bus[1]}<{k}>' for k in reversed(range(int(bus[2]) + 1))] if (bus := BUS.fullmatch(port['name']))
                    else [port['name']]) for port in interface_ports(read_json(generated/'graph.json'))]
                work = dict(library='Work', library_path=str(root/'Work'), cds_lib=str(root/'cds.lib'))
                result = tb_launch.build_request(generated, root, ports, work)
                self.assertEqual(result['schema'], 'vco.tb-request.v1')
                self.assertEqual(result['dut']['lib'], result['maestro']['lib'])
                self.assertEqual(result['maestro']['cell'], 'DUT_TB')
                self.assertEqual(result['temperature_c'], 40)
                self.assertEqual({r['name'] for r in result['registers']}, {'REG_main', 'REG_aux'} if auxiliary else {'REG_main'})
                members = {pin for r in result['registers'] for pin in r['members_lsb_first']}
                self.assertEqual({row['name'] for row in result['ports'] if row['role'] == 'register'}, members)
                self.assertTrue(all(BIT.fullmatch(member) for member in members))
                self.assertEqual(len(result['buses']), 2 if auxiliary else 1)
                for row in result['registers']:
                    prefix = row['name'][4:].upper()
                    self.assertEqual(row['members_lsb_first'], [f'{prefix}<{k}>' for k in range(row['width'])])
                    self.assertIn(f"{prefix}<{row['width'] - 1}:0>", result['buses'])

    def test_structure_section_follows_the_circuit_facts(self):
        def request(family, variant, hierarchy=None, tail_r=None, **parameters):
            with TemporaryDirectory() as tmp:
                root = Path(tmp)
                generated = root/'generated'
                project = catalog.default_project(family, variant)
                project.update(target_cell='DUT')
                project['parameters'].update(parameters)
                if tail_r:
                    project['tail_r'] = tail_r
                generator.generate(project, generated)
                graph = read_json(generated/'graph.json')
                ports = [dict(port, suggested_role='external', members=[
                    f'{bus[1]}<{k}>' for k in reversed(range(int(bus[2]) + 1))] if (bus := BUS.fullmatch(port['name']))
                    else [port['name']]) for port in interface_ports(graph)]
                for port in ports:      # the classifier's roles for the pins the sections depend on
                    port['suggested_role'] = {'VDD': 'supply', 'VDDB': 'supply', 'VDC': 'bias'}.get(port['name'], 'external')
                work = dict(library='Work', library_path=str(root/'Work'), cds_lib=str(root/'cds.lib'))
                result = tb_launch.build_request(generated, root, ports, work, hierarchy=hierarchy)
                self.assertEqual(result['netlist'], dict(generated_dir=str(generated.resolve()), file='circuit.scs', subckt=graph['name']))
                # the request names the sources of the design as packaged.json does, with the same roles
                self.assertEqual(supply_roles(result), read_json(generated/'packaged.json')['electrical']['supplies'])
                return result, graph

        # current-source bias with a per-code 2f bank: replica of the bias device, the swept register, the mode
        result, graph = request('hegazi', 'tail')
        structure = result['structure']
        self.assertEqual((structure['family'], structure['variant'], structure['tail_r']), ('hegazi', 'tail', False))
        self.assertEqual(structure['two_f'], {'sweep_register': 'aux'})
        self.assertEqual(structure['bias']['scheme'], 'current_source')
        self.assertEqual(structure['bias']['variable'], 'VDC')
        replica = structure['bias']['replica']
        device = next(i for i in graph['instances'] if i['name'] == replica['device'])
        self.assertEqual((replica['role'], replica['supply_variable']), (device['role'], 'VDD'))
        self.assertEqual(sorted(set(replica['terminals'])), ['drain', 'gate', 'ground'])
        self.assertEqual(len(replica['terminals']), 4)
        self.assertEqual((replica['sweep']['start'], replica['sweep']['step']), (0.0, 0.002))
        self.assertGreaterEqual(replica['sweep']['stop'], 1.3 * float(result['variables']['VDD']))
        mode = structure['cm_modes'][0]
        self.assertEqual((mode['name'], mode['role'], set(mode['nodes'])), ('cm', 'design', {'OUTP', 'OUTN'}))
        nets = {n for i in graph['instances'] for n in (i.get('nodes') or {}).values()}
        self.assertIn(mode['ref'], nets)        # the reference is an internal node, in this design's naming
        self.assertEqual({row['drain'] for row in structure['core']}, {'OUTP', 'OUTN'})
        self.assertTrue(all(set(row['instance']) == {'spectre', 'maestro'} and row['terminal'] == '1' for row in structure['core']))
        self.assertEqual(result['initial_conditions'], {'OUTP': 'VDD+0.0005', 'OUTN': 'VDD-0.0005'})
        # flat native export: the device below its module, internal nodes at the top of the DUT (no alias needed)
        self.assertEqual(structure['hierarchy'], 'flat')
        self.assertEqual(sorted(row['instance']['maestro'] for row in structure['core']), ['GM.MN1', 'GM.MN2'])
        self.assertNotIn('internal_nodes', structure)
        # one stand-alone test per capacitor bank: the reference subcircuit and the native cell, terminals by role
        banks = {row['register']: row for row in structure['banks']}
        self.assertEqual(sorted(banks), ['aux', 'main'])
        main = banks['main']
        self.assertEqual(main['spectre'], {'subckt': 'CT_R3_main', 'terminals': ['n', 'p'] + ['bit%d' % k for k in range(main['bits'] - 1, -1, -1)] + ['vdd', 'vss']})
        self.assertEqual(main['maestro'], {'cell': 'DUT_CT_MAIN', 'terminals': {'P': 'p', 'N': 'n', 'MAIN<%d:0>' % (main['bits'] - 1): 'bits',
                                                                             'VDD': 'vdd', 'VSS': 'vss'}})
        self.assertEqual((main['vcm'], main['logic_supply']), ('VDD*0.5', 'VDD'))
        self.assertEqual(banks['aux']['maestro']['terminals']['RTN'], 'n')      # the single-ended bank returns through RTN

        # the same design exported as Active_TOP / Passive_TOP: device paths below Active_TOP, the mode's internal
        # reference node as a contact net, the bank cell with one terminal pair per bit
        result, graph = request('hegazi', 'tail', hierarchy='split')
        structure = result['structure']
        self.assertEqual(structure['hierarchy'], 'split')
        self.assertEqual(sorted(row['instance']['maestro'] for row in structure['core']), ['Active_TOP.GM.MN1', 'Active_TOP.GM.MN2'])
        self.assertEqual(sorted(row['instance']['spectre'] for row in structure['core']), ['MN1', 'MN2'])
        # the reference node crosses between the halves: at the top of the split DUT it is the contact net of the core
        ref = structure['cm_modes'][0]['ref']
        self.assertEqual(structure['internal_nodes'], {ref: {'spectre': ref, 'maestro': ref + '__GM'}})
        terminals = {row['register']: row for row in structure['banks']}['main']['maestro']['terminals']
        self.assertEqual({terminals[k] for k in terminals if k.endswith('_P')}, {'p'})
        self.assertEqual({terminals[k] for k in terminals if k.endswith('_N')}, {'n'})
        self.assertEqual(sum(1 for role in terminals.values() if role == 'p'), main['bits'])

        # self-biased core with a ratio 2f step: no replica, no swept register, the two-core mode and its kick
        result, graph = request('du', 'autotracking')
        structure = result['structure']
        self.assertEqual(structure['bias'], {'scheme': 'self_biased'})
        self.assertEqual(structure['two_f'], {'sweep_register': None})
        self.assertEqual(len(structure['cm_modes'][0]['nodes']), 4)
        self.assertEqual(sorted(structure['cm_modes'][0]['nodes'].values()), [-0.5, -0.5, 0.5, 0.5])
        self.assertEqual(len(result['initial_conditions']), 4)
        self.assertTrue(all(value.startswith('VDD*0.5') for value in result['initial_conditions'].values()))
        self.assertEqual(sum(1 for node in result['initial_conditions'] if node.startswith('DUT.')), 2)

        # no 2f network: no modes and no core list, so the testbench has neither CM2F_AC nor BIAS_DC
        result, _ = request('class_b', 'nmos')
        structure = result['structure']
        self.assertEqual({k: v for k, v in structure.items() if k != 'banks'},
                         {'family': 'class_b', 'variant': 'nmos', 'hierarchy': 'flat', 'bias': {'scheme': 'self_biased'},
                          'two_f': {'sweep_register': None}, 'cm_modes': [], 'tail_r': False})
        self.assertEqual([row['register'] for row in structure['banks']], ['main'])
        # a separate array supply and a tail-resistor array are sources of their own
        result, _ = request('class_b', 'nmos', tail_r={'r_lsb_ohm': 12}, vdd_bank=1.2)
        self.assertEqual(supply_roles(result), {'VDD': 'core', 'VDDB': 'array_logic', 'REG_main': 'register_bit', 'REG_tail': 'register_bit'})
        for family, variant in (('murphy', 'cmos'), ('guo', 'wideband'), ('lim', 'inverse_f'), ('class_b', 'cmos')):
            request(family, variant)

    def test_start_kick_is_that_of_the_generated_testbench(self):
        """Every structure, at the template supply and at another one: the same nodes at the same voltages."""
        with TemporaryDirectory() as tmp:
            for family in catalog.list_studio_families():
                for variant in family['variants']:
                    for vdd in (None, 1.1):
                        project = catalog.default_project(family['id'], variant['id'])
                        if vdd:
                            project['parameters']['vdd'] = vdd
                        out = Path(tmp)/('%s_%s_%s' % (family['id'], variant['id'], vdd))
                        generator.generate(project, out)
                        graph = read_json(out/'graph.json')
                        values = {'VDD': float(graph['parameters']['vdd']), 'VDC': float(graph['parameters']['vdc'])}
                        line = next(x for x in (out/'tb.scs').read_text().splitlines() if x.startswith('ic '))
                        stated = {k: float(v) for k, v in (part.split('=') for part in line.split()[1:])}
                        kick = tb_launch.start_kick(read_json(out/'project.json'), graph, values)
                        with self.subTest(family=family['id'], variant=variant['id'], vdd=vdd):
                            self.assertEqual(sorted(kick), sorted(stated))
                            for node, text in kick.items():
                                self.assertAlmostEqual(evaluate_expression(text, values), stated[node], delta=1e-7)

    def test_bias_replica_carries_the_tail_resistor_array(self):
        """A vdc-biased core on a tail-resistor array (Guo): the replica of pvtdesign.Mirror with the array."""
        from vco_studio import pvtdesign
        with TemporaryDirectory() as tmp:
            generated = Path(tmp)/'generated'
            project = catalog.default_project('guo', 'wideband')
            project.update(target_cell='DUT', tail_r={'r_lsb_ohm': 10.0, 'table': {'0': 1, '15': 5}})
            generator.generate(project, generated)
            graph = read_json(generated/'graph.json')
            variables = {'VDD': 1.0, 'VDC': 0.4, 'TAIL_CODE': 3}
            structure = tb_launch.structure_section(read_json(generated/'project.json'), graph, generated, cell='DUT', variables=variables)
            self.assertTrue(structure['tail_r'])
            replica = structure['bias']['replica']
            self.assertEqual(replica['terminals'].count('source'), 1)
            array = replica['array']
            side = graph['tail_r']['sides']['n']
            self.assertEqual(array, {'cell': 'VCO_BIAS_' + side['cell'], 'bits': 3, 'style': 'binary', 'code_variable': 'TAIL_CODE',
                                     'terminals': ['source', 'ground', 'bit2', 'bit1', 'bit0', 'logic', 'ground'],
                                     'devices': sum(1 for i in graph['instances'] if i['role'] == 'nmos' and i['nodes'].get('s') == side['net']),
                                     'logic_supply': 'VDD'})
            self.assertEqual(array['devices'], 2)
            # the array cell and the inverter it uses, from the generated circuit, renamed so they can sit beside it
            text = '\n'.join(replica['subckts'])
            self.assertIn('subckt VCO_BIAS_%s S R B2 B1 B0 VDD VSS' % side['cell'], text)
            self.assertIn('ends VCO_BIAS_inv', text)
            self.assertRegex(text, r'(?m)^I0 \(B0 SWG0 VDD VSS\) VCO_BIAS_inv\b')
            self.assertNotRegex(text, r'(?m)\) inv\b')
            # the same lines as Mirror's replica netlist apart from the instance and net names
            mirror = pvtdesign.Mirror(None, read_json(generated/'project.json'), generated, workdir=Path(tmp)/'w', runner=lambda *_: [])
            reference = mirror._netlist('tt', 27, 1.0, tail=3)
            self.assertIn('MREP1 (VR VR RS 0) %s %s' % (replica['model'], replica['parameters']), reference)
            self.assertIn('XTR (RS 0 TB2 TB1 TB0 VDDL 0) ' + side['cell'], reference)
            self.assertEqual(['VR' if t in ('drain', 'gate') else 'RS' if t == 'source' else '0' for t in replica['terminals']],
                             reference.split('MREP (')[1].split(')')[0].split())
            # without the tail register variable in the testbench the array replica cannot be driven
            structure = tb_launch.structure_section(read_json(generated/'project.json'), graph, generated, cell='DUT',
                                                    variables={'VDD': 1.0, 'VDC': 0.4})
            self.assertNotIn('replica', structure['bias'])
            self.assertIn('tail register', structure['bias']['replica_note'])

    def test_delivery_adapter_uses_native_receipt_aliases(self):
        spec = {'ports': [{'name': 'MAIN_B0', 'net': 'MAIN_B0'}, {'name': 'VSS', 'net': '0'}],
                'registers': [{'members_lsb_first': ['MAIN_B0', 'MAIN_B1']}], 'source': {}}
        schematic_bus.apply_native_control_ports(spec, {})
        self.assertEqual(spec['ports'][0]['name'], 'MAIN_B0')
        schematic_bus.apply_native_control_ports(spec, {'control_bit_aliases': {'MAIN_B0': 'MAIN<0>', 'MAIN_B1': 'MAIN<1>'},
                                                     'control_ports': {'MAIN<1:0>': ['MAIN<1>', 'MAIN<0>']}})
        self.assertEqual(spec['ports'], [{'name': 'MAIN<0>', 'net': 'MAIN<0>'}, {'name': 'VSS', 'net': '0'}])
        self.assertEqual(spec['registers'][0]['members_lsb_first'], ['MAIN<0>', 'MAIN<1>'])
        self.assertEqual(spec['source']['port_buses'], {'MAIN<1:0>': ['MAIN<1>', 'MAIN<0>']})

    def test_local_discovery_precedes_configured_folder(self):
        with TemporaryDirectory() as tmp:
            parent = Path(tmp)
            studio = parent/'studio'
            studio.mkdir()
            local, fallback = parent/'vco-tb-generator', parent/'other'
            for folder in (local, fallback):
                (folder/'vco_tbgen').mkdir(parents=True)
                (folder/'vco_tbgen'/'__main__.py').touch()
                (folder/'vco-tbgen').touch()
            with patch.object(tb_launch.site, 'tool_path', return_value=fallback):
                self.assertEqual(tb_launch.discover(studio), local)
                (local/'vco-tbgen').unlink()
                self.assertEqual(tb_launch.discover(studio), fallback)
