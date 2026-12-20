import json
import threading
import unittest
from collections import defaultdict
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import urlopen

import facility_lab
import server


class FacilityLabTests(unittest.TestCase):
    def test_deadline_policy_trades_final_finish_for_on_time_delivery(self):
        plans = facility_lab.snapshot()['plans']
        self.assertEqual((plans['fifo']['on_time'], plans['deadline']['on_time']), (5, 6))
        self.assertEqual((plans['fifo']['total_late'], plans['deadline']['total_late']), (5, 0))
        self.assertLess(plans['fifo']['last_finish'], plans['deadline']['last_finish'])

    def test_more_lift_capacity_can_worsen_lateness_during_belt_outage(self):
        one = facility_lab.snapshot('belt-outage', 1)
        two = facility_lab.snapshot('belt-outage', 2)
        self.assertEqual(one['plans']['fifo']['bottleneck'], 'belt')
        self.assertEqual((one['plans']['fifo']['total_late'], two['plans']['fifo']['total_late']), (14, 17))
        self.assertEqual(one['alternative_capacity']['scores']['fifo']['total_late'], 17)
        self.assertEqual(two['alternative_capacity']['scores']['fifo']['total_late'], 14)

    def test_schedules_respect_capacity_outages_and_precedence(self):
        for scenario in facility_lab.SCENARIOS:
            for capacity in (1, 2):
                snapshot = facility_lab.snapshot(scenario, capacity)
                self.assertEqual(snapshot, facility_lab.snapshot(scenario, capacity))
                for policy, plan in snapshot['plans'].items():
                    with self.subTest(scenario=scenario, capacity=capacity, policy=policy):
                        visits = defaultdict(list)
                        for fixture, job in zip(facility_lab.JOBS, plan['jobs'], strict=True):
                            self.assertEqual(job['id'], fixture.id)
                            self.assertEqual(len(job['steps']), len(fixture.steps))
                            ready = job['release']
                            for step, (equipment, duration) in zip(job['steps'], fixture.steps, strict=True):
                                start, end = step['start'], step['end']
                                self.assertEqual(step['equipment'], equipment)
                                self.assertEqual(end - start, duration)
                                self.assertEqual(step['arrived'], ready)
                                self.assertGreaterEqual(start, ready)
                                self.assertIn(step['slot'], range(1, snapshot['capacity'][equipment] + 1))
                                outage = snapshot['outage']
                                if outage and equipment == outage['equipment']:
                                    self.assertTrue(end <= outage['start'] or start >= outage['end'])
                                self.assertLessEqual(step['unavailable_wait'], start - ready)
                                visits[equipment, step['slot']].append((start, end))
                                ready = end
                            self.assertEqual(job['finish'], ready)
                            self.assertEqual(job['late'], max(0, ready - job['due']))
                        for uses in visits.values():
                            ordered = sorted(uses)
                            self.assertTrue(all(left[1] <= right[0] for left, right in zip(ordered, ordered[1:])))

    def test_http_and_validation_without_operations_db(self):
        with patch.object(server, 'connection', side_effect=AssertionError('demo cannot use operations DB')):
            with server.ThreadingHTTPServer(('127.0.0.1', 0), server.Handler) as httpd:
                thread = threading.Thread(target=httpd.serve_forever, kwargs={'poll_interval': 0.02})
                thread.start()
                base = f'http://127.0.0.1:{httpd.server_port}'
                try:
                    with urlopen(base + '/', timeout=2) as page:
                        self.assertIn(b'href="/facility-lab"', page.read())
                    with urlopen(base + '/facility-lab', timeout=2) as page:
                        self.assertIn(b'id="minute"', page.read())
                    with urlopen(base + '/api/facility-lab?scenario=normal&lift_slots=2', timeout=2) as reply:
                        self.assertEqual(json.load(reply), facility_lab.snapshot('normal', 2))
                    for query in ('scenario=', 'scenario=unknown', 'lift_slots=3', 'lift_slots=1&lift_slots=2',
                                  'scenario=normal&lift_slots=1&extra=yes', 'extra=yes'):
                        with self.subTest(query=query), self.assertRaises(HTTPError) as raised:
                            urlopen(base + '/api/facility-lab?' + query, timeout=2)
                        with raised.exception as response:
                            self.assertEqual(response.code, 422)
                finally:
                    httpd.shutdown()
                    thread.join(timeout=3)
