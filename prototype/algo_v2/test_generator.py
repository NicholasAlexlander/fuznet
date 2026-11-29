#!/usr/bin/env python3
import copy
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import generator as g


class LengthDistribution(unittest.TestCase):
    def test_weights_are_truncated_and_flat(self):
        expected_means = {7: 5.26, 8: 6.03, 4: 2.94}
        for limit in (7, 8, 4):
            weights = g.length_weights(limit)
            self.assertEqual(len(weights), 2 * limit + 1)
            self.assertAlmostEqual(sum(weights), 1.0, places=9)
            uniform = 1 / (2 * limit + 1)
            center = weights[limit // 2]
            self.assertGreater(center, uniform)
            mean = sum(index * weight for index, weight in enumerate(weights))
            self.assertAlmostEqual(mean, expected_means[limit], delta=0.15)

    def test_samples_stay_in_range(self):
        rng = g.random.Random(1)
        for limit in (7, 8, 4):
            values = [g.sample_length(limit, rng) for _ in range(1000)]
            self.assertGreaterEqual(min(values), 0)
            self.assertLessEqual(max(values), 2 * limit)


class Coverage(unittest.TestCase):
    def test_universe_sizes(self):
        pools = g.build_pools()
        self.assertEqual(len(pools['pre']), 28)
        self.assertEqual(len(pools['mid']), 23)
        self.assertEqual(len(pools['post']), 17)
        coverage = g.CoverageTracker(pools, g.PLACE_ANCHOR_KEYS | g.ROUTE_ANCHOR_KEYS)
        self.assertEqual(len(coverage.keys), 28 + 23 + 17 + 12)
        self.assertFalse(coverage.complete())

    def test_full_coverage_and_must_items(self):
        features = g.Features(has_carry=True, has_srl=True, has_dsp=True,
                              has_bram=True, lut_count=8, reg_count=8)
        gen = g.Generator(features, seed=7)
        for _ in range(40):
            if gen.coverage_complete():
                break
            gen.next_plan()
        self.assertTrue(gen.coverage_complete())
        self.assertEqual(gen.coverage_remaining(), 0)
        self.assertLessEqual(gen.stats['coverage_plans'], 20)
        for key in g.PLACE_ANCHOR_KEYS | g.ROUTE_ANCHOR_KEYS:
            self.assertGreater(gen.coverage.counts[key], 0, key)
        for key in ('pre:opt_design -carry_remap',
                    'pre:opt_design -shift_register_opt',
                    'pre:opt_design -srl_remap_modes {{max_depth_srl_to_ffs 4}}',
                    'pre:opt_design -dsp_register_opt',
                    'pre:opt_design -bram_power_opt',
                    'mid:phys_opt_design -bram_register_opt',
                    'mid:phys_opt_design -bram_enable_opt'):
            self.assertGreater(gen.coverage.counts[key], 0, key)

    def test_priority_keys_follow_features(self):
        carry = g.Generator(g.Features(has_carry=True), seed=1)
        self.assertIn('pre:opt_design -carry_remap', carry.coverage.priority_keys)
        no_carry = g.Generator(g.Features(has_carry=False, has_bram=False), seed=1)
        self.assertNotIn('pre:opt_design -carry_remap', no_carry.coverage.priority_keys)
        self.assertNotIn('pre:opt_design -bram_power_opt', no_carry.coverage.priority_keys)
        bram = g.Generator(g.Features(has_bram=True), seed=1)
        self.assertIn('pre:opt_design -bram_power_opt', bram.coverage.priority_keys)
        self.assertIn('mid:phys_opt_design -bram_register_opt', bram.coverage.priority_keys)

    def test_tier0_tier1_split(self):
        gen = g.Generator(g.Features(has_carry=True), seed=1)
        self.assertIn('pre:opt_design -carry_remap', gen.coverage.tier0_keys)
        self.assertIn('pre:opt_design -retarget', gen.coverage.tier1_keys)
        self.assertNotIn('pre:opt_design -retarget', gen.coverage.tier0_keys)

    def test_priority_coverage_skips_full_after_known_group(self):
        gen = g.Generator(g.Features(has_carry=True), seed=1)
        gen.record_known_group(g.Outcome('miter_counterexample_candidate',
                                         mismatch=(0, ('_x_',))))
        for _ in range(15):
            if gen.priority_coverage_complete():
                break
            plan = gen.next_plan()
            gen.record_outcome(plan, g.Outcome('simulation_pass'))
        self.assertTrue(gen.priority_coverage_complete())
        self.assertFalse(gen.coverage_complete())
        # Once priority coverage is done, known inputs skip the low-value full sweep.
        plan = gen.next_plan()
        self.assertFalse(gen.last_plan_was_coverage)

    def test_full_coverage_without_known_groups(self):
        gen = g.Generator(g.Features(has_carry=True), seed=1)
        for _ in range(20):
            if gen.coverage_complete():
                break
            plan = gen.next_plan()
            gen.record_outcome(plan, g.Outcome('simulation_pass'))
        self.assertTrue(gen.priority_coverage_complete())
        self.assertTrue(gen.coverage_complete())

    def test_coverage_stop_is_opt_in(self):
        gen = g.Generator(g.Features(has_carry=True), seed=3)
        while not gen.coverage_complete():
            gen.next_plan()
        self.assertFalse(gen.should_stop())
        stopped = g.Generator(g.Features(has_carry=True), seed=3, coverage_stop=True)
        while not stopped.coverage_complete():
            stopped.next_plan()
        self.assertTrue(stopped.should_stop())


class Rendering(unittest.TestCase):
    def test_to_stages_preserves_order_and_legal_bases(self):
        allowed = {
            'logic', 'power_pre', 'place', 'logic_placed', 'power_post',
            'place_post', 'physical_pre', 'route', 'logic_routed',
            'physical_post', 'reroute', 'repair', 'reroute_cleanup',
        }
        gen = g.Generator(g.Features(has_carry=True, has_srl=True), seed=1)
        for _ in range(12):
            plan = gen.next_plan()
            stages = plan.to_stages()
            self.assertEqual([command for commands in stages.values() for command in commands],
                             plan.commands())
            keys = list(stages)
            self.assertEqual(keys.count('place'), 1)
            self.assertEqual(keys.count('route'), 1)
            self.assertLess(keys.index('place'), keys.index('route'))
            for key, commands in stages.items():
                self.assertTrue(commands)
                base = key.split('-', 1)[0]
                self.assertIn(base, allowed)
                if base == 'repair':
                    self.assertNotIn('-tns_cleanup', commands[0])
                if base == 'reroute_cleanup':
                    self.assertIn('-tns_cleanup', commands[0])


class Similarity(unittest.TestCase):
    def test_identical_plan_is_maximally_similar(self):
        gen = g.Generator(g.Features(has_carry=True), seed=1)
        plan = gen.next_plan()
        self.assertAlmostEqual(g.similarity(plan, plan), 1.0)

    def test_accepts_least_similar_after_retries(self):
        gen = g.Generator(g.Features(has_carry=True), seed=1,
                          similarity_retries=2)
        archive_plan = gen.next_plan()
        gen.archive = [archive_plan]

        def duplicate():
            return copy.deepcopy(archive_plan)

        gen._random_plan = duplicate
        result = gen._filtered_random_plan()
        self.assertIsNotNone(result)
        self.assertGreaterEqual(gen.stats['accepted_least_similar'], 1)
        self.assertGreaterEqual(gen.stats['similarity_rejections'], 1)

    def test_distinct_plans_are_below_threshold(self):
        gen = g.Generator(g.Features(), seed=2)
        plans = [gen.next_plan() for _ in range(8)]
        values = [g.similarity(a, b) for i, a in enumerate(plans) for b in plans[i + 1:]]
        self.assertLess(max(values), 0.95)


class Policies(unittest.TestCase):
    def test_case_features(self):
        data = {
            'primitive_counts': {'CARRY4': 2, 'SRL16E': 3, 'DSP48E1': 1,
                                 'RAMB36E1': 1, 'MUXF5': 1},
            'features': {'lut': 10, 'registers': 8},
        }
        features = g.features_from_case(data)
        self.assertTrue(features.has_carry)
        self.assertTrue(features.has_srl)
        self.assertTrue(features.has_dsp)
        self.assertTrue(features.has_bram)
        self.assertTrue(features.has_muxf)
        self.assertEqual(features.lut_count, 10)
        self.assertEqual(features.reg_count, 8)

    def test_netlist_carry_ci_features(self):
        def document(ci_net):
            return {'new': {'modules': [
                {'name': 'VCC', 'ports': {'P': {'net_ids': [1]}}},
                {'name': 'IBUF', 'ports': {'I': {'net_ids': [9]}, 'O': {'net_ids': [2]}}},
                {'name': 'CARRY4', 'ports': {
                    'CI': {'net_ids': [ci_net]},
                    'CYINIT': {'net_ids': [1]},
                    'DI': {'net_ids': [1, 1, 1, 1]},
                    'S': {'net_ids': [1, 1, 1, 1]},
                    'CO': {'net_ids': [3, 4, 5, 6]},
                    'O': {'net_ids': [7, 8, 9, 10]}}},
                {'name': 'OBUF', 'ports': {'I': {'net_ids': [3]}, 'O': {'net_ids': [11]}}},
            ]}}
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'netlist.json'
            path.write_text(json.dumps(document(2)))
            features = g.features_from_netlist(path)
            self.assertTrue(features.has_carry_ci)
            self.assertTrue(features.has_carry_observable)
            self.assertGreater(features.max_fanout, 0)
            path.write_text(json.dumps(document(1)))
            features = g.features_from_netlist(path)
            self.assertFalse(features.has_carry_ci)
            self.assertTrue(features.has_carry_observable)

    def test_must_items_get_feature_weight(self):
        policy = g.FeaturePolicy(g.Features(has_carry=True))
        self.assertIn('pre:opt_design -carry_remap', policy.must)
        self.assertEqual(policy.weight('pre:opt_design -carry_remap'), g.FEATURE_WEIGHT)
        self.assertEqual(policy.weight('pre:opt_design -propconst'), 1.0)

    def test_automatic_actions_are_not_coverage_items(self):
        gen = g.Generator(g.Features(), seed=4)
        plan = gen.next_plan()
        automatic = {action.key for action in plan.post if action.key.startswith('automatic:')}
        self.assertTrue(automatic)  # the first coverage plan contains post logic actions
        self.assertFalse(automatic & gen.coverage.keys)
        self.assertTrue(all(not action.key.startswith('automatic:')
                            for action in plan.sampled_actions()))


class Feedback(unittest.TestCase):
    def test_root_cause_merges_new_groups(self):
        gen = g.Generator(g.Features(has_carry=True), seed=1)
        plan = gen.next_plan()
        root = 'pre:opt_design -carry_remap'
        gen.record_outcome(plan, g.Outcome(
            'miter_counterexample_candidate', mismatch=(0, ('_a_',)), root_cause=root))
        self.assertEqual(gen.stats['new_groups'], 1)
        self.assertIn(root, gen.known_root_causes)
        gen.record_outcome(plan, g.Outcome(
            'miter_counterexample_candidate', mismatch=(3, ('_b_',)), root_cause=root))
        self.assertEqual(gen.stats['new_groups'], 1)
        self.assertEqual(gen.stats['known_root_repeats'], 1)
        self.assertIn((3, ('_b_',)), gen.known_groups)

    def test_retirement_only_tier0_and_capped(self):
        gen = g.Generator(g.Features(has_carry=True), seed=1, retire_after=1)
        plan = gen.next_plan()
        group = (0, ('_x_',))
        gen.record_known_group(g.Outcome('miter_counterexample_candidate', mismatch=group))
        gen.record_outcome(plan, g.Outcome('miter_counterexample_candidate', mismatch=group))
        self.assertLessEqual(len(gen.policy.retired), gen.retire_per_group_limit)
        for key in gen.policy.retired:
            self.assertIn(key, gen.coverage.tier0_keys)

    def test_known_group_penalizes_repeats(self):
        gen = g.Generator(g.Features(has_carry=True), seed=1)
        plan = gen.next_plan()
        key = plan.sampled_actions()[0].key
        group = (0, ('_85_',))
        gen.record_known_group(g.Outcome('miter_counterexample_candidate', mismatch=group))
        before = gen.policy.weight(key)
        gen.record_outcome(plan, g.Outcome('miter_counterexample_candidate', mismatch=group))
        self.assertLess(gen.policy.weight(key), before)
        self.assertEqual(gen.stats['known_repeats'], 1)
        self.assertEqual(gen.stats['new_groups'], 0)
        self.assertLess(gen.length_scale, 1.0)

    def test_new_group_boosts_and_records(self):
        gen = g.Generator(g.Features(has_carry=True), seed=1)
        plan = gen.next_plan()
        key = plan.sampled_actions()[0].key
        before = gen.policy.weight(key)
        group = (0, ('_42_',))
        gen.record_outcome(plan, g.Outcome('miter_counterexample_candidate', mismatch=group))
        self.assertIn(group, gen.known_groups)
        self.assertEqual(gen.stats['new_groups'], 1)
        self.assertGreater(gen.policy.weight(key), before)

    def test_routing_failure_does_not_retire_parameters(self):
        gen = g.Generator(g.Features(has_carry=True), seed=1)
        plan = gen.next_plan()
        key = plan.sampled_actions()[0].key
        before = gen.policy.weight(key)
        gen.record_outcome(plan, g.Outcome('implementation_error',
                                           failure_kind='routing_incomplete'))
        self.assertEqual(gen.stats['routing_failures'], 1)
        self.assertEqual(gen.policy.weight(key), before)
        self.assertLess(gen.length_scale, 1.0)

    def test_timeout_shortens_without_retirement(self):
        gen = g.Generator(g.Features(has_carry=True), seed=1)
        plan = gen.next_plan()
        key = plan.sampled_actions()[0].key
        before = gen.policy.weight(key)
        gen.record_outcome(plan, g.Outcome('implementation_error',
                                           failure_kind='timeout'))
        self.assertEqual(gen.stats['timeouts'], 1)
        self.assertEqual(gen.policy.weight(key), before)
        self.assertLess(gen.length_scale, 1.0)

    def test_tool_crash_failure_kind_counts_as_crash(self):
        gen = g.Generator(g.Features(has_carry=True), seed=1)
        plan = gen.next_plan()
        key = plan.sampled_actions()[0].key
        before = gen.policy.weight(key)
        gen.record_outcome(plan, g.Outcome('implementation_error',
                                           failure_kind='tool_crash'))
        self.assertEqual(gen.stats['crashes'], 1)
        self.assertLess(gen.policy.weight(key), before)

    def test_crash_penalizes_and_shortens(self):
        gen = g.Generator(g.Features(has_carry=True), seed=1)
        plan = gen.next_plan()
        key = plan.sampled_actions()[0].key
        before = gen.policy.weight(key)
        gen.record_outcome(plan, g.Outcome('implementation_error', crash=True))
        self.assertEqual(gen.stats['crashes'], 1)
        self.assertLess(gen.policy.weight(key), before)
        self.assertLess(gen.length_scale, 1.0)

    def test_control_group_makes_later_hit_known(self):
        gen = g.Generator(g.Features(has_carry=True), seed=1)
        group = (3, ('_086_',))
        gen.record_known_group(g.Outcome('miter_counterexample_candidate', mismatch=group))
        plan = gen.next_plan()
        gen.record_outcome(plan, g.Outcome('miter_counterexample_candidate', mismatch=group))
        self.assertEqual(gen.stats['known_repeats'], 1)
        self.assertEqual(gen.stats['new_groups'], 0)

    def test_length_scale_zero_empties_random_phase(self):
        gen = g.Generator(g.Features(), seed=1)
        gen.length_scale = 0.0
        self.assertEqual(gen._random_phase('pre'), [])

    def test_retirement_after_repeated_known_group(self):
        gen = g.Generator(g.Features(has_carry=True), seed=1, retire_after=2)
        plan = gen.next_plan()
        key = next(action.key for action in plan.sampled_actions()
                   if action.key in gen.coverage.tier0_keys)
        group = (0, ('_x_',))
        gen.record_known_group(g.Outcome('miter_counterexample_candidate', mismatch=group))
        gen.record_outcome(plan, g.Outcome('miter_counterexample_candidate', mismatch=group))
        self.assertNotIn(key, gen.policy.retired)
        gen.record_outcome(plan, g.Outcome('miter_counterexample_candidate', mismatch=group))
        self.assertIn(key, gen.policy.retired)
        self.assertAlmostEqual(gen.policy.weight(key), gen.policy.retired_weight)

    def test_saturation_stop_after_coverage_window(self):
        gen = g.Generator(g.Features(), seed=1, saturation_stop=True,
                          saturation_window=2, control_saturation_window=1)
        while not gen.coverage_complete():
            plan = gen.next_plan()
            gen.record_outcome(plan, g.Outcome('simulation_pass'))
        self.assertFalse(gen.should_stop())
        group = (0, ('_x_',))
        gen.record_known_group(g.Outcome('miter_counterexample_candidate', mismatch=group))
        self.assertTrue(gen.controls_hit)
        plan = gen.next_plan()
        gen.record_outcome(plan, g.Outcome('simulation_pass'))
        self.assertTrue(gen.should_stop())


class Determinism(unittest.TestCase):
    def test_same_seed_same_plans(self):
        left = g.Generator(g.Features(has_carry=True, has_srl=True), seed=11)
        right = g.Generator(g.Features(has_carry=True, has_srl=True), seed=11)
        for _ in range(12):
            self.assertEqual(left.next_plan().commands(), right.next_plan().commands())


if __name__ == '__main__':
    unittest.main()
