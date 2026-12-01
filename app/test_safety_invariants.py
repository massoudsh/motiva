"""Regression coverage for the fleet safety invariants (issue #20).

Each test pins one invariant so that removing or breaking the behaviour makes a
test fail. They reuse the existing fixture from ``test_server`` and run fully
offline against an isolated temporary database.
"""

import http.client
import json
import sqlite3
import time
import unittest

import charging
import server
import test_server


class Caller:
    """Minimal arbitrary-method HTTP helper on top of the shared fixture."""

    def request(self, method, path, payload=None):
        body = None if payload is None else json.dumps(payload).encode()
        client = http.client.HTTPConnection(*self.http.server_address, timeout=5)
        try:
            client.request(method, path, body, {'Content-Type': 'application/json'})
            response = client.getresponse()
            raw = response.read()
            # Unsupported methods answer with an HTML error page, not JSON.
            try:
                parsed = json.loads(raw) if raw else None
            except json.JSONDecodeError:
                parsed = None
            return response.status, parsed
        finally:
            client.close()


class ChargeThresholdInvariantTests(test_server.OperationsFixture, Caller):
    """A robot at or below the charge threshold gets no new work, and is queued."""

    def drain(self, robot_id, battery):
        status, _ = self.post('/api/telemetry', {'id': robot_id, 'status': 'waiting', 'battery': battery, 'position': {'x': 10, 'y': 10}})
        self.assertEqual(status, 200)

    def test_auto_dispatch_refuses_every_robot_at_the_threshold(self):
        for robot_id in ('R-01', 'R-04', 'R-07', 'R-12'):
            self.drain(robot_id, charging.CHARGE_THRESHOLD)
        status, data = self.post('/api/missions/2046/assign', {'auto': True})
        self.assertEqual(status, 409)
        self.assertEqual(data['error'], 'no_eligible_robot')
        self.assertIsNone(data['dispatch']['selected'])

    def test_auto_dispatch_resumes_one_point_above_the_threshold(self):
        for robot_id in ('R-01', 'R-04', 'R-07', 'R-12'):
            self.drain(robot_id, charging.CHARGE_THRESHOLD)
        self.drain('R-04', charging.CHARGE_THRESHOLD + 1)
        status, data = self.post('/api/missions/2046/assign', {'auto': True})
        self.assertEqual(status, 200)
        self.assertEqual(data['mission']['robot'], 'R-04')

    def test_manual_assignment_refuses_a_low_battery_robot(self):
        self.drain('R-04', 5)
        status, data = self.post('/api/missions/2046/assign', {'robot': 'R-04'})
        self.assertEqual(status, 409)
        self.assertEqual(data['error'], 'robot_battery_too_low')
        self.assertEqual(data['threshold'], charging.CHARGE_THRESHOLD)

        # The refusal must leave both the robot and the mission untouched.
        mission = next(item for item in server.response_payload()['missions']['items'] if item['id'] == 'M-2046')
        self.assertEqual(mission['status'], 'waiting')
        robot = next(item for item in server.response_payload()['robots'] if item['id'] == 'R-04')
        self.assertEqual(robot['status'], 'waiting')

    def test_manual_assignment_allows_a_robot_above_the_threshold(self):
        self.drain('R-04', charging.CHARGE_THRESHOLD + 1)
        self.assertEqual(self.post('/api/missions/2046/assign', {'robot': 'R-04'})[0], 200)

    def test_refused_low_robot_is_queued_once_and_consistently(self):
        self.drain('R-04', 10)
        status, data = self.post('/api/robots/R-04/charge', {})
        self.assertEqual(status, 409)
        self.assertEqual(data['error'], 'no_chargers_configured')
        self.assertTrue(data['queued'])

        first = self.get('/api/chargers')[1]
        self.assertEqual([entry['robot_id'] for entry in first['waiting']], ['R-04'])
        requested_at = first['waiting'][0]['requested_at']

        # Retrying must not duplicate the entry or reset its arrival time.
        self.post('/api/robots/R-04/charge', {})
        second = self.get('/api/chargers')[1]
        self.assertEqual(len(second['waiting']), 1)
        self.assertEqual(second['waiting'][0]['requested_at'], requested_at)


