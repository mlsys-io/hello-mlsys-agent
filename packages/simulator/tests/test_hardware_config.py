"""A hardware reference expands to the existing analytical experiment contract."""
from copy import deepcopy
from dataclasses import replace
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from mlsys_sim.config import experiment_from_dict, load_experiment
from mlsys_sim.engine import simulate
from mlsys_sim.schema import CommunicationCostSpec, SimulationError
from mlsys_sim.serialization import experiment_dict
from mlsys_sim.performance import AnalyticalModel
from mlsys_sim.pp_transport import estimate_pipeline_transfer


class HardwareConfigTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        (self.root / 'hardware').mkdir()
        self.bundle = dict(schema_version=1, kind='analytical_hardware_parameters', hardware_id='fixture-v1',
                           infra=dict(devices=[dict(id='g0', memory_bytes=1 << 30, compute_tflops=2., memory_bandwidth_gbps=20.),
                                               dict(id='g1', memory_bytes=1 << 30, compute_tflops=3., memory_bandwidth_gbps=30.)],
                                      link_latency_us=7., link_bandwidth_gbps=12.),
                           calibration=dict(backend='analytical', profile_version='fixture-v1', compute_efficiency=.4,
                                            bandwidth_efficiency=.6, launch_overhead_us=3., framework_overhead_us=8.),
                           metadata=dict(note='Test-only scalar parameters'))
        self.mapping = dict(hardware='hardware/device.json', strategy={'tensor_parallel_size': 2},
                            workload=[dict(request_id='r', arrival_ms=0, input_tokens=16, output_tokens=4)])

    def load(self, mapping=None, bundle=None):
        (self.root / 'hardware/device.json').write_text(json.dumps(bundle or self.bundle))
        path = self.root / 'experiment.json'
        path.write_text(json.dumps(mapping or self.mapping))
        return load_experiment(path)

    def test_reference_matches_inline_parameters_and_simulation(self):
        loaded = self.load()
        inline = experiment_from_dict(dict(workload=self.mapping['workload'],
                                           strategy=self.mapping['strategy'],
                                           infra=self.bundle['infra'], calibration=self.bundle['calibration']))
        self.assertEqual(loaded, inline)
        self.assertEqual(simulate(loaded).requests, simulate(inline).requests)
        self.assertNotIn('hardware', experiment_dict(loaded))

    def test_cli_manifest_records_hardware_file_hash(self):
        self.load()
        result = self.root / 'run'
        process = subprocess.run([sys.executable, '-m', 'mlsys_sim', 'simulate',
                                  '--experiment', str(self.root / 'experiment.json'), '--out', str(result)],
                                 capture_output=True, text=True, check=False)
        self.assertEqual(process.returncode, 0, process.stdout + process.stderr)
        manifest = json.loads((result / 'manifest.json').read_text())
        source = self.root / 'hardware/device.json'
        entries = [entry for entry in manifest['input_files'] if entry['path'] == str(source.resolve())]
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]['sha256'], hashlib.sha256(source.read_bytes()).hexdigest())

    def test_ordered_device_selection_and_scalar_overrides(self):
        mapping = dict(self.mapping, hardware=dict(path='hardware/device.json', device_ids=['g1', 'g0']),
                       infra=dict(link_latency_us=9.), calibration=dict(framework_overhead_us=11.))
        exp = self.load(mapping)
        self.assertEqual([d.id for d in exp.infra.devices], ['g1', 'g0'])
        self.assertEqual([d.compute_tflops for d in exp.infra.devices], [3., 2.])
        self.assertEqual(exp.infra.link_latency_us, 9.)
        self.assertEqual(exp.calibration.framework_overhead_us, 11.)
        self.assertEqual(exp.calibration.compute_efficiency, .4)
        self.assertEqual(self.load().infra.devices[0].id, 'g0')

    def test_existing_section_references_and_model_paths_still_work(self):
        (self.root / 'specs').mkdir()
        (self.root / 'specs/model.json').write_text('{"name":"custom-model"}')
        (self.root / 'specs/strategy.json').write_text('{"model":"model.json","tensor_parallel_size":2}')
        (self.root / 'calibration.json').write_text('{"framework_overhead_us":19}')
        exp = self.load(dict(self.mapping, strategy='specs/strategy.json', calibration='calibration.json'))
        self.assertEqual(exp.strategy.model.name, 'custom-model')
        self.assertEqual(exp.calibration.framework_overhead_us, 19.)
        self.assertEqual(exp.calibration.compute_efficiency, .4)

    def test_bad_selectors_and_conflicting_devices_are_rejected(self):
        for reference in (None, '', [], {'path': 'hardware/device.json', 'device_ids': []},
                          {'path': 'hardware/device.json', 'device_ids': ['g0', 'g0']},
                          {'path': 'hardware/device.json', 'device_ids': ['missing']},
                          {'path': 'hardware/device.json', 'device_ids': None},
                          {'path': 'hardware/device.json', 'typo': True}):
            with self.subTest(reference=reference), self.assertRaises(SimulationError):
                self.load(dict(self.mapping, hardware=reference))
        with self.assertRaises(SimulationError):
            self.load(dict(self.mapping, infra={'devices': [{'id': 'g0'}]}))

    def test_bundles_cannot_silently_select_profiles_or_model_parameters(self):
        for change in ({'profile_path': 'table.json'}, {'backend': 'profile'}, {'analytical_costs': []},
                       {'compute_efficiency': 0}, {'bandwidth_efficiency': 1.1}):
            bundle = deepcopy(self.bundle)
            bundle['calibration'].update(change)
            with self.subTest(change=change), self.assertRaises(SimulationError):
                self.load(bundle=bundle)
        for backend in ('profile', 'runtime', 'synthetic'):
            with self.assertRaises(SimulationError):
                self.load(dict(self.mapping, calibration={'backend': backend}))

    def test_malformed_bundle_and_unselected_bad_devices_are_rejected(self):
        for key, value in [('schema_version', True), ('hardware_id', ''), ('kind', 'other'), ('metadata', []),
                           ('unexpected', 'ignored?')]:
            bundle = deepcopy(self.bundle)
            bundle[key] = value
            with self.subTest(key=key), self.assertRaises(SimulationError):
                self.load(bundle=bundle)
        for devices in ([{'id': 'g0'}, {'id': 'g0'}], [{'id': 'g0'}, {'id': 'g1', 'compute_tflops': -1}], [{}]):
            bundle = deepcopy(self.bundle)
            bundle['infra']['devices'] = devices
            with self.assertRaises(SimulationError):
                self.load(dict(self.mapping, hardware=dict(path='hardware/device.json', device_ids=['g0'])), bundle)

    def test_world_size_communication_selects_exact_primitive(self):
        exp = self.load()
        costs = (CommunicationCostSpec('allreduce', 2, 10, 20),
                 CommunicationCostSpec('allgather', 2, 20, 40),
                 CommunicationCostSpec('p2p', 2, 30, 60))
        modified = replace(exp, infra=replace(exp.infra, communication_costs=costs))
        estimate = AnalyticalModel(modified).estimate_step('decode', [1], [32])
        breakdown = estimate.breakdown['communication']
        payload = breakdown['allreduce_payload_bytes']
        expected_reduce = 2 * modified.strategy.model.num_layers * (2 * 10 / 1000 + payload / (20 * 1e6))
        self.assertAlmostEqual(breakdown['allreduce_ms'], expected_reduce)
        self.assertAlmostEqual(breakdown['logits_allgather_ms'], 20 / 1000 +
                               .5 * modified.strategy.model.vocab_size * 2 / (40 * 1e6))
        pp = replace(modified, strategy=replace(modified.strategy, tensor_parallel_size=1,
                                                pipeline_parallel_size=2))
        transfer = estimate_pipeline_transfer(pp, [1], stage_index=0)
        expected_p2p = 30 / 1000 + pp.strategy.model.hidden_size * pp.strategy.model.activation_bytes / (60 * 1e6)
        self.assertAlmostEqual(transfer['duration_ms'], expected_p2p)

    def test_missing_world_size_entry_rejected_instead_of_fallback(self):
        exp = self.load()
        only_p2p = replace(exp, infra=replace(exp.infra, communication_costs=(
            CommunicationCostSpec('p2p', 2, 30, 60),)))
        with self.assertRaises(SimulationError) as caught:
            AnalyticalModel(only_p2p).estimate_step('decode', [1], [32])
        self.assertEqual(caught.exception.code, 'OUT_OF_COMMUNICATION_CALIBRATION_DOMAIN')
        self.assertNotIn('communication_costs', experiment_dict(exp)['infra'])

    def test_tp8_selects_eight_rank_collectives(self):
        exp = experiment_from_dict({
            'strategy': {'tensor_parallel_size': 8},
            'infra': {'devices': [{'id': f'g{i}'} for i in range(8)],
                      'communication_costs': [
                          {'primitive': 'allreduce', 'world_size': 8,
                           'latency_us': 11, 'bandwidth_gbps': 21},
                          {'primitive': 'allgather', 'world_size': 8,
                           'latency_us': 13, 'bandwidth_gbps': 23}]}})
        estimate = AnalyticalModel(exp).estimate_step('decode', [1], [32])
        communication = estimate.breakdown['communication']
        payload = communication['allreduce_payload_bytes']
        expected_reduce = 2 * exp.strategy.model.num_layers * (
            14 * 11 / 1000 + 14 / 8 * payload / (21 * 1e6))
        self.assertAlmostEqual(communication['allreduce_ms'], expected_reduce)
        self.assertAlmostEqual(communication['logits_allgather_ms'],
                               7 * 13 / 1000 + 7 / 8 * exp.strategy.model.vocab_size * 2 / (23 * 1e6))

    def test_duplicate_world_size_costs_rejected(self):
        bundle = deepcopy(self.bundle)
        bundle['infra']['communication_costs'] = [dict(primitive='allreduce', world_size=2,
                                                       latency_us=1, bandwidth_gbps=20)] * 2
        with self.assertRaises(SimulationError):
            self.load(bundle=bundle)


if __name__ == '__main__':
    unittest.main()
