import http.client
import json
import time
from unittest.mock import patch

from integration import signature
import server
from test_server import OperationsFixture
import vda_sim


class PilotTests(OperationsFixture):
    def telemetry(self, robot='R-04', status='waiting'):
        return self.post('/api/telemetry', {'id': robot, 'status': status, 'battery': 90, 'position': {'x': 11, 'y': 12}})

    def expire(self):
        with server.connection() as db:
            db.execute("UPDATE robots SET heartbeat_at = ? WHERE id = 'R-04'", (time.time() - 300,))

    def map_route(self):
        for name, x in [('A', 10), ('B', 20), ('C', 30)]:
            self.assertEqual(self.post('/api/map/nodes', {'id': name, 'kind': 'station', 'name': name, 'x': x, 'y': 10})[0], 201)
        for a, b in [('A', 'B'), ('B', 'C')]:
            self.assertEqual(self.post('/api/map/edges', {'source': a, 'target': b})[0], 201)

    def signed(self, path, payload, authenticated=True):
        body = json.dumps(payload).encode()
        client = http.client.HTTPConnection(*self.http.server_address, timeout=5)
        try:
            headers = {'Content-Type': 'application/json'}
            if authenticated:
                headers['X-Motiva-Signature'] = signature(body, 'fixture-only-value')
            client.request('POST', path, body, headers)
            response = client.getresponse()
            return response.status, json.loads(response.read())
        finally:
            client.close()

    def test_disconnect_before_reconnect_is_sticky_and_never_automatically_reassigns(self):
        self.assertEqual(self.post('/api/missions/2046/assign', {'robot': 'R-12'})[1]['error'], 'robot_charging')
        self.assertEqual(self.post('/api/missions/2046/assign', {'robot': 'R-04'})[0], 200)
        self.expire()
        self.telemetry()
        self.assertEqual(self.get('/api/missions/2046/timeline')[1]['mission']['status'], 'needs_review')
        self.assertEqual(self.post('/api/missions/2046/complete', {})[1]['error'], 'mission_needs_review')
        self.assertEqual(self.post('/api/missions/2046/assign', {'robot': 'R-07'})[0], 409)
        result = self.post('/api/missions/2046/resolve', {'outcome': 'retry', 'note': 'Confirmed cargo never moved'})
        self.assertEqual(result[1]['mission']['status'], 'waiting')
        self.assertEqual(self.post('/api/missions/2046/assign', {'robot': 'R-04'})[0], 200)
        data = self.get('/api/missions/2046/timeline')[1]
        self.assertEqual(data['attempts'][0]['outcome'], 'retry')
        self.assertEqual(len(data['attempts'][0]['samples']), 1)
        self.assertEqual(data['attempts'][1]['samples'], [])

    def test_review_requires_new_idle_state_and_failed_mission_cannot_restart(self):
        self.post('/api/missions/2046/assign', {'robot': 'R-04'})
        self.expire()
        fail = {'outcome': 'failed', 'note': 'Operator verified unsuccessful drop-off'}
        self.assertEqual(self.post('/api/missions/2046/resolve', fail)[0], 409)
        self.telemetry(status='moving')
        self.assertEqual(self.post('/api/missions/2046/resolve', fail)[0], 409)
        self.telemetry()
        self.assertEqual(self.post('/api/missions/2046/resolve', fail)[1]['mission']['status'], 'failed')
        self.assertEqual(self.post('/api/missions/2046/assign', {'robot': 'R-04'})[0], 409)

    def test_wms_external_id_and_durable_delivery(self):
        with patch.dict(server.os.environ, {'MOTIVA_WEBHOOK_SECRET': 'fixture-only-value'}):
            event = {'id': 'e1', 'type': 'transport_request.created', 'version': 1, 'occurred_at': 'now',
                     'data': {'request_id': 't1', 'origin': 'A', 'destination': 'B'}}
            path = '/api/integrations/events'
            _, first = self.signed(path, event)
            event['id'] = 'e2'
            _, second = self.signed(path, event)
            self.assertEqual(first['mission_id'], second['mission_id'])
            event['data']['destination'] = 'C'
            self.assertEqual(self.signed(path, event)[0], 409)
            root = f"/api/missions/{first['mission_id'][2:]}"
            self.assertEqual(self.post(root + '/assign', {'robot': 'R-04'})[0], 200)
            self.assertEqual(self.post(root + '/complete', {})[0], 200)
            poll = '/api/integrations/wms/poll'
            self.assertEqual(self.signed(poll, {'operation': 'poll'}, authenticated=False)[0], 401)
            events = self.signed(poll, {'operation': 'poll'})[1]['events']
            self.assertEqual([(e['external_id'], e['outcome']) for e in events], [('t1', 'completed')])
            server.initialize_db()
            self.assertEqual(self.signed(poll, {'operation': 'poll'})[1]['events'], events)
            ack = {'operation': 'ack', 'event_id': events[0]['id']}
            self.assertEqual(self.signed('/api/integrations/wms/ack', ack)[0], 200)
            self.assertEqual(self.signed('/api/integrations/wms/ack', ack)[0], 200)
            self.assertEqual(self.signed(poll, {'operation': 'poll'})[1]['events'], [])

    def test_shift_metrics_trace_blocks_and_completions(self):
        self.map_route()
        _, created = self.post('/api/missions', {'origin': 'A', 'destination': 'C'})
        mission = created['mission']['id']
        path = f'/api/missions/{mission[2:]}'
        self.post('/api/map/rules', {'node_id': 'B', 'restricted': True})
        self.assertEqual(self.post(path + '/assign', {'robot': 'R-04'})[0], 409)
        self.post('/api/map/rules', {'node_id': 'B', 'restricted': False})
        self.assertEqual(self.post(path + '/assign', {'robot': 'R-04'})[0], 200)
        with server.connection() as db:
            db.execute('UPDATE mission_attempts SET assigned_at = assigned_at - 15')
            db.execute('UPDATE route_blocks SET at = at - 25')
        self.post(path + '/complete', {})
        shift = self.get('/api/analytics/shifts?timezone=UTC')[1]['shifts'][0]
        self.assertEqual(shift['mission_ids'], [mission])
        self.assertGreaterEqual(shift['p95_cycle_seconds'], 15)
        self.assertEqual(shift['route_blocks'][0]['node'], 'B')
        self.assertGreaterEqual(shift['route_blocks'][0]['observed_delay_seconds'], 10)
        self.assertEqual(self.get('/api/analytics/shifts?days=90')[0], 422)

    def test_vda_bridge_drives_simulated_order_and_deduplicates_state(self):
        with patch.object(server, 'SIM_ROBOTS', {'R-04'}), patch.object(server, 'HOST', '127.0.0.1'):
            self.map_route()
            _, created = self.post('/api/missions', {'origin': 'A', 'destination': 'C'})
            mission_path = '/api/missions/' + created['mission']['id'][2:]
            self.assertEqual(self.post(mission_path + '/assign', {'robot': 'R-04'})[0], 200)
            self.assertEqual(self.post(mission_path + '/complete', {})[0], 409)
            sent = []

            class Transport:
                def publish(self, topic, body, **kwargs):
                    sent.append(json.loads(body))

            def request(action, payload):
                status, result = self.post('/api/simulator/vda/' + action, payload)
                self.assertEqual(status, 200)
                return result

            bridge = vda_sim.Bridge(Transport(), 'R-04', request)
            robot = vda_sim.Simulator('R-04')
            bridge.poll()
            bridge.poll()
            self.assertEqual(len(sent), 2)
            self.assertEqual(sent[0]['orderId'], sent[1]['orderId'])
            self.assertEqual([n['sequenceId'] for n in sent[0]['nodes']], [0, 2, 4])
            self.assertEqual([e['sequenceId'] for e in sent[0]['edges']], [1, 3])
            for order in sent:
                robot.receive_order(order)
            for _ in range(3):
                state = robot.state()
                wire = json.dumps(state).encode()
                bridge.receive(bridge.topic + '/state', wire, retained=True)
                bridge.receive(bridge.topic + '/state', wire)
                bridge.receive(bridge.topic + '/state', wire)
            bridge.poll()
            self.assertEqual(len(sent), 2)
            timeline = self.get(mission_path + '/timeline')[1]
            self.assertEqual(timeline['mission']['status'], 'done')
            self.assertEqual(len(timeline['attempts'][0]['samples']), 3)
