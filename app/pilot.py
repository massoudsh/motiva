"""Pilot decision support. Only incident workflow writes to the operations store."""

import json
from datetime import datetime, timezone

import charging
from navigation import shortest_path
from traffic import active_reservations, plan_route


def initialize(db):
    db.execute("""CREATE TABLE IF NOT EXISTS incidents (
        id INTEGER PRIMARY KEY, mission_id INTEGER NOT NULL, robot_id TEXT NOT NULL,
        state TEXT NOT NULL DEFAULT 'open', assignee TEXT, detected_at REAL NOT NULL,
        updated_at REAL NOT NULL, resolved_at REAL, evidence TEXT NOT NULL)""")
    db.execute("""CREATE UNIQUE INDEX IF NOT EXISTS incident_active ON incidents(mission_id, robot_id)
                  WHERE resolved_at IS NULL""")
    db.execute("""CREATE TABLE IF NOT EXISTS incident_events (
        id INTEGER PRIMARY KEY, incident_id INTEGER NOT NULL, action TEXT NOT NULL,
        detail TEXT, occurred_at REAL NOT NULL)""")


def detect_incidents(db, now, robot_payload):
    """Record one incident per running mission/robot outage; never close it silently."""
    rows = db.execute("""SELECT m.id AS mission_id, m.origin, m.destination, r.* FROM missions m
                         JOIN robots r ON r.id=m.robot WHERE m.status='running'""").fetchall()
    count = 0
    for row in rows:
        robot = robot_payload(row, now)
        if robot['status'] != 'offline':
            continue
        last = db.execute("""SELECT detected_at, resolved_at FROM incidents WHERE mission_id=? AND robot_id=?
                             ORDER BY id DESC LIMIT 1""", (row['mission_id'], robot['id'])).fetchone()
        if last and (last['resolved_at'] is None or robot['heartbeat_at'] is None
                     or robot['heartbeat_at'] <= last['detected_at'] or robot['reported_status'] == 'offline'
                     and robot['heartbeat_at'] <= last['resolved_at']):
            continue
        samples = db.execute("""SELECT recorded_at, status, battery, x, y FROM telemetry_history
                              WHERE robot_id=? ORDER BY id DESC LIMIT 12""", (robot['id'],)).fetchall()
        audit = db.execute("""SELECT recorded_at, actor, action, detail FROM audit_log
                            WHERE subject=? ORDER BY id DESC LIMIT 12""", (f"M-{row['mission_id']}",)).fetchall()
        evidence = {'robot': robot, 'origin': row['origin'], 'destination': row['destination'],
                    'telemetry': [dict(sample) for sample in samples], 'mission_events': [dict(event) for event in audit]}
        incident_id = db.execute("""INSERT INTO incidents(mission_id,robot_id,detected_at,updated_at,evidence)
                                  VALUES (?,?,?,?,?)""", (row['mission_id'], robot['id'], now, now, json.dumps(evidence))).lastrowid
        db.execute("INSERT INTO incident_events(incident_id,action,occurred_at) VALUES (?,'detected',?)", (incident_id, now))
        count += 1
    return count


def incidents(db):
    rows = db.execute("""SELECT * FROM incidents ORDER BY (resolved_at IS NULL) DESC, id DESC LIMIT 50""").fetchall()
    result = []
    for row in rows:
        item = dict(row)
        item['evidence'] = json.loads(item['evidence'])
        item['events'] = [dict(event) for event in db.execute(
            "SELECT action,detail,occurred_at FROM incident_events WHERE incident_id=? ORDER BY id", (item['id'],))]
        result.append(item)
    return result


def change_incident(db, incident_id, action, detail, now):
    row = db.execute('SELECT state, assignee FROM incidents WHERE id=?', (incident_id,)).fetchone()
    if row is None:
        return 404
    if row['state'] == 'resolved' or (action == 'acknowledge' and row['state'] != 'open'):
        return 409
    state = {'acknowledge': 'acknowledged', 'resolve': 'resolved', 'assign': row['state']}[action]
    db.execute('UPDATE incidents SET state=?, assignee=?, updated_at=?, resolved_at=? WHERE id=?',
               (state, detail if action == 'assign' else row['assignee'], now,
                now if action == 'resolve' else None, incident_id))
    db.execute('INSERT INTO incident_events(incident_id,action,detail,occurred_at) VALUES (?,?,?,?)',
               (incident_id, action, detail, now))
    return 200


