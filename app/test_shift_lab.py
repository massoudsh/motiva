import json
import threading
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import urlopen

import server
import shift_lab


class ShiftLabTests(unittest.TestCase):
    def test_long_closure_favors_detour_and_short_closure_favors_wait(self):
        atlas = shift_lab.snapshot('atlas', 1, 1)['plans']
        sepehr = shift_lab.snapshot('sepehr', 1, 1)['plans']
        self.assertEqual((atlas['wait']['on_time'], atlas['detour']['on_time']), (0, 3))
        self.assertEqual((atlas['wait']['total_late_minutes'], atlas['detour']['total_late_minutes']), (9, 0))
        self.assertEqual((sepehr['wait']['on_time'], sepehr['detour']['on_time']), (3, 2))
        self.assertEqual((sepehr['wait']['total_late_minutes'], sepehr['detour']['total_late_minutes']), (0, 1))
        self.assertIn('B', atlas['wait']['path'])
        self.assertNotIn('B', atlas['detour']['path'])

    def test_replay_is_order_independent_and_recovery_clears_the_block(self):
        start = shift_lab.snapshot('atlas', 0, 1)
        incident = shift_lab.snapshot('atlas', 1, 1)
        recovery = shift_lab.snapshot('atlas', 2, 1)
        self.assertEqual(start, shift_lab.snapshot('atlas', 0, 1))
        self.assertEqual(incident['map']['blocked'], ['B'])
        self.assertEqual(recovery['map']['blocked'], [])
        self.assertEqual(recovery['plans']['wait'], recovery['plans']['detour'])
        self.assertEqual(recovery['dispatch']['selected'], 'AT-02')

    def test_charger_capacity_and_dispatch_decisions(self):
        zero, one, two = (shift_lab.snapshot('atlas', 1, bays) for bays in range(3))
        self.assertEqual(zero['charge']['waiting'][0]['escalation_reason'], 'critical')
        self.assertEqual(one['charge']['admit'], ['AT-03'])
        self.assertEqual(one['charge']['waiting'][0]['robot_id'], 'AT-02')
        self.assertEqual(two['charge']['admit'], ['AT-03', 'AT-02'])
        self.assertEqual(two['charge']['waiting'], [])
        self.assertEqual(two['plans'], zero['plans'])
        self.assertEqual(one['dispatch']['selected'], 'AT-01')
        self.assertEqual(next(row for row in one['dispatch']['candidates'] if row['id'] == 'AT-04')['reason'], 'status_offline')

    def test_http_page_and_api_work_without_a_database(self):
        with patch.object(server, 'connection', side_effect=AssertionError('demo must not touch the database')):
            with server.ThreadingHTTPServer(('127.0.0.1', 0), server.Handler) as httpd:
                thread = threading.Thread(target=httpd.serve_forever, kwargs={'poll_interval': 0.02})
                thread.start()
                try:
                    base = f'http://127.0.0.1:{httpd.server_port}'
                    with urlopen(base + '/', timeout=2) as response:
                        self.assertIn(b'href="/shift-lab"', response.read())
                    with urlopen(base + '/shift-lab', timeout=2) as response:
                        self.assertIn(b'id="stepList"', response.read())
                    with urlopen(base + '/api/shift-lab?site=sepehr&step=1&bays=2', timeout=2) as response:
                        self.assertEqual(json.load(response), json.loads(json.dumps(shift_lab.snapshot('sepehr', 1, 2))))
                    for query, error in [('site=bogus', 'unknown_site'), ('step=3', 'invalid_step'),
                                         ('bays=%C2%B2', 'invalid_bays'), ('bays=', 'invalid_bays')]:
                        with self.subTest(query=query), self.assertRaises(HTTPError) as raised:
                            urlopen(base + '/api/shift-lab?' + query, timeout=2)
                        with raised.exception as response:
                            self.assertEqual(response.code, 422)
                            self.assertEqual(json.load(response)['error'], error)
                finally:
                    httpd.shutdown()
                    thread.join()
