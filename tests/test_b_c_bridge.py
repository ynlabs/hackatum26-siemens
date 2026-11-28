"""B Assessment snapshot + C + A sole-writer regression tests, no live controller."""
from contextlib import ExitStack
from copy import deepcopy
import unittest
from unittest.mock import patch

from c_safety.b_bridge import AssessmentBridge
from proxy_app import create_app
from test_c_safety import fixture
from test_proxy import FakeTransport

URL = 'http://controller.invalid:6060'


class BridgeTests(unittest.TestCase):
    def setUp(self):
        self.now = 100.
        self.events = []
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        for module in ('interlock', 'occupancy_risk', 'risk_estimator'):
            self.stack.enter_context(patch(f'{module}.monotonic', new=lambda: self.now))
        self.bridge = AssessmentBridge(epoch='run1', controller_url=URL, simulation_tick_hz=1,
                                       clock=lambda: self.now, audit=self.events.append)
        e = fixture(hot=False)
        self.sensors, self.actuators = deepcopy(e.sensors), deepcopy(e.actuators)
        for side in ('top', 'bottom'):
            key = f'rack5-{side}-proximity'
            self.sensors['readings'][key] = 0
            self.sensors['quality'][key] = {'status': 'good', 'sample_tick': 100, 'age_seconds': 0}

    def publish(self):
        return self.bridge.publish_frame(self.sensors, self.actuators,
                                         sensor_received_at=self.now, actuator_received_at=self.now)

    def review(self, device='alarm', value=1, **kw):
        return self.bridge.review_command({'name': f'rack5-{device}', 'value': value},
                                         controller_url=URL, token='test', **kw)

    def test_actual_b_then_c_then_only_a_sends(self):
        self.publish()
        transport = FakeTransport()
        client = create_app(controller_url=URL, token='test', reviewer=self.bridge.review_command,
                            request_func=transport).test_client()
        result = client.post('/actuator/rack5-alarm/command', json={'value': 1},
                             headers={'Authorization': 'Bearer test'})
        self.assertEqual(result.get_json()['status'], 'applied')
        self.assertEqual(len(transport.calls), 1)
        self.assertEqual(transport.calls[0]['json'], {'value': 1})
        card = self.events[-1]['b_command_review']
        self.assertIn('UNKNOWN_PROPOSAL_SOURCE_TICK', card['tags'])
        self.assertIn('UNKNOWN_WORLD_TICK', card['tags'])

    def test_b_stale_proposal_veto_is_not_lost(self):
        self.publish()
        result = self.review(source_tick=90, world_tick=100)
        self.assertEqual(result['decision'], 'block')
        self.assertIn('B_COMMAND_REJECTED', result['reason'])

    def test_b_oscillation_veto_is_not_lost(self):
        self.publish()
        self.review('hvac', 1)
        self.review('hvac', 0)
        result = self.review('hvac', 1)
        self.assertIn('B_COMMAND_REJECTED', result['reason'])

    def test_duplicate_frame_never_renews_b_or_c(self):
        self.publish()
        self.now += 3
        self.assertFalse(self.publish())
        self.assertEqual(self.review()['decision'], 'block')

    def test_reset_same_label_clears_everything(self):
        self.publish()
        self.assertEqual(self.review()['decision'], 'allow')
        self.bridge.reset('run1')
        self.assertEqual(self.review()['decision'], 'block')

    def test_version_regression_clears_previous_approval(self):
        self.publish()
        self.sensors['version'] = 1
        with self.assertRaises(ValueError):
            self.publish()
        self.assertEqual(self.review()['decision'], 'block')

    def test_raw_age_ticks_converted_once_and_input_untouched(self):
        self.bridge = AssessmentBridge(epoch='run1', controller_url=URL, simulation_tick_hz=.5,
                                       clock=lambda: self.now, audit=self.events.append)
        self.sensors['quality']['rack5-top-temperature']['age_seconds'] = 1
        self.publish()
        self.assertEqual(self.bridge._frames[5].sensors['quality']['rack5-top-temperature']['age_seconds'], 2)
        self.assertEqual(self.sensors['quality']['rack5-top-temperature']['age_seconds'], 1)

    def test_b_deadline_expiry_during_audit_revokes_allow(self):
        self.publish()
        self.bridge.c.audit = lambda event: setattr(self, 'now', self.now + 2.1)
        result = self.review()
        self.assertEqual(result['decision'], 'block')

    def test_incorrect_command_binding_blocks(self):
        self.publish()
        original = self.bridge.b.review_command
        def wrong(*a, **kw):
            card = original(*a, **kw)
            card['supporting_values']['requested_value'] = 0
            return card
        with patch.object(self.bridge.b, 'review_command', side_effect=wrong):
            self.assertEqual(self.review()['decision'], 'block')

    def test_zero_probability_is_not_gas_clearance(self):
        self.publish()
        original = self.bridge.b.review_command
        def zero(*a, **kw):
            card = original(*a, **kw)
            card.update(block=False, trust_level='TRUST_DEGRADED', p_occ=0, occupancy_latched=False)
            card['observation'].update(p_occ=0, occupancy_latched=False, occupancy='clear')
            return card
        with patch.object(self.bridge.b, 'review_command', side_effect=zero):
            self.assertNotEqual(self.review('gas_pump', 1)['decision'], 'allow')

    def test_b_vetoed_gas_can_only_be_replaced_with_reviewed_warnings(self):
        for side in ('top', 'bottom'):
            self.sensors['readings'][f'rack5-{side}-temperature'] = 100
            self.sensors['readings'][f'rack5-{side}-smoke'] = 25
        for device in ('alarm', 'evac_light'):
            self.actuators['details'][f'rack5-{device}'].update(commanded=0, effective=0)
        self.publish()
        result = self.review('gas_pump', 1)
        self.assertEqual(result['decision'], 'replace')
        self.assertEqual(result['actions'], [{'name': 'rack5-alarm', 'value': 1},
                                             {'name': 'rack5-evac_light', 'value': 1}])
        self.assertIn('B_COMMAND_REJECTED', result['reason'])

    def test_b_specific_deadline_is_rechecked_after_logging(self):
        self.publish()
        original = self.bridge.b.review_command
        def short(*a, **kw):
            card = original(*a, **kw)
            card['observation']['command_cache_valid_until'] = self.now + .05
            return card
        self.bridge.c.audit = lambda event: setattr(self, 'now', self.now + .1)
        with patch.object(self.bridge.b, 'review_command', side_effect=short):
            result = self.review()
        self.assertEqual(result['decision'], 'block')
        self.assertIn('B_COMMAND_EVIDENCE_EXPIRED', result['reason'])

    def test_bridge_reset_during_audit_revokes_approval(self):
        self.publish()
        self.bridge.c.audit = lambda event: self.bridge.reset('run1')
        result = self.review()
        self.assertEqual(result['decision'], 'block')
        self.assertIn('C_RESET_DURING_REVIEW', result['reason'])
