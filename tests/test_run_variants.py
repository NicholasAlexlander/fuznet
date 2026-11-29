"""Regression checks for experiment-result classification and artifact integrity."""
import importlib.util
import json
import random
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location('run_variants', ROOT / 'scripts/run_variants.py')
RUNNER = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(RUNNER)


class VerificationResults(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.folder = Path(self.temporary.name)
        (self.folder / 'logs').mkdir()

    def classify(self, miter, simulation, simulation_log='', state='finished'):
        def execute(command, cwd, log, timeout, env):
            log.write_text(f'VERIFY_STRUCT=1\nVERIFY_MITER={miter}\nVERIFY_SIMULATION={simulation}\n')
            if simulation_log:
                (self.folder / 'logs/verilator_run.log').write_text(simulation_log)
            return {'state': state, 'returncode': 0, 'seconds': 0}

        with patch.object(RUNNER, 'execute', execute):
            return RUNNER.verify(self.folder, {'seed': '123', 'top': 'top'},
                                 SimpleNamespace(verify_timeout=1))['status']

    def test_miter_counterexample_survives_simulation_pass_or_timeout(self):
        for simulation, state in [('0', 'finished'), ('2', 'finished'), ('2', 'timeout')]:
            with self.subTest(simulation=simulation, state=state):
                self.assertEqual(self.classify('1', simulation, state=state),
                                 'miter_counterexample_candidate')

    def test_simulator_crash_requires_actual_testbench_mismatch(self):
        self.assertEqual(self.classify('2', '1', 'Aborted\n'), 'verification_error')
        self.assertEqual(self.classify('2', '1', '[TB] Triggered at cycle 4\n'),
                         'counterexample_candidate')

    def test_stale_mismatch_log_cannot_classify_later_crash(self):
        (self.folder / 'logs/verilator_run.log').write_text('[TB] Triggered at cycle 2\n')
        self.assertEqual(self.classify('2', '1'), 'verification_error')

    def test_solver_timeout_can_fall_back_to_simulation(self):
        self.assertEqual(self.classify('3', '0'), 'simulation_pass')

    def test_artifact_deletion_and_mutation_change_fingerprint(self):
        output = self.folder / 'impl.v'
        output.write_text('original')
        before = RUNNER.artifact_hashes(self.folder)
        output.write_text('changed')
        self.assertNotEqual(before, RUNNER.artifact_hashes(self.folder))
        output.unlink()
        self.assertNotEqual(before, RUNNER.artifact_hashes(self.folder))


class SequenceEvidence(unittest.TestCase):
    def test_power_scope_starts_with_clear(self):
        for scope in ('all', 'none', 'srl', 'reg', 'bram', 'reg srl'):
            self.assertEqual(RUNNER.power(scope), [
                'set_power_opt -cell_types none',
                f'set_power_opt -cell_types {{{scope}}}', 'power_opt_design'])

    def test_split_control_includes_default_bram_action(self):
        stages = RUNNER.sequence('explicit-default', random.Random(1))
        self.assertIn('opt_design -bram_power_opt', stages['logic'])

    def test_search_pools_cover_documented_minimum_switches(self):
        expected = {
            '-carry_remap', '-memory_opt',
            '-srl_remap_modes {{min_depth_ffs_to_srl 4}}',
            '-srl_remap_modes {{max_depth_srl_to_ffs 4}}',
            '-srl_remap_modes {{target_ff_util 20 target_lutram_util 50}}',
            '-hier_fanout_limit 512', '-hier_fanout_limit 1024',
            '-insert_negative_edge_ffs', '-clock_opt',
        }
        pools = RUNNER.LOGIC_EXTRA + RUNNER.PHYSICAL_PRE + RUNNER.PHYSICAL_POST
        for option in expected:
            self.assertIn(option, pools)
        for option in ('-clock_vtree_type balanced', '-clock_vtree_type interSLR',
                       '-net_delay_weight low', '-net_delay_weight high'):
            self.assertTrue(any(option in command for command in RUNNER.PLACE))
        for option in ('-preserve', '-tns_cleanup', '-no_timing_driven'):
            self.assertTrue(any(option in command for command in RUNNER.ROUTE))
        # These are accepted after placement but rejected post-route by 2026.2.
        for option in ('-dsp_register_opt', '-bram_register_opt',
                       '-bram_enable_opt', '-shift_register_opt'):
            self.assertIn(option, RUNNER.PHYSICAL_PRE)
            self.assertNotIn(option, RUNNER.PHYSICAL_POST)
        # Architecture-specific, object-scope, and report-only switches stay out.
        excluded = ['-mbufg_opt', '-control_set_opt', '-slr_crossing_opt',
                    '-sll_reg_hold_fix', '-uram_register_opt', '-force_replication_on_nets',
                    '-path_groups', '-property_opt_only', '-timing_summary', '-release_memory']
        for option in excluded:
            self.assertNotIn(option, pools)
            self.assertFalse(any(option in command for command in RUNNER.PLACE + RUNNER.ROUTE))

    def test_skeleton_respects_design_phases_and_allows_optional_calls(self):
        observed = set()
        placements = set()
        main_routes = set()
        for seed in range(256):
            stages = RUNNER.skeleton_sequence(random.Random(seed))
            self.assertEqual(stages, RUNNER.skeleton_sequence(random.Random(seed)))
            placements.add(stages['place'][0])
            main_routes.add(stages['route'][0])
            keys = list(stages)
            names = [stage.split('-', 1)[0] for stage in keys]
            observed.add(tuple(names))
            self.assertEqual(names.count('place'), 1)
            self.assertEqual(names.count('route'), 1)
            place, route = names.index('place'), names.index('route')
            self.assertLess(place, route)
            self.assertLessEqual(set(names[:place]), {'logic', 'power_pre'})
            self.assertLessEqual(set(names[place + 1:route]),
                                 {'logic_placed', 'power_post', 'place_post', 'physical_pre'})
            self.assertLessEqual(set(names[route + 1:]),
                                 {'logic_routed', 'physical_post', 'reroute',
                                  'repair', 'reroute_cleanup'})
            for index, (name, commands) in enumerate(zip(names, stages.values())):
                self.assertTrue(all('-directive' not in command.split() for command in commands))
                if name.startswith(('logic', 'physical')):
                    self.assertEqual(len(commands), 1)
                    self.assertGreaterEqual(len(commands[0].split()), 2)
                if name == 'logic_routed':
                    self.assertEqual(names[index + 1], 'repair')
                    repair = stages[keys[index + 1]][0].split()
                    self.assertNotIn('-tns_cleanup', repair)
                if name in ('power_pre', 'power_post'):
                    self.assertEqual(commands[0], 'set_power_opt -cell_types none')
                    self.assertEqual(commands[-1], 'power_opt_design')
                if name == 'physical_pre':
                    self.assertNotIn('phys_opt_design -routing_opt', commands)
                if name in ('route', 'reroute', 'repair', 'reroute_cleanup'):
                    switches = set(commands[0].split()[1:])
                    self.assertFalse({'-no_timing_driven', '-tns_cleanup'} <= switches)
                    if name in ('route', 'repair'):
                        self.assertNotIn('-preserve', switches)
        self.assertTrue(any(names.count('logic') > 1 for names in observed))
        self.assertTrue(any('logic_routed' in names for names in observed))
        self.assertIn('place_design -no_psip -no_bufg_opt -no_timing_driven', placements)
        self.assertIn('route_design -tns_cleanup -no_psir', main_routes)
        rng = random.Random(0)
        with patch.object(rng, 'randint', return_value=0):
            self.assertEqual(list(RUNNER.skeleton_sequence(rng)), ['place', 'route'])

    def test_skeleton_maximum_draws_match_split_control(self):
        rng = random.Random(0)
        control = RUNNER.sequence('explicit-default', rng)
        with patch.object(rng, 'randint', side_effect=lambda low, high: high):
            plan = list(RUNNER.skeleton_sequence(rng))
        place = plan.index('place')
        route = plan.index('route')
        self.assertEqual(place, len(control['logic']) + 1)
        self.assertEqual(route - place - 1, len(control['physical_pre']) + 1)
        after = plan[route + 1:]
        sampled = [stage for stage in after
                   if stage.split('-', 1)[0] in ('logic_routed', 'physical_post', 'reroute')]
        self.assertEqual(len(sampled), len(control['physical_post']))

    def test_skeleton_writes_repeated_steps_in_order_and_guards_final_export(self):
        stages = {'place': ['place_design -no_psip'], 'route': ['route_design'],
                  'logic_routed': ['opt_design'], 'reroute': ['route_design -tns_cleanup'],
                  'physical_post': ['phys_opt_design -routing_opt'],
                  'reroute-2': ['route_design -no_psir']}
        info = {'part': 'xc7a35ticsg324-1L', 'top': 'top', 'clock_period': 10.0}
        tcl = RUNNER.generate_tcl(stages, info, 2, skeleton=True)
        commands = {command for group in stages.values() for command in group}
        self.assertEqual([line for line in tcl.splitlines() if line in commands],
                         [command for group in stages.values() for command in group])
        self.assertIn('snapshot 06_reroute-2', tcl)
        self.assertIn('PLACED_FULLY', tcl.split('STAGE_BEGIN 06_reroute-2')[1].split('set started')[0])
        self.assertIn('ROUTED_FULLY', tcl.split('STAGE_BEGIN 05_physical_post')[1].split('set started')[0])
        self.assertIn('ROUTED_FULLY', tcl.split('STAGE_DONE 06_reroute-2')[1].split('close $timing')[0])

    def test_saved_case_preserves_skeleton_plan_and_both_controls(self):
        with tempfile.TemporaryDirectory() as directory:
            case = Path(directory)
            (case / 'fuzzed_netlist.v').write_text('module top; endmodule\n')
            (case / 'case.json').write_text(json.dumps({'seed': '1', 'top': 'top'}))
            args = SimpleNamespace(run_name='test', paired_search=False, sequence_mode='skeleton-random',
                                   seed=10, variants=4, part='xc7a35ticsg324-1L', clock_period=10,
                                   threads=2, timeout=60, verify_timeout=30, vivado_bin='fake-vivado')
            executed = []

            def fake_vivado(command, cwd, log, timeout):
                executed.append(cwd.name)
                log.write_text('VARIANT_COMPLETE\n')
                (cwd / 'impl.v').write_text('module impl; endmodule\n')
                return {'state': 'finished', 'returncode': 0}

            with patch.object(RUNNER, 'execute', fake_vivado), \
                 patch.object(RUNNER, 'verify', return_value={'status': 'miter_pass'}), \
                 patch.object(RUNNER, 'wait_for_resources', return_value=True):
                first = RUNNER.run_case(case, args, 'test-version', {}, candidate_limit=2)
                self.assertEqual(len(first), 4)
                rows = RUNNER.run_case(case, args, 'test-version', {}, candidate_limit=4)
            self.assertEqual(executed, [row['name'] for row in rows])
            self.assertEqual([row['method'] for row in rows], ['control'] * 2 + ['skeleton_random'] * 4)
            for row in rows[2:]:
                folder = Path(row['directory'])
                stages = json.loads((folder / 'sequence.json').read_text())
                plan = json.loads((folder / 'plan.json').read_text())
                self.assertEqual(plan['stage_order'], list(stages))
                self.assertLess(plan['stage_order'].index('place'), plan['stage_order'].index('route'))

    def test_physical_change_is_recorded_with_identical_functional_export(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            states = folder / 'stages'
            states.mkdir()
            for name in ('input', '01_route'):
                (states / f'{name}.v').write_text('module top; endmodule\n')
                (states / f'{name}.cells.tsv').write_text(
                    'cell\tprimitive\tlocation\tbel\toptimizations\nu\tLUT1\tSLICE_X0Y0\tA6LUT\t\n')
            (states / 'input.nets.tsv').write_text('net\troute\nn\t\n')
            (states / '01_route.nets.tsv').write_text('net\troute\nn\tWIRE_A WIRE_B\n')
            (states / '01_route.timing.tsv').write_text('setup_wns\t0.25\nhold_wns\t0.1\n')
            summary = RUNNER.collect_feedback(folder, {'route': ['route_design']})
            self.assertEqual(summary['functional_export_changed'], 0)
            self.assertEqual(summary['cell_state_changed'], 0)
            self.assertEqual(summary['net_routes_changed'], 1)
            step = json.loads((folder / 'feedback.json').read_text())['steps'][0]
            self.assertEqual(step['primitive_counts'], {'LUT1': 1})
            self.assertEqual(step['timing']['setup_wns'], '0.25')

    def test_unrouted_net_removal_is_not_a_routing_change(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            states = folder / 'stages'
            states.mkdir()
            for name in ('input', '01_logic'):
                (states / f'{name}.v').write_text('module top; endmodule\n')
            (states / 'input.nets.tsv').write_text('net\troute\nunused\t\n')
            (states / '01_logic.nets.tsv').write_text('net\troute\n')
            summary = RUNNER.collect_feedback(folder, {'logic': ['opt_design -sweep']})
            self.assertEqual(summary['net_routes_changed'], 0)


class ContinuousCampaign(unittest.TestCase):
    def test_ten_variants_per_new_input_and_completed_resume(self):
        with tempfile.TemporaryDirectory() as directory:
            args = SimpleNamespace(output=Path(directory), max_cases=2,
                                   variants=10, run_name='test', clock_period=10.0,
                                   part='xc7a35ticsg324-1L', fuznet_bin='fuznet')
            seeds = iter([12, 34, 56, 78])
            visited = []

            def generate(command, case, log, timeout):
                log.write_text('generation succeeded')
                (case / 'fuzzed_netlist.v').write_text('module top; endmodule')
                return {'state': 'finished', 'returncode': 0}

            def run_case(case, args, version, tools):
                visited.append(case)
                rows = [{'case': case.name, 'name': str(i), 'status': 'miter_pass', 'artifact_sha256': {}}
                        for i in range(args.variants + 2)]
                for row in rows:
                    folder = case / 'variants' / args.run_name / row['name']
                    folder.mkdir(parents=True)
                    (folder / 'result.json').write_text(json.dumps(row))
                return rows

            with patch.object(RUNNER, 'wait_for_resources', return_value=True), \
                 patch.object(RUNNER, 'execute', generate), \
                 patch.object(RUNNER, 'run_case', run_case), \
                 patch.object(RUNNER.secrets, 'randbits', side_effect=lambda bits: next(seeds)):
                RUNNER.continuous_run(args, 'Vivado test', {})
                self.assertEqual(len(visited), 2)
                self.assertEqual(json.loads((args.output / 'summary.json').read_text())['completed'], 24)
                args.max_cases = 1
                RUNNER.continuous_run(args, 'Vivado test', {})
                self.assertEqual(len(visited), 3)
                self.assertEqual(json.loads((args.output / 'summary.json').read_text())['completed'], 36)


class ParallelCampaign(unittest.TestCase):
    def test_worker_failure_stops_other_workers(self):
        with tempfile.TemporaryDirectory() as directory:
            args = SimpleNamespace(output=Path(directory), workers=2, vivado_bin='vivado',
                fuznet_bin='fuznet', variants=10, threads=4, seed=1, run_name='parallel',
                sequence_mode='skeleton-random',
                clock_period=10, timeout=600, verify_timeout=180,
                min_memory_gib=8, min_disk_gib=20, max_cases=None)
            children = []
            commands = []

            class Child:
                def __init__(self, command, **kwargs):
                    self.pid = 100 + len(children)
                    self.code = 1 if not children else None
                    self.signals = []
                    children.append(self)
                    commands.append(command)

                def poll(self):
                    return self.code

                def send_signal(self, signum):
                    self.signals.append(signum)
                    self.code = -signum

                def wait(self, timeout):
                    return self.code

            with patch.object(RUNNER.subprocess, 'Popen', Child):
                with self.assertRaisesRegex(RuntimeError, 'worker exited'):
                    RUNNER.parallel_run(args)
            self.assertEqual(len(children), 2)
            self.assertTrue(children[1].signals)
            self.assertFalse(RUNNER.WORKERS)
            self.assertNotEqual(commands[0][commands[0].index('--output') + 1],
                                commands[1][commands[1].index('--output') + 1])
            self.assertTrue(all(command[command.index('--workers') + 1] == '1'
                                for command in commands))
            self.assertTrue(all(command[command.index('--sequence-mode') + 1] == 'skeleton-random'
                                for command in commands))


class FailureHelpers(unittest.TestCase):
    def test_classify_failure_kinds(self):
        self.assertEqual(RUNNER.classify_failure(
            {'returncode': 139}, 'Abnormal program termination (11)'), 'tool_crash')
        self.assertEqual(RUNNER.classify_failure(
            {'returncode': 1}, 'incomplete or erroneous routing\nwhile executing'), 'routing_incomplete')
        self.assertEqual(RUNNER.classify_failure(
            {'state': 'timeout', 'returncode': None}, ''), 'timeout')
        self.assertEqual(RUNNER.classify_failure(
            {'returncode': 1}, 'some other error'), 'tool_error')
        self.assertIsNone(RUNNER.classify_failure(
            {'returncode': 0},
            'if {![report_route_status ...]} {error "incomplete or erroneous routing"}'))

    def test_skeleton_physical_post_gets_conditional_repair(self):
        stages = {'place': ['place_design'], 'route': ['route_design'],
                  'physical_post': ['phys_opt_design -critical_cell_opt']}
        info = {'part': 'xc7a35ticsg324-1L', 'top': 'top', 'clock_period': 10.0}
        tcl = RUNNER.generate_tcl(stages, info, 2, skeleton=True)
        self.assertIn('physical repair failed', tcl)
        self.assertIn('route_design -no_timing_driven -no_psir', tcl)
        self.assertIn('snapshot 03_physical_post_repair', tcl)
        fixed = RUNNER.generate_tcl(stages, info, 2, skeleton=False)
        self.assertNotIn('physical repair failed', fixed)


class OutcomeSignature(unittest.TestCase):
    def test_mismatch_signature_parses_verilator_log(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            (folder / 'logs').mkdir()
            log = folder / 'logs' / 'verilator_run.log'
            log.write_text('[TB] Triggered at cycle 3\n'
                           '[TB] Triggered by wire _086_\n'
                           '[TB] Triggered by wire _100_\n')
            self.assertEqual(RUNNER.mismatch_signature(folder),
                             (3, ('_086_', '_100_')))
            log.write_text('[TB] PASS (1000000 cycles)\n')
            self.assertIsNone(RUNNER.mismatch_signature(folder))


if __name__ == '__main__':
    unittest.main()
