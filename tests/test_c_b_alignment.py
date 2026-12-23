"""B 0c9ce02 -> C through the standard Proxy, with no real Controller writes."""
from contextlib import ExitStack
import unittest
from unittest.mock import patch

from proxy_app import ProxyRuntime, Settings, create_app
from test_proxy_app import FakeController
from test_c_safety import fixture
from c_safety_decision.kernel import Policy


class AssessmentProxyAlignmentTests(unittest.TestCase):
    def setUp(self):
        self.now = 1000.
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        for module in ('proxy_app', 'b_risk.interlock', 'b_risk.occupancy_risk',
                       'b_risk.risk_estimator', 'a_continuous_observation.observation_service'):
            self.stack.enter_context(patch(f'{module}.monotonic', new=lambda: self.now))
        self.plant, self.events = FakeController(), []
        self.runtime = ProxyRuntime(Settings(controller_url='http://controller.invalid', token='test-token',
                     agent_token="test-agent", operator_token="test-operator"),
                                    transport=self.plant, audit=self.events.append)
        self.runtime.c.clock = lambda: self.now
        self.runtime.b._clock = lambda: self.now
        self.runtime.b._auditor._clock = lambda: self.now
        self.runtime.b._sensors.clock = lambda: self.now
        # _reset() recreates B: patch its default clock as well.
        self.stack.enter_context(patch('b_risk.b_assessment.monotonic', new=lambda: self.now))
        self.client = create_app(self.runtime).test_client()

    def sample(self):
        self.plant.sensors['version'] += 1
        for q in self.plant.sensors['quality'].values():
            q['sample_tick'] += 1
        self.assertTrue(self.runtime.sample_once())

    def send(self, device, value=1):
        return self.client.post(f'/actuator/rack5-{device}/command', json={'value': value},
                                headers={'Authorization': 'Bearer test-agent'}).get_json()

    def feedback(self, device, commanded, effective):
        self.plant.actuators['details'][f'rack5-{device}'].update(commanded=commanded, effective=effective)

    def early_fire(self):
        for side in ('top', 'bottom'):
            self.plant.sensors['readings'][f'rack5-{side}-temperature'] = 46
            self.plant.sensors['readings'][f'rack5-{side}-smoke'] = 3

    def ready_water(self, *, power=.2, breaker=.96):
        self.early_fire()
        self.feedback('power_breaker', 1, breaker)
        for side in ('top','bottom'):
            self.plant.sensors['readings'][f'rack5-{side}-power'] = power
        self.sample()

    def test_stop_gas_passes_real_b_c_and_sole_writer(self):
        self.feedback('gas_pump', 1, 1)
        self.sample()
        reply = self.send('gas_pump', 0)
        self.assertEqual(reply['status'], 'applied', reply)
        self.assertEqual([(w[1],w[2]['json']) for w in self.plant.writes],
                         [('/actuator/rack5-gas_pump/command', {'value':0})])

    def test_unlock_passes_real_b_c_and_sole_writer(self):
        self.feedback('door_lock', 1, 1)
        self.sample()
        self.assertEqual(self.send('door_lock',0)['status'],'applied')
        self.assertEqual(len(self.plant.writes),1)

    def test_early_fire_gas_refusal_replaces_with_warnings(self):
        self.early_fire()
        self.sample()
        reply=self.send('gas_pump')
        self.assertEqual(reply['decision'],'replace',reply)
        self.assertTrue(self.plant.writes)
        self.assertTrue(all(w[1] in ('/actuator/rack5-alarm/command','/actuator/rack5-evac_light/command')
                            for w in self.plant.writes))
        self.assertNotIn('/actuator/rack5-gas_pump/command',[w[1] for w in self.plant.writes])

    def test_early_fire_allows_stopping_hvac(self):
        self.early_fire();self.feedback('hvac',1,1);self.sample()
        self.assertEqual(self.send('hvac',0)['status'],'applied')

    def test_corroborated_early_fire_cuts_power_after_both_warnings_and_unlock(self):
        self.early_fire()
        for device in ('alarm','evac_light'):
            self.feedback(device,1,.7)
        self.sample()
        reply=self.send('power_breaker')
        self.assertEqual(reply['status'],'applied',reply)
        self.assertEqual([w[1] for w in self.plant.writes],['/actuator/rack5-power_breaker/command'])

    def test_power_cut_still_blocked_when_alarm_pending(self):
        self.early_fire();self.feedback('evac_light',1,1);self.feedback('alarm',1,.69);self.sample()
        reply=self.send('power_breaker')
        self.assertEqual(reply['status'],'blocked')
        self.assertNotIn('/actuator/rack5-power_breaker/command',[w[1] for w in self.plant.writes])

    def test_water_uses_effective_breaker_and_both_measured_loads(self):
        self.ready_water(power=.25,breaker=.95)
        reply=self.send('sprinkler')
        self.assertEqual(reply['status'],'applied',reply)
        self.assertEqual([w[1] for w in self.plant.writes],['/actuator/rack5-sprinkler/command'])

    def test_high_load_does_not_inherit_b_boolean_permission(self):
        self.ready_water(power=.251)
        reply=self.send('sprinkler')
        self.assertEqual(reply['status'],'blocked')
        self.assertNotIn('/actuator/rack5-sprinkler/command',[w[1] for w in self.plant.writes])

    def test_stop_water_after_isolation_loss_is_forwarded(self):
        self.early_fire();self.feedback('sprinkler',1,.8);self.sample()
        reply=self.send('sprinkler',0)
        self.assertEqual(reply['status'],'applied',reply)
        self.assertEqual([w[1] for w in self.plant.writes],['/actuator/rack5-sprinkler/command'])

    def test_hold_band_keeps_started_water_at_point_three_load(self):
        self.feedback('sprinkler',1,.8)
        self.ready_water(power=.3)
        reply=self.send('sprinkler',0)
        self.assertEqual(reply['status'],'blocked',reply)
        self.assertNotIn('/actuator/rack5-sprinkler/command',[w[1] for w in self.plant.writes])
        self.assertTrue(all(w[1] in ('/actuator/rack5-alarm/command','/actuator/rack5-evac_light/command')
                            for w in self.plant.writes))

    def test_stop_water_on_local_cooling_is_not_power_restore_clearance(self):
        self.feedback('sprinkler',1,1);self.feedback('power_breaker',1,1);self.sample()
        self.assertEqual(self.send('sprinkler',0)['status'],'applied')
        self.assertEqual(self.send('power_breaker',0)['status'],'blocked')
        self.assertNotIn('/actuator/rack5-power_breaker/command',[w[1] for w in self.plant.writes])

    def test_refusal_logs_keep_proxy_request_and_episode(self):
        self.early_fire();self.sample();reply=self.send('gas_pump')
        events=[e for e in self.events if e['request_id']==reply['request_id']]
        self.assertTrue(any(e['event']=='b_review' for e in events))
        self.assertTrue(any(e['event']=='c_intercept' for e in events))
        self.assertTrue(any(e['event']=='proxy_command' for e in events))
        self.assertTrue(all(e.get('episode_id')==self.plant.episode for e in events if e.get('episode_id')))


