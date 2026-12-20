"""Deterministic equipment-flow rehearsal; no equipment transport or storage."""

from collections import defaultdict
from dataclasses import dataclass


EQUIPMENT = {"door": "درب خودکار", "lift": "بالابر بار", "belt": "نوار نقاله"}
SCENARIOS = {
    "normal": ("جریان عادی", None, 0, 0),
    "lift-outage": ("توقف بالابر", "lift", 4, 12),
    "belt-outage": ("توقف نوار نقاله", "belt", 5, 13),
}
POLICIES = ("fifo", "deadline")


@dataclass(frozen=True)
class Job:
    id: str
    name: str
    release: int
    due: int
    steps: tuple[tuple[str, int], ...]


JOBS = (
    Job("F-01", "بسته‌بندی ذخیره", 0, 27, (("door", 2), ("lift", 4), ("belt", 3))),
    Job("F-02", "پالت انبار میانی", 0, 30, (("door", 2), ("lift", 4), ("belt", 3))),
    Job("F-03", "قطعهٔ فوری خط تولید", 2, 20, (("door", 2), ("lift", 3), ("belt", 2))),
    Job("F-04", "بستهٔ خروجی", 3, 13, (("door", 2), ("belt", 2))),
    Job("F-05", "مواد اولیه طبقهٔ دوم", 5, 26, (("door", 2), ("lift", 3))),
    Job("F-06", "بار برگشتی", 7, 29, (("belt", 3), ("door", 2))),
)


def _intersects(start, end, other_start, other_end):
    return start < other_end and other_start < end


def _run(policy, outage, capacity):
    ready = {job.id: job.release for job in JOBS}
    steps = defaultdict(list)
    busy_until = {key: [0] * capacity[key] for key in EQUIPMENT}
    deferrals = {key: 0 for key in EQUIPMENT}
    unavailable, from_minute, to_minute = outage
    # Even fully serial service plus all releases and maintenance fits this bound.
    bound = max(job.release for job in JOBS) + to_minute + sum(d for j in JOBS for _, d in j.steps)
    for minute in range(bound + 1):
        for equipment, slots in busy_until.items():
            waiting = [job for job in JOBS if ready[job.id] <= minute
                       and len(steps[job.id]) < len(job.steps)
                       and job.steps[len(steps[job.id])][0] == equipment]
            waiting.sort(key=lambda j: (j.due if policy == "deadline" else 0, ready[j.id], j.id))
            if equipment == unavailable and from_minute <= minute < to_minute:
                continue
            for slot, free_at in enumerate(slots):
                if free_at > minute or not waiting:
                    continue
                job = waiting[0]
                _, duration = job.steps[len(steps[job.id])]
                end = minute + duration
                if equipment == unavailable and _intersects(minute, end, from_minute, to_minute):
                    # Preserve the selected queue order; count only the blocked start minute once.
                    deferrals[equipment] += 1
                    break
                waiting.pop(0)
                arrived = ready[job.id]
                outage_wait = (max(0, min(minute, to_minute) - max(arrived, from_minute))
                               if equipment == unavailable else 0)
                steps[job.id].append({"equipment": equipment, "slot": slot + 1, "arrived": arrived,
                                      "start": minute, "end": end, "unavailable_wait": outage_wait})
                ready[job.id] = slots[slot] = end
        if all(len(steps[job.id]) == len(job.steps) for job in JOBS):
            break
    else:
        raise RuntimeError("rehearsal exceeded its scheduling bound")

    jobs = [{"id": job.id, "name": job.name, "release": job.release, "due": job.due,
             "finish": ready[job.id], "late": max(0, ready[job.id] - job.due), "steps": steps[job.id]}
            for job in JOBS]
    metrics = []
    for equipment in EQUIPMENT:
        uses = [step for job in jobs for step in job["steps"] if step["equipment"] == equipment]
        metrics.append({"equipment": equipment, "visits": len(uses),
                        "wait": sum(step["start"] - step["arrived"] for step in uses),
                        "unavailable_wait": sum(step["unavailable_wait"] for step in uses),
                        "deferred_start_minutes": deferrals[equipment]})
    hotspot = max(metrics, key=lambda row: row["wait"])
    return {"jobs": jobs, "equipment_metrics": metrics,
            "bottleneck": hotspot["equipment"] if hotspot["wait"] else None,
            "on_time": sum(job["late"] == 0 for job in jobs),
            "total_late": sum(job["late"] for job in jobs),
            "last_finish": max(ready.values())}


def snapshot(scenario="lift-outage", lift_slots=1):
    name, equipment, start, end = SCENARIOS[scenario]
    capacity = {key: lift_slots if key == "lift" else 1 for key in EQUIPMENT}
    plans = {policy: _run(policy, (equipment, start, end), capacity) for policy in POLICIES}
    alternative_slots = 3 - lift_slots
    alternative = {policy: _run(policy, (equipment, start, end), {**capacity, "lift": alternative_slots})
                   for policy in POLICIES}
    return {"synthetic": True, "scenario": scenario, "name": name,
            "equipment": EQUIPMENT.copy(), "capacity": capacity,
            "outage": {"equipment": equipment, "start": start, "end": end} if equipment else None,
            "plans": plans, "alternative_capacity": {"lift_slots": alternative_slots, "scores": {
                policy: {key: plan[key] for key in ("on_time", "total_late", "last_finish", "bottleneck")}
                for policy, plan in alternative.items()}}}