class ZoneRuleInvariantTests(test_server.OperationsFixture, Caller):
    """Restricted zones cannot be routed through; speed limits show up in plans."""

    def build(self):
        for node in ({'id': 'A', 'x': 10, 'y': 10}, {'id': 'B', 'x': 30, 'y': 10},
                     {'id': 'C', 'x': 50, 'y': 10}, {'id': 'D', 'x': 30, 'y': 40}):
            self.assertEqual(self.post('/api/map/nodes', {'kind': 'station', 'name': node['id'], **node})[0], 201)
        for edge in ({'source': 'A', 'target': 'B'}, {'source': 'B', 'target': 'C'},
                     {'source': 'A', 'target': 'D'}, {'source': 'D', 'target': 'C'}):
            self.assertEqual(self.post('/api/map/edges', edge)[0], 201)

    def rule(self, **payload):
        return self.post('/api/map/rules', payload)

    def test_restricted_zone_is_never_routed_through_when_a_detour_exists(self):
        self.build()
        self.assertEqual(self.rule(node_id='B', restricted=True)[1]['routing_enforced'], True)
        status, data = self.post('/api/map/route', {'start': 'A', 'goal': 'C'})
        self.assertEqual(status, 200)
        self.assertNotIn('B', data['path'])

    def test_restricted_zone_blocks_when_it_is_the_only_path(self):
        self.build()
        self.rule(node_id='B', restricted=True)
        self.post('/api/map/obstacles', {'node_id': 'D', 'active': True})
        status, data = self.post('/api/map/route', {'start': 'A', 'goal': 'C'})
        self.assertEqual(status, 409)
        self.assertEqual(data['error'], 'route_not_found')

    def test_lifting_restriction_restores_the_route(self):
        self.build()
        self.rule(node_id='B', restricted=True)
        self.assertNotIn('B', self.post('/api/map/route', {'start': 'A', 'goal': 'C'})[1]['path'])
        self.rule(node_id='B', restricted=False)
        self.assertEqual(self.post('/api/map/route', {'start': 'A', 'goal': 'C'})[1]['path'], ['A', 'B', 'C'])

    def test_speed_limit_is_reflected_in_the_route_plan(self):
        self.build()
        status, rule = self.rule(node_id='B', max_speed=30)
        self.assertEqual(status, 200)
        self.assertFalse(rule['speed_enforced'])

        status, route = self.post('/api/map/route', {'start': 'A', 'goal': 'C'})
        self.assertEqual(status, 200)
        self.assertEqual(route['speed_limits'], {'B': 30})
        self.assertEqual(route['effective_speed_limit'], 30)
        self.assertFalse(route['speed_enforced'], 'speed is advisory and must not claim enforcement')

    def test_speed_limit_is_reflected_in_mission_assignment(self):
        self.build()
        self.rule(node_id='B', max_speed=30)
        created = self.post('/api/missions', {'origin': 'A', 'destination': 'C'})[1]
        mission_id = created['mission']['id'][2:]
        status, data = self.post(f'/api/missions/{mission_id}/assign', {'robot': 'R-04'})
        self.assertEqual(status, 200)
        self.assertEqual(data['traffic']['speed_limits'], {'B': 30})
        self.assertEqual(data['traffic']['effective_speed_limit'], 30)


