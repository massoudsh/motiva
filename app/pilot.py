"""Persisted mission attempts and operator-facing pilot measurements."""

import json
from datetime import datetime
from math import ceil
from statistics import median
from zoneinfo import ZoneInfo


def initialize(db):
    db.execute("""CREATE TABLE IF NOT EXISTS mission_attempts (
        id INTEGER PRIMARY KEY, mission_id INTEGER NOT NULL, robot_id TEXT NOT NULL,
        assigned_at REAL NOT NULL, first_sample INTEGER NOT NULL,
        review_at REAL, review_sample INTEGER, finished_at REAL, last_sample INTEGER, outcome TEXT,
        route_status TEXT, zones TEXT NOT NULL DEFAULT '[]')""")
    db.execute("CREATE INDEX IF NOT EXISTS attempts_mission ON mission_attempts(mission_id, id)")
    db.execute("CREATE INDEX IF NOT EXISTS telemetry_robot_id ON telemetry_history(robot_id, id)")
    db.execute("""CREATE TABLE IF NOT EXISTS charger_admissions (
        id INTEGER PRIMARY KEY, admitted_at REAL NOT NULL, wait_seconds REAL NOT NULL)""")
    db.execute("""CREATE TABLE IF NOT EXISTS route_blocks (
        id INTEGER PRIMARY KEY, mission_id INTEGER NOT NULL, at REAL NOT NULL, zones TEXT NOT NULL)""")
    db.execute("""CREATE TABLE IF NOT EXISTS wms_requests (
        external_id TEXT PRIMARY KEY, mission_id INTEGER NOT NULL UNIQUE,
        origin TEXT NOT NULL, destination TEXT NOT NULL)""")
    db.execute("""CREATE TABLE IF NOT EXISTS wms_outbox (
        id INTEGER PRIMARY KEY AUTOINCREMENT, external_id TEXT NOT NULL,
        mission_id INTEGER NOT NULL, outcome TEXT NOT NULL, recorded_at REAL NOT NULL,
        acknowledged_at REAL, UNIQUE(mission_id, outcome))""")

    db.execute("""CREATE TABLE IF NOT EXISTS vda_orders (
        mission_id INTEGER PRIMARY KEY, robot_id TEXT NOT NULL, order_id TEXT NOT NULL UNIQUE,
        path TEXT NOT NULL, accepted INTEGER NOT NULL DEFAULT 0, started INTEGER NOT NULL DEFAULT 0)""")
    db.execute("""CREATE TABLE IF NOT EXISTS vda_messages (
        robot_id TEXT NOT NULL, stream TEXT NOT NULL, timestamp TEXT NOT NULL, header_id INTEGER NOT NULL,
        PRIMARY KEY(robot_id, stream))""")
    db.execute("""CREATE TABLE IF NOT EXISTS wms_receipts (
        event_id TEXT PRIMARY KEY, external_id TEXT NOT NULL)""")


def sample_watermark(db):
    return db.execute("SELECT COALESCE(MAX(id), 0) FROM telemetry_history").fetchone()[0]


def notify_wms(db, mission_id, outcome, now):
    db.execute("""INSERT OR IGNORE INTO wms_outbox(external_id, mission_id, outcome, recorded_at)
        SELECT external_id, mission_id, ?, ? FROM wms_requests WHERE mission_id = ?""", (outcome, now, mission_id))


def finish(db, mission_id, outcome, now):
    db.execute("""UPDATE mission_attempts SET finished_at = ?, last_sample = ?, outcome = ?
        WHERE mission_id = ? AND finished_at IS NULL""", (now, sample_watermark(db), outcome, mission_id))
    if outcome != 'retry':
        notify_wms(db, mission_id, outcome, now)


def timeline(db, mission_id):
    events = [dict(row) for row in db.execute("""SELECT actor, action, detail, recorded_at
        FROM audit_log WHERE subject = ? ORDER BY id DESC LIMIT 200""", (f'M-{mission_id}',))][::-1]
    attempts = []
    for row in db.execute("SELECT * FROM mission_attempts WHERE mission_id = ? ORDER BY id DESC LIMIT 20", (mission_id,)):
        attempt = dict(row)
        attempt['zones'] = json.loads(row['zones'])
        samples = db.execute("""SELECT id, recorded_at, status, battery, x, y FROM telemetry_history
            WHERE robot_id = ? AND id > ? AND id <= ? ORDER BY id DESC LIMIT 201""", (
                row['robot_id'], row['first_sample'], row['last_sample'] if row['last_sample'] is not None else sample_watermark(db),
            )).fetchall()
        attempt['samples_truncated'] = len(samples) > 200
        attempt['samples'] = [dict(sample) for sample in samples[:200]][::-1]
        attempts.append(attempt)
    return {'events': events, 'attempts': attempts[::-1]}


def summarize(db, since, timezone):
    zone = ZoneInfo(timezone)
    shifts = {}

    def bucket(timestamp):
        local = datetime.fromtimestamp(timestamp, zone)
        key = f'{local.date()} {local.hour // 8 * 8:02d}:00'
        return shifts.setdefault(key, {'moves': [], 'cycle': [], 'charger_wait': [], 'blocked': {}})

    for row in db.execute("""SELECT mission_id, assigned_at, finished_at FROM mission_attempts
            WHERE outcome = 'completed' AND finished_at >= ?""", (since,)):
        shift = bucket(row['finished_at'])
        shift['moves'].append(f"M-{row['mission_id']}")
        shift['cycle'].append(max(0, row['finished_at'] - row['assigned_at']))
    for row in db.execute('SELECT * FROM charger_admissions WHERE admitted_at >= ?', (since,)):
        bucket(row['admitted_at'])['charger_wait'].append(row['wait_seconds'])
    for row in db.execute('SELECT b.*, (SELECT MIN(assigned_at) FROM mission_attempts a WHERE a.mission_id = b.mission_id AND a.assigned_at >= b.at) AS assigned_at FROM route_blocks b WHERE b.at >= ?', (since,)):
        counts = bucket(row['at'])['blocked']
        for node in json.loads(row['zones']):
            hits = counts.setdefault(node, {'count': 0, 'missions': set(), 'closed_windows': {}})
            hits['count'] += 1
            hits['missions'].add(f"M-{row['mission_id']}")
            end = row['assigned_at']
            if end is not None:
                key = (row['mission_id'], end)
                hits['closed_windows'][key] = min(row['at'], hits['closed_windows'].get(key, row['at']))
    result = []
    for key, data in sorted(shifts.items(), reverse=True):
        cycle = sorted(data['cycle'])
        wait = data['charger_wait']
        result.append({'local_shift_start': key, 'completed_moves': len(cycle),
                       'mission_ids': sorted(data['moves']),
                       'median_cycle_seconds': round(median(cycle), 1) if cycle else None,
                       'p95_cycle_seconds': round(cycle[ceil(len(cycle) * .95) - 1], 1) if cycle else None,
                       'median_charger_wait_seconds': round(median(wait), 1) if wait else None,
                       'charger_admissions': len(wait),
                       'route_blocks': [{'node': node, 'count': hits['count'], 'mission_ids': sorted(hits['missions']),
                                         'observed_delay_seconds': round(sum(end - start for (_, end), start in hits['closed_windows'].items()), 1)}
                                        for node, hits in sorted(data['blocked'].items(), key=lambda item: (-item[1]['count'], item[0]))]})
    return result
