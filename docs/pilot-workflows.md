# Motiva pilot workflows

This is a trusted-network prototype, not a production robot controller. Operator roles are not authenticated, and audit actors are caller-supplied. Independently validate the site's robot-side safety controls. Fleet speed limits are advisory, and corridor leases expire on their normal schedule even during a disconnect. Neither lease expiry nor loss of heartbeat proves a corridor is clear.

## Mission recovery and incident review

Manual and automatic dispatch share eligibility checks. A charging, offline, busy, or safety-interlocked robot cannot receive another mission. Blocked mapped routes are refused and logged. Free-text routes remain available for the non-actuating prototype; simulator orders require a mapped path.

Lost connectivity is recorded on the next operational API read or incoming robot message, including before an overdue heartbeat is refreshed. **Needs review** preserves the assignment; reconnecting does not retry or resume the mission. After fresh idle telemetry, an operator calls `POST /api/missions/{id}/resolve` with an `outcome` (`completed`, `failed`, or `retry`) and an evidence `note`. Only use `retry` after verifying that the move did not happen and no outstanding command can still execute. Retry is unavailable for managed simulator orders. Older missions without tracked attempts are not retroactively reconstructed.

`GET /api/missions/{id}/timeline` returns up to 200 audit events and the latest 20 tracked attempts, each with up to 200 samples. The dashboard exposes the same data in a read-only dialog, including disconnects and route refusals. This is a timeline, not animated map replay.

## Two-way WMS integration

Send signed `transport_request.created` events to `POST /api/integrations/events`. Use a unique envelope `id` and stable `data.request_id`, with `data.origin` and `data.destination`. The envelope ID is a fallback for older clients. Resends with the same request ID and endpoints return the same mission ID; changing endpoints under that request ID returns a conflict. For events accepted before this change, retain their original event IDs; old events are not retroactively mapped to missions.

The partner adapter polls `POST /api/integrations/wms/poll` with `{"operation":"poll"}`. Terminal results (`completed`, `failed`, `cancelled`) are saved atomically with the mission transition. Persist each result once by its numeric `id`, then send `POST /api/integrations/wms/ack` with `{"operation":"ack","event_id":123}`. Poll repeats unacknowledged results, up to 100 per response. Duplicate acknowledgements are safe. Sign the exact body bytes with the existing `X-Motiva-Signature` convention for both calls. This is a pull contract, not a commissioned partner-specific connector.

## Isolated VDA 5050 MQTT lab

The optional **2.1.0** profile uses a simulator-only namespace and is not a hardware driver or full conformance implementation. Use a disposable SQLite database and a dedicated MQTT broker bound to loopback; never use a production broker. Configure the API with `MOTIVA_HOST=127.0.0.1` and `MOTIVA_VDA_SIM_ROBOTS=R-04`, install the pinned optional client from `requirements-simulator.txt`, then run `python3 app/vda_sim.py bridge R-04` and `python3 app/vda_sim.py robot R-04` in the lab. Map at least two connected nodes and assign a mission between them to that robot. An order ID stays stable across delivery retries, and the simulator ignores repeated orders within the running process. Duplicate state is suppressed, and correlated progress plus final state are required before completion. Use a fresh database between independent lab sessions; the simulator process does not persist progress.

Tests exercise the HTTP API, order envelope, bridge, and simulator with an in-memory MQTT transport double. An actual broker, a real robot, and a second brand require separate validation.

## Shift metrics

`GET /api/analytics/shifts?days=7&timezone=Asia/Tehran` groups data into local eight-hour shifts. Completed moves are counted at completion; cycle time is assignment to completion (not queue-to-completion); p95 is nearest-rank. Queue wait is measured on charger admission, including zero for immediate admission. Blocking nodes come from a candidate route or reservation conflicts. **Observed delay** measures the first refusal to the next assignment, not continuous obstruction; it can include operator wait and must not be summed across zones. An unresolved block contributes a count but no closed delay. Mission IDs trace moves and blocks to the timeline API.
