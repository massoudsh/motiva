import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import order_lab
import pilot
import server
import shift_lab


class PilotRulesTests(unittest.TestCase):
    def test_order_terminal_states_and_unrelated_acks(self):
        for adapter in order_lab.ADAPTERS:
            for case, expected in [('accept', 'accepted'), ('reject', 'rejected'),
                                   ('silent', 'timed_out'), ('mismatch', 'timed_out')]:
                with self.subTest(adapter=adapter, case=case):
                    result = order_lab.rehearse(adapter, case)
                    self.assertEqual(result['status'], expected)
                    self.assertEqual(result['events'][0]['status'], 'sent')
                    if case == 'mismatch':
                        self.assertIn('ignored_state', [event['status'] for event in result['events']])

    def test_route_preview_names_only_relevant_unexpired_leases(self):
        edges = [('A', 'B'), ('B', 'C'), ('A', 'D'), ('D', 'C')]
        mission = {'origin': 'A', 'destination': 'C', 'robot': 'self'}
        lease = {'node_id': 'B', 'robot_id': 'other', 'held_until': 20}
        p = pilot.route_preview(edges, set('ABCD'), set(), [lease], mission, 10)
        self.assertEqual(p['status'], 'detour_available')
        self.assertEqual(p['alternative'], ['A', 'D', 'C'])
        self.assertEqual(p['blockers'], [lease])
        self.assertEqual(pilot.route_preview(edges[:2], set('ABC'), set(), [lease], mission, 10)['status'], 'waiting_on_lease')
        self.assertEqual(pilot.route_preview(edges, set('ABCD'), set(), [lease], mission, 20)['status'], 'clear')
        self.assertEqual(pilot.route_preview(edges, set('ABCD'), set(), [{**lease, 'robot_id': 'self'}], mission, 10)['status'], 'clear')

    def test_risk_and_handover_use_timed_deadlines(self):
        due = '1970-01-02T00:00:00+00:00'
        self.assertEqual(pilot.deadline_risk(due, 86400)['level'], 'overdue')
        self.assertEqual(pilot.deadline_risk(due, 86400 - 900)['level'], 'at_risk')
        self.assertEqual(pilot.deadline_risk(due, 80000, offline=True)['reasons'], ['robot_offline'])
        self.assertEqual(pilot.deadline_risk('1970-01-02', 80000)['level'], 'unknown')
        shifts = pilot.handover([{'deadline': due, 'completed_at': 86400},
                                 {'deadline': due, 'completed_at': 86401},
                                 {'deadline': None, 'completed_at': 86401}], 86402)
        self.assertIsNone(shifts[0]['on_time_percent'])
        self.assertEqual(shifts[1]['on_time_percent'], 50)
        self.assertEqual(shifts[1]['completed'], 3)

    def test_top_up_yields_to_low_battery_and_preserves_reserve(self):
        snap = shift_lab.snapshot('atlas', 1, 4)
        comparison = snap['charge_comparison']
        self.assertEqual(comparison['threshold_admit'], snap['charge']['admit'])
        self.assertTrue(comparison['top_up'])
        self.assertGreaterEqual(comparison['ready_after'], comparison['reserve'])
        high_demand = pilot.charge_comparison(snap['robots'], 4, 5)
        self.assertFalse(high_demand['top_up'])
        self.assertEqual(high_demand['ready_after'], high_demand['ready_before'])


class PilotIntegrationTests(unittest.TestCase):
    def test_incident_workflow_and_pilot_http(self):
        with tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parent) as tmp:
            with patch.object(server, 'DB_PATH', Path(tmp) / 'fleet.sqlite3'):
                server.initialize_db()
                now = time.time()
                with server.connection() as db:
                    db.execute("UPDATE robots SET heartbeat_at=? WHERE id='R-12'", (now - 1000,))
                    db.execute("INSERT INTO telemetry_history(robot_id,status,battery,x,y) VALUES ('R-12','moving',87,19,20)")
                    self.assertEqual(pilot.detect_incidents(db, now, server.robot_payload), 1)
                    self.assertEqual(pilot.detect_incidents(db, now, server.robot_payload), 0)
                with server.OperationsServer(('127.0.0.1', 0), server.Handler) as httpd:
                    thread = threading.Thread(target=httpd.serve_forever, kwargs={'poll_interval': 0.02})
                    thread.start()
                    base = f'http://127.0.0.1:{httpd.server_port}'

                    def call(path, body=None):
                        req = Request(base + path, data=json.dumps(body).encode() if body is not None else None,
                                      headers={'Content-Type': 'application/json'})
                        with urlopen(req, timeout=3) as response:
                            return json.load(response)

                    try:
                        with urlopen(base + '/pilot', timeout=3) as page:
                            self.assertIn(b'id="orderForm"', page.read())
                        snapshot = call('/api/pilot')
                        incident = snapshot['incidents'][0]
                        self.assertEqual(incident['robot_id'], 'R-12')
                        self.assertEqual(incident['evidence']['telemetry'][0]['battery'], 87)
                        self.assertEqual(snapshot['handover']['open_incidents'], 1)
                        for action, detail in [('acknowledge', None), ('assign', 'Shift lead'), ('resolve', 'Robot recovered')]:
                            self.assertTrue(call('/api/pilot/incidents', {'id':incident['id'], 'action':action, 'detail':detail})['updated'])
                        with self.assertRaises(HTTPError) as rejected:
                            call('/api/pilot/incidents', {'id':incident['id'], 'action':'resolve', 'detail':'repeat'})
                        with rejected.exception as error:
                            self.assertEqual(error.code, 409)
                        self.assertEqual(call('/api/pilot/order-lab', {'adapter':'kite', 'case':'mismatch'})['status'], 'timed_out')
                        resolved = call('/api/pilot')['incidents'][0]
                        self.assertEqual(resolved['state'], 'resolved')
                        self.assertEqual(resolved['assignee'], 'Shift lead')
                        self.assertEqual(len(resolved['events']), 4)
                    finally:
                        httpd.shutdown()
                        thread.join(timeout=3)
                with server.connection() as db:
                    self.assertEqual(pilot.detect_incidents(db, now + 100, server.robot_payload), 0)
                    db.execute("UPDATE robots SET heartbeat_at=? WHERE id='R-12'", (now + 5,))
                    self.assertEqual(pilot.detect_incidents(db, now + 100, server.robot_payload), 1)
                    self.assertEqual(db.execute('SELECT count(*) FROM node_reservations').fetchone()[0], 0)
                    self.assertEqual(db.execute('SELECT count(*) FROM charger_occupancies').fetchone()[0], 0)
