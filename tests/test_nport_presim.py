import fixture_env  # noqa: F401
"""Touchstone reduction and frozen Spectre circuit replay."""
import json
import tempfile
import unittest
from pathlib import Path

import numpy as np

from vco_studio.kernel import nport_presim
from vco_studio.kernel.common import sha256
from vco_studio.kernel.nport_presim import freeze_open_model, open_response, read_ri, select


class SelectTests(unittest.TestCase):
    def test_the_file_the_interface_records_and_the_excluded_key(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory).resolve()
            model, other = folder / 'model.s3p', folder / 'other.s3p'
            model.write_text('model')
            other.write_text('other')
            interface = folder / 'interface.json'
            interface.write_text(json.dumps({'passive': {'em': {'touchstone': 'model.s3p'}}}))
            project = select({'simulation': {'harmonics': 9, 'passive_model': {'magnets': {}}}}, interface)
            self.assertEqual(project['simulation'], {'harmonics': 9, 'passive_nport': {
                'interface': str(interface), 'touchstone': str(model), 'sha256': sha256(model)}})
            self.assertEqual(select({}, interface, other)['simulation']['passive_nport']['sha256'], sha256(other))
            with self.assertRaisesRegex(ValueError, 'missing'):
                select({}, interface, folder / 'none.s3p')
            interface.write_text('{}')
            with self.assertRaisesRegex(ValueError, 'records no Touchstone'):
                select({}, interface)


class OpenResponseTests(unittest.TestCase):
    def test_closed_form_on_each_sample_and_two_port_order(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / 'model.s3p'
            source.write_text('# Hz S RI R 50\n'
                              '0 0.1 0 0.2 0 0.3 0  0.1 0 0.4 0 0.1 0  0.2 0 0.1 0 0.4 0\n'
                              '1e9 0.1 0 0.2 0 0.3 0  0.1 0 0.5 0 0.1 0  0.2 0 0.1 0 0.4 0\n')
            order = ['A', 'OPEN', 'B']
            freqs, actual = open_response(source, order, ['OPEN'])
            expected = np.array([[0.1, 0.3], [0.2, 0.4]]) + (
                np.array([[0.02, 0.02], [0.01, 0.01]]) / np.array([0.6, 0.5])[:, None, None])
            np.testing.assert_array_equal(freqs, [0, 1e9])
            np.testing.assert_allclose(actual, expected)
            identity = {'sha256': sha256(source), 'port_order': order}
            receipt = freeze_open_model(source, identity, ['OPEN'])
            self.assertEqual(receipt['kept_ports'], ['A', 'B'])
            self.assertEqual(receipt['eliminated_ports'], ['OPEN'])
            self.assertEqual(receipt['passivity']['samples'], 2)
            reduced = Path(receipt['touchstone'])
            self.assertEqual(reduced.suffix, '.s2p')
            self.assertIn(identity['sha256'], reduced.read_text())
            np.testing.assert_allclose(read_ri(reduced, 2)[1], expected)
            self.assertEqual(freeze_open_model(source, identity, ['OPEN'], frozen=receipt), receipt)
            unchanged = freeze_open_model(source, identity, [])
            self.assertEqual(unchanged['kept_ports'], order)
            self.assertEqual(unchanged['source_sha256'], unchanged['reduced_sha256'])
            self.assertEqual(unchanged['touchstone'], str(source))

    def test_passivity_checks_every_sample(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / 'model.s2p'
            source.write_text('# Hz S RI R 50\n0 0.1 0 0 0 0 0 0.4 0\n'
                              '1e9 1.1 0 0 0 0 0 0.4 0\n')
            with self.assertRaisesRegex(ValueError, r'failed passivity at 1e\+09 Hz'):
                open_response(source, ['A', 'OPEN'], ['OPEN'])