class CompletionInvariantTests(test_server.OperationsFixture, Caller):
    """Completing releases the robot and leases exactly once."""

    def corridor_mission(self):
        for node in ('A', 'B', 'C'):
            self.assertEqual(self.post('/api/map/nodes', {'id': node, 'kind': 'station', 'name': node, 'x': 10, 'y': 10})[0], 201)
        for edge in ({'source': 'A', 'target': 'B'}, {'source': 'B', 'target': 'C'}):
            self.assertEqual(self.post('/api/map/edges', edge)[0], 201)
        created = self.post('/api/missions', {'origin': 'A', 'destination': 'C'})[1]
        mission_id = created['mission']['id'][2:]
        status, data = self.post(f'/api/missions/{mission_id}/assign', {'robot': 'R-04'})
        self.assertEqual(status, 200)
        self.assertEqual(data['traffic']['leased_nodes'], ['B'])
        return mission_id

    def reservations(self):
        return self.get('/api/map')[1]['reservations']

    def test_completion_releases_robot_and_lease_once(self):
        mission_id = self.corridor_mission()
        self.assertEqual(len(self.reservations()), 1)

        status, done = self.post(f'/api/missions/{mission_id}/complete', {})
        self.assertEqual(status, 200)
        self.assertEqual(done['released_nodes'], 1)
        self.assertEqual(self.reservations(), [])
        robot = next(item for item in server.response_payload()['robots'] if item['id'] == 'R-04')
        self.assertEqual(robot['status'], 'waiting')
        mission = next(item for item in server.response_payload()['missions']['items'] if item['id'] == f'M-{mission_id}')
        self.assertEqual(mission['progress'], 100)

    def test_second_completion_cannot_release_again(self):
        mission_id = self.corridor_mission()
        self.assertEqual(self.post(f'/api/missions/{mission_id}/complete', {})[0], 200)
        status, data = self.post(f'/api/missions/{mission_id}/complete', {})
        self.assertEqual(status, 409)
        self.assertEqual(data['error'], 'only_running_missions_can_complete')
        self.assertEqual(self.reservations(), [])
        completes = [e for e in self.get('/api/audit?limit=50')[1]['entries'] if e['action'] == 'mission.complete']
        self.assertEqual(len(completes), 1)

    def test_completion_does_not_override_a_charging_robot(self):
        mission_id = self.corridor_mission()
        self.post('/api/telemetry', {'id': 'R-04', 'status': 'charging', 'battery': 60, 'position': {'x': 10, 'y': 10}})
        self.assertEqual(self.post(f'/api/missions/{mission_id}/complete', {})[0], 200)
        robot = next(item for item in server.response_payload()['robots'] if item['id'] == 'R-04')
        self.assertEqual(robot['status'], 'charging')


class AuditInvariantTests(test_server.OperationsFixture, Caller):
    """State changes are audited, and existing audit rows cannot be rewritten."""

    def test_mission_and_zone_changes_are_audited_with_actor(self):
        self.assertEqual(self.post('/api/map/nodes', {'id': 'Z1', 'kind': 'zone', 'name': 'Z1'})[0], 201)
        self.assertEqual(self.post('/api/map/rules', {'node_id': 'Z1', 'max_speed': 20, 'actor': 'ops-lead'})[0], 200)
        self.assertEqual(self.post('/api/missions/2046/assign', {'robot': 'R-04', 'actor': 'ops-lead'})[0], 200)
        self.assertEqual(self.post('/api/missions/2046/complete', {'actor': 'ops-lead'})[0], 200)

        entries = self.get('/api/audit?limit=50')[1]['entries']
        by_action = {entry['action']: entry for entry in entries}
        for action in ('zone.rule', 'mission.assign', 'mission.complete'):
            self.assertIn(action, by_action)
            self.assertEqual(by_action[action]['actor'], 'ops-lead')
        self.assertEqual(by_action['zone.rule']['subject'], 'Z1')

    def test_unknown_actor_defaults_instead_of_being_dropped(self):
        self.post('/api/missions/2046/assign', {'robot': 'R-04'})
        entry = self.get('/api/audit?limit=1')[1]['entries'][0]
        self.assertEqual(entry['action'], 'mission.assign')
        self.assertEqual(entry['actor'], 'operator')

    def test_audit_rows_cannot_be_changed_through_the_api(self):
        self.post('/api/missions/2046/assign', {'robot': 'R-04', 'actor': 'ops-lead'})
        before = self.get('/api/audit?limit=50')[1]['entries']
        self.assertTrue(before)

        for method in ('DELETE', 'PUT', 'PATCH'):
            for path in ('/api/audit', '/api/audit/1'):
                with self.subTest(method=method, path=path):
                    status, _ = self.request(method, path)
                    self.assertGreaterEqual(status, 400)
        # No write endpoint exists for audit either.
        self.assertEqual(self.post('/api/audit', {'id': 1, 'actor': 'forged'})[0], 404)

        self.assertEqual(self.get('/api/audit?limit=50')[1]['entries'], before)

    def test_new_events_append_without_rewriting_history(self):
        self.post('/api/missions/2046/assign', {'robot': 'R-04', 'actor': 'first'})
        before = self.get('/api/audit?limit=50')[1]['entries']
        self.post('/api/missions/2046/complete', {'actor': 'second'})
        after = self.get('/api/audit?limit=50')[1]['entries']
        self.assertEqual(len(after), len(before) + 1)
        self.assertEqual(after[1:], before)
        self.assertEqual(after[0]['action'], 'mission.complete')