def route_preview(edges, nodes, obstacles, reservations, mission, now):
    start, goal = mission['origin'], mission['destination']
    if start not in nodes or goal not in nodes:
        return {'status': 'unmapped', 'baseline': [], 'alternative': [], 'blockers': []}
    baseline = shortest_path(edges, start, goal, obstacles)
    held = active_reservations(reservations, now)
    result = plan_route(edges, start, goal, blocked=obstacles, reservations=held, robot_id=mission['robot'], now=now)
    blockers = [entry for entry in held if entry['node_id'] in baseline[1:-1] and entry['robot_id'] != mission['robot']]
    status = ('no_route' if not baseline else 'clear' if not blockers else
              'detour_available' if result['path'] else 'waiting_on_lease')
    return {'status': status, 'baseline': baseline, 'alternative': result['path'] if blockers else [], 'blockers': blockers}


def parse_deadline(value):
    if not value:
        return None
    try:
        result = datetime.fromisoformat(value)
        return result.timestamp() if result.utcoffset() is not None else None
    except (ValueError, OverflowError, OSError):
        return None


def deadline_risk(deadline, now, *, offline=False, blocked=False):
    due = parse_deadline(deadline)
    if due is None:
        return {'level': 'unknown', 'reasons': ['no_timed_deadline'], 'margin_minutes': None}
    margin = (due - now) / 60
    reasons = (['robot_offline'] if offline else []) + (['route_blocked'] if blocked else [])
    if margin <= 0:
        level = 'overdue'
        reasons.insert(0, 'deadline_passed')
    elif reasons or margin <= 15:
        level = 'at_risk'
        if margin <= 15:
            reasons.append('deadline_within_15_minutes')
    else:
        level = 'no_warning'
    return {'level': level, 'reasons': reasons, 'margin_minutes': round(margin, 1)}


def handover(completions, now):
    start = int(now // 28800) * 28800
    groups = []
    for boundary in (start - 28800, start):
        rows = [row for row in completions if boundary <= row['completed_at'] < boundary + 28800]
        eligible = [(row['completed_at'], parse_deadline(row['deadline'])) for row in rows]
        eligible = [(completed, due) for completed, due in eligible if due is not None]
        on_time = sum(completed <= due for completed, due in eligible)
        groups.append({'start_utc': datetime.fromtimestamp(boundary, timezone.utc).isoformat(),
                       'completed': len(rows), 'with_deadline': len(eligible), 'on_time': on_time,
                       'on_time_percent': round(100 * on_time / len(eligible)) if eligible else None})
    return groups


TOP_UP_TARGET = 65


def charge_comparison(robots, free_bays, urgent_jobs, queue=(), now=0):
    """Compare current threshold with voluntary top-ups; never alter a lease."""
    idle = [r for r in robots if r['status'] == 'waiting' and not r['active_missions']
            and not r.get('field_violation') and r.get('e_stop', 'NONE') == 'NONE']
    queued_at = {entry['robot_id']: entry['requested_at'] for entry in queue}
    mandatory = [charging.queue_entry(r['id'], battery=r['battery'], requested_at=queued_at.get(r['id'], now),
                                      critical=r['battery'] <= charging.CRITICAL_BATTERY)
                 for r in idle if r['battery'] <= charging.CHARGE_THRESHOLD]
    threshold = charging.serve_queue(mandatory, free_bays, now=now)['admit']
    available = [r for r in idle if r['battery'] > charging.CHARGE_THRESHOLD]
    reserve = max(1, urgent_jobs)
    optional_slots = min(max(0, free_bays - len(threshold)), max(0, len(available) - reserve))
    optional = sorted((r for r in available if r['battery'] < TOP_UP_TARGET), key=lambda r: (r['battery'], r['id']))
    top_up = [r['id'] for r in optional[:optional_slots]]
    return {'threshold_admit': threshold, 'top_up': top_up, 'ready_before': len(available),
            'ready_after': len(available) - len(top_up), 'reserve': reserve, 'urgent_jobs': urgent_jobs,
            'free_bays': free_bays, 'top_up_target': TOP_UP_TARGET}
