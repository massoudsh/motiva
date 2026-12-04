"""Deterministic shift exercises. No database, robot transport or wall clock."""

from charging import CHARGE_THRESHOLD, CRITICAL_BATTERY, serve_queue
from dispatch import rank_robots
from navigation import shortest_path
from pilot import charge_comparison
from queueing import order_missions

NODES = {"A": (65, 144), "B": (240, 144), "C": (415, 144), "D": (65, 54), "E": (240, 54), "F": (415, 54)}
EDGES = (("A", "B"), ("B", "C"), ("A", "D"), ("D", "E"), ("E", "F"), ("F", "C"))
SITES = {
    "atlas": {"name": "انبار اطلس · تهران", "closure_minutes": 8, "deadlines": (5, 9, 13),
              "start_time": "08:00", "models": ("Lynx-4", "Kite-2"), "prefix": "AT"},
    "sepehr": {"name": "مرکز سپهر · شیراز", "closure_minutes": 2, "deadlines": (5, 8, 11),
               "start_time": "14:00", "models": ("Mako-3", "Kite-2"), "prefix": "SP"},
}
CHECKPOINTS = (
    (0, "آغاز شیفت", "مسیر اصلی باز است؛ وضعیت پایه را بررسی کنید."),
    (5, "انسداد راهرو B", "یک پالت در راهروی اصلی جا مانده است. انتظار و مسیر جایگزین را مقایسه کنید."),
    (15, "بازگشایی راهرو", "مانع برداشته شده و مسیر اصلی دوباره در دسترس است."),
)
MINUTES_PER_EDGE = 1


def _route_plan(jobs, path, first_start):
    """Drain the snapshot's queue serially over one route."""
    time = first_start
    results = []
    for job in order_missions(jobs):
        time += (len(path) - 1) * MINUTES_PER_EDGE
        due = int(job["deadline"])
        results.append({"id": job["id"], "cargo": job["cargo"], "due_minute": due,
                        "finish_minute": time, "late_minutes": max(0, time - due)})
    return {"path": path, "initial_wait_minutes": first_start, "jobs": results,
            "on_time": sum(row["late_minutes"] == 0 for row in results),
            "total_late_minutes": sum(row["late_minutes"] for row in results),
            "last_finish_minute": time}


def snapshot(site_id: str, step: int, bays: int) -> dict:
    site = SITES[site_id]
    minute, title, detail = CHECKPOINTS[step]
    closure = site["closure_minutes"] if step == 1 else 0
    blocked = ["B"] if closure else []
    prefix = site["prefix"]
    robots = [
        {"id": f"{prefix}-01", "model": site["models"][0], "battery": (78, 65, 58)[step], "status": "waiting", "active_missions": 0},
        {"id": f"{prefix}-02", "model": site["models"][1], "battery": (24, 23, 71)[step], "status": "waiting", "active_missions": 0},
        {"id": f"{prefix}-03", "model": site["models"][0], "battery": (29, 5, 19)[step], "status": "waiting", "active_missions": 0},
        {"id": f"{prefix}-04", "model": site["models"][1], "battery": 90, "status": "offline" if step == 1 else "moving", "active_missions": 1},
    ]
    robots.extend({"id": f"{prefix}-0{i}", "model": site["models"][1], "battery": battery,
                   "status": "waiting", "active_missions": 0} for i, battery in ((5, 42), (6, 39)))
    queued_at = (0, 0, 5, 0, 0, 0)
    charge = serve_queue([
        {"robot_id": robot["id"], "battery": robot["battery"], "requested_at": queued_at[i] * 60,
         "critical": robot["battery"] <= CRITICAL_BATTERY}
        for i, robot in enumerate(robots)
        if robot["status"] == "waiting" and robot["battery"] <= CHARGE_THRESHOLD
    ], bays, now=minute * 60)
    jobs = [{"id": f"{prefix}-M{i + 1}", "priority": priorities, "deadline": f"{due:02d}", "cargo": cargo}
            for i, (priorities, due, cargo) in enumerate(zip(
                ("urgent", "high", "normal"), site["deadlines"], ("سفارش فوری", "قطعات خط تولید", "بسته‌بندی")
            ))]
    return {
        "mode": "synthetic", "site": site_id, "sites": {key: item["name"] for key, item in SITES.items()},
        "shift_start": site["start_time"], "step": step,
        "timeline": [{"minute": offset, "title": label} for offset, label, _ in CHECKPOINTS],
        "checkpoint": {"minute": minute, "title": title, "detail": detail},
        "map": {"nodes": NODES, "edges": EDGES, "blocked": blocked}, "reopen_in_minutes": closure,
        "plans": {"wait": _route_plan(jobs, shortest_path(EDGES, "A", "C"), closure),
                  "detour": _route_plan(jobs, shortest_path(EDGES, "A", "C", blocked), 0)},
        "robots": robots, "dispatch": rank_robots(robots), "charge": charge,
        "charge_comparison": charge_comparison(robots, bays, 1, now=minute * 60),
        "assumptions": {"minutes_per_edge": MINUTES_PER_EDGE, "parallel_missions": 1,
                        "critical_battery_percent": CRITICAL_BATTERY, "charge_threshold_percent": CHARGE_THRESHOLD},
    }