class RepeatedRequestInvariantTests(test_server.OperationsFixture, Caller):
    """Repeating dispatch or completion is a safe conflict, not a second transition."""

    def test_repeated_assignment_does_not_retransition(self):
        self.assertEqual(self.post('/api/missions/2046/assign', {'robot': 'R-04', 'actor': 'ops'})[0], 200)
        status, data = self.post('/api/missions/2046/assign', {'robot': 'R-01', 'actor': 'ops'})
        self.assertEqual(status, 409)
        self.assertEqual(data['error'], 'mission_not_assignable')

        mission = next(item for item in server.response_payload()['missions']['items'] if item['id'] == 'M-2046')
        self.assertEqual(mission['robot'], 'R-04')
        self.assertEqual(mission['status'], 'running')
        assigns = [e for e in self.get('/api/audit?limit=50')[1]['entries'] if e['action'] == 'mission.assign']
        self.assertEqual(len(assigns), 1)

    def test_repeated_auto_dispatch_is_a_conflict(self):
        self.assertEqual(self.post('/api/missions/2046/assign', {'auto': True})[0], 200)
        first = next(item for item in server.response_payload()['missions']['items'] if item['id'] == 'M-2046')['robot']
        status, _ = self.post('/api/missions/2046/assign', {'auto': True})
        self.assertEqual(status, 409)
        second = next(item for item in server.response_payload()['missions']['items'] if item['id'] == 'M-2046')['robot']
        self.assertEqual(first, second)

    def test_completion_is_idempotent_in_its_failure(self):
        for node in ('A', 'B'):
            self.post('/api/map/nodes', {'id': node, 'kind': 'station', 'name': node, 'x': 10, 'y': 10})
        self.post('/api/map/edges', {'source': 'A', 'target': 'B'})
        created = self.post('/api/missions', {'origin': 'A', 'destination': 'B'})[1]
        mission_id = created['mission']['id'][2:]
        self.post(f'/api/missions/{mission_id}/assign', {'robot': 'R-04'})

        self.assertEqual(self.post(f'/api/missions/{mission_id}/complete', {})[0], 200)
        for _ in range(3):
            self.assertEqual(self.post(f'/api/missions/{mission_id}/complete', {})[0], 409)
        robot = next(item for item in server.response_payload()['robots'] if item['id'] == 'R-04')
        self.assertEqual(robot['status'], 'waiting')
        completes = [e for e in self.get('/api/audit?limit=50')[1]['entries'] if e['action'] == 'mission.complete']
        self.assertEqual(len(completes), 1)


if __name__ == '__main__':
    unittest.main()