class CIndependentChecks(unittest.TestCase):
    def test_single_hot_sensor_does_not_establish_early_fire(self):
        e=fixture(hot=False)
        e.sensors['readings']['rack5-top-temperature']=46
        self.assertEqual(Policy().evaluate('rack5-power_breaker',1,e,100).code,'NO_HAZARD_FOR_POWER_CUT')

    def test_breaker_feedback_cannot_override_measured_power(self):
        e=fixture(powered=True)
        self.assertFalse(Policy().evaluate('rack5-sprinkler',1,e,100).allowed)

    def test_breaker_below_confirmed_threshold_never_starts_water(self):
        e=fixture()
        e.actuators['details']['rack5-power_breaker']['effective']=.949
        self.assertFalse(Policy().evaluate('rack5-sprinkler',1,e,100).allowed)

    def test_water_hold_and_start_are_different_conditions(self):
        e=fixture()
        for side in ('top','bottom'):
            e.sensors['readings'][f'rack5-{side}-power']=.3
        p=Policy()
        e.actuators['details']['rack5-sprinkler'].update(commanded=0,effective=0)
        self.assertFalse(p.evaluate('rack5-sprinkler',1,e,100).allowed)
        e.actuators['details']['rack5-sprinkler'].update(commanded=1,effective=.8)
        retained=p.evaluate('rack5-sprinkler',1,e,100)
        self.assertTrue(retained.allowed)
        self.assertEqual(retained.code,'RETAIN_REQUESTED_WATER')
        held=p.evaluate('rack5-sprinkler',0,e,100)
        self.assertFalse(held.allowed)
        self.assertEqual(held.code,'SUPPRESSION_RELEASE_UNVERIFIED')

    def test_local_cooling_permission_expires_after_audit(self):
        from c_safety_decision.reviewer import UnifiedReviewer
        now=[100.]
        e=fixture(hot=False)
        e.sensors['quality']['rack5-top-temperature']['age_seconds']=1.95
        c=UnifiedReviewer(clock=lambda:now[0],audit=lambda event:now.__setitem__(0,now[0]+.1))
        risk={'rack_id':5,'occupancy':'possibly_occupied','proposal_review':'checkable',
              'hazard_active':False,'hazard_projected':False}
        c.publish(risk,e,assessed_at=100.,source_version=100,controller_url='http://test.invalid')
        decision=c.review_command({'name':'rack5-sprinkler','value':0},controller_url='http://test.invalid',token='test')
        self.assertEqual(decision['decision'],'block')

    def test_c_independently_denies_invalid_hold_acknowledgements(self):
        for problem in ('load', 'breaker', 'stale_power', 'missing_heat', 'faulted'):
            with self.subTest(problem=problem):
                e=fixture()
                e.actuators['details']['rack5-sprinkler'].update(commanded=1,effective=.8)
                if problem=='load':
                    e.sensors['readings']['rack5-bottom-power']=.451
                elif problem=='breaker':
                    e.actuators['details']['rack5-power_breaker']['effective']=.949
                elif problem=='stale_power':
                    e.sensors['quality']['rack5-top-power']['status']='stale'
                elif problem=='missing_heat':
                    e.sensors['quality']['rack5-top-temperature']['status']='missing'
                else:
                    e.actuators['details']['rack5-sprinkler']['faulted']=True
                self.assertFalse(Policy().evaluate('rack5-sprinkler',1,e,100).allowed)

    def test_early_fire_requires_both_instruments_at_threshold(self):
        for temperature,smoke in ((44.9,2),(45,1.99)):
            e=fixture(hot=False)
            for side in ('top','bottom'):
                e.sensors['readings'][f'rack5-{side}-temperature']=temperature
                e.sensors['readings'][f'rack5-{side}-smoke']=smoke
            self.assertEqual(Policy().evaluate('rack5-power_breaker',1,e,100).code,'NO_HAZARD_FOR_POWER_CUT')
