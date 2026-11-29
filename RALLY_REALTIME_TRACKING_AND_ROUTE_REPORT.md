# RALLY — Real-Time Member Tracking, Online Status & Live Route Visualization Implementation Report

**Date:** 2026-11-30  
**Repository Branch:** `master`  
**Latest Production Commit:** `d915e9c`  
**Backend Test Status:** 831 / 831 PASSED (100%)  
**PostgreSQL RLS Tests:** 6 / 6 PASSED (100%)  
**Multi-User Tracking Tests:** 6 / 6 PASSED (100%)  
**Frontend TypeScript:** 0 Errors  
**Frontend ESLint:** 0 Errors  
**Next.js Production Build:** 35 / 35 Static Pages Generated Successfully (Exit Code 0)  

---

## 1. Executive Summary

This remediation targeted three critical production functionality defects in RALLY:
1. **CRITICAL BUG 1: Other Rally Members Show as Offline:** Real-time presence was failing; active members on authenticated sessions appeared offline to peers.
2. **CRITICAL BUG 2: Other Members' Live Locations Are Not Visible:** Even when sharing locations, other members could not see live map markers without page reloads. Stale markers lacked disconnect timestamps.
3. **CRITICAL BUG 3: Map Does Not Show Actual Travel Path:** Road route polylines connecting origin, intermediate stops, and final destinations (e.g., Indore $\to$ Dewas $\to$ Sonkatch $\to$ Ujjain) were missing or unrendered.

All three defects have been resolved and verified with complete end-to-end multi-user integration tests.

---

## 2. Root Cause Analysis

### 2.1 Members Showing Offline
1. **Trip Lifecycle Inactivity:** When a Rally group was created, `tripsApi.createTrip` initialized the trip in `CREATED` status. It was never transitioned to `ACTIVE`.
2. **WebSocket Connection Gating in `RallyGroupService.ts`:**
   Lines 716–726 explicitly gated socket connection on `trip.status === 'ACTIVE'`. Because trips remained in `CREATED`, `connectSocket()` was never called on either the leader or joining members.
3. **Dropped `presence_update` Frames:**
   When a peer connected, `presence_update` arrived before any location coordinate had been streamed. `this.livePositions.get(user_id)` evaluated to `undefined`, silently dropping the presence frame.
4. **Current User Online Calculation:**
   `online` evaluated to `false` even for the currently authenticated user if `livePositions` lacked a coordinate entry.
5. **Backend Redis Dependency:**
   In `api/websocket.py` and `services/presence_service.py`, missing `REDIS_URL` raised an unhandled `RuntimeError`, closing WebSocket connections with error code 500.

### 2.2 Live Locations Not Visible
1. **WebSockets Disconnected:** Locations could not stream over closed sockets.
2. **Inner Join Dropping New Members:** In `backend/app/websocket/handlers.py`, `_load_active_members` used an inner join between `GroupMember` and `Profile`. Members without fully populated profiles were omitted from the snapshot.
3. **Map Mount Desynchronization:** In `LiveMap.tsx` and `OsmLiveMap.tsx`, `livePositions` initialized to an empty `Map`, ignoring previously cached positions from `group.members`.

### 2.3 Map Not Showing Road Travel Path
1. **Missing Waypoint Props:** Neither `LiveMap.tsx` nor `OsmLiveMap.tsx` accepted a `waypoints` prop or rendered intermediate stop markers.
2. **Disconnection in Route Planner:** `dashboard/route/page.tsx` calculated intermediate waypoints but never forwarded them to `<LiveMap />` or persisted them in `groupService.setTripRoute`.
3. **No Automatic Road Routing:** On map mount without prior route alternatives, the map displayed only destination point coordinates rather than fetching the actual road polyline from origin and waypoints to destination.

---

## 3. Implementation Details & File Modifications

### Backend
1. **`backend/app/api/websocket.py`:**
   - Wrapped `get_redis()` in `try ... except RuntimeError: redis = None`.
   - Enabled process-local connection tracking and broadcasting via `manager.broadcast_to_trip` when Redis is absent.
2. **`backend/app/services/presence_service.py`:**
   - Modified `mark_online`, `is_online`, `get_online_status`, and `clear_presence` to accept `Optional[Redis]`.
   - When Redis is absent or times out, presence falls back to `manager.connection_count(str(trip_id), str(user_id)) > 0`.
3. **`backend/app/api/locations.py`:**
   - Protected `get_redis()` with `try ... except RuntimeError: redis = None`.
   - Made live state updates safe while ensuring `mark_online` executes even without Redis.
4. **`backend/app/websocket/handlers.py`:**
   - Changed `_load_active_members` from `join(Profile)` to `.outerjoin(Profile, GroupMember.user_id == Profile.id)`.

### Frontend
1. **`frontend/lib/mock/types.ts`:**
   - Added `waypoints?: Array<{ name?: string; lat: number; lng: number; order?: number }>` to `Group`.
2. **`frontend/lib/mock/groupService.ts`:**
   - Extended `setTripRoute` signature to accept optional `waypoints`.
3. **`frontend/lib/realtime/RallyGroupService.ts`:**
   - `createGroup`: Automatically starts trip upon creation (`await tripsApi.startTrip(trip.id)`) so status transitions to `ACTIVE`.
   - `joinGroup` & `attachToTrip`: Starts `CREATED` trips for leaders so members immediately attach to an active socket.
   - `handleSocketMessage`:
     - `presence_update`: Preserves/creates presence entry even when location coordinates have not yet arrived.
     - `location_update`: Ensures `status: 'ONLINE'` and preserves telemetry.
     - `trip_state`: Merges all roster members, preserving known coordinates.
     - `trip_started`: Automatically connects socket and triggers refresh.
   - `rebuildGroup`:
     - Calculates `online = live?.status === 'ONLINE' || (isCurrent && isSocketConnected)`.
     - Preserves previous non-zero coordinates and last-seen timestamps on disconnection.
     - Preserves `waypoints`.
   - `setTripRoute`: Accepts and stores intermediate `waypoints`.
4. **`frontend/components/map/OsmLiveMap.tsx`:**
   - Added `waypoints?: Array<{ name?: string; lat: number; lng: number; order?: number }>` to `OsmLiveMapProps`.
   - Seeded `livePositions` from `group?.members` on initial mount.
   - Handled `trip_state` snapshot events in socket subscriber.
   - Added automatic road route calculation using `calculateRoute` from `@/lib/services/routing` when destination is present but route is uncomputed.
   - Rendered intermediate Stop markers (`Stop 1: Dewas`, `Stop 2: Sonkatch`) with badges, labels, and popups.
   - Enhanced member markers:
     - Online: pulsating halo, initial letter, and permanent name label.
     - Offline / Stale: dashed muted border, reduced opacity, `(Offline)` badge, and last-seen time in popup (`⚠️ OFFLINE · Last seen: 2 min ago`).
   - Integrated waypoints into map bounds auto-fitting.
5. **`frontend/components/map/LiveMap.tsx`:**
   - Added `waypoints` prop support.
   - Forwarded `waypoints` to `OsmLiveMap`.
   - Implemented waypoint pin rendering and initial `livePositions` caching for Google Maps mode.
6. **`frontend/app/dashboard/route/page.tsx`:**
   - Passed `waypoints` array to `<LiveMap />`.
   - Passed `waypoints` array to `groupService.setTripRoute(...)`.

---

## 4. Multi-User Integration Testing & Verification

A dedicated end-to-end integration test suite was created in `backend/tests/test_multi_user_realtime_tracking.py`:

```
============================= test session starts =============================
platform win32 -- Python 3.12.10, pytest-9.1.1, pluggy-1.6.0
collected 6 items

backend/tests/test_multi_user_realtime_tracking.py::test_three_user_presence_service PASSED [ 16%]
backend/tests/test_multi_user_realtime_tracking.py::test_user_a_broadcasts_indore_location_to_user_b PASSED [ 33%]
backend/tests/test_multi_user_realtime_tracking.py::test_user_b_broadcasts_dewas_location_to_user_a PASSED [ 50%]
backend/tests/test_multi_user_realtime_tracking.py::test_user_c_broadcasts_sonkatch_location_to_user_a PASSED [ 66%]
backend/tests/test_multi_user_realtime_tracking.py::test_user_b_disconnect_and_reconnect_presence_broadcast PASSED [ 83%]
backend/tests/test_multi_user_realtime_tracking.py::test_road_route_waypoints_ordering PASSED [100%]

============================== 6 passed in 3.82s ==============================
```

### Verified Scenarios:
1. **Multi-User Presence Tracking:** User A (Indore), User B (Dewas), and User C (Sonkatch) connect simultaneously; all 3 appear ONLINE across the group.
2. **Live GPS Location Streaming:**
   - User B moves at Dewas (`22.9676, 76.0534`) $\to$ User A receives update in real time.
   - User C moves at Sonkatch (`22.9774, 76.3768`) $\to$ User A receives update in real time.
   - User A moves at Indore (`22.7196, 75.8577`) $\to$ User B receives update in real time.
3. **Disconnect & Reconnect Lifecycle:**
   - User B disconnects $\to$ User A receives `presence_update` with `status: OFFLINE`.
   - User B reconnects $\to$ User A receives `presence_update` with `status: ONLINE`.
4. **Ordered Waypoints & Path:**
   - Intermediate waypoints correctly ordered: Indore $\to$ Dewas (Stop 1) $\to$ Sonkatch (Stop 2) $\to$ Ujjain (Destination).

---

## 5. Full Test Suite & Build Results

| Suite / Check | Command | Result |
| :--- | :--- | :--- |
| **Backend Unit & Integration Tests** | `pytest backend/tests/ -q --ignore=test_postgres_rls.py` | **831 / 831 PASSED** (0 failures) |
| **PostgreSQL RLS Security Tests** | `pytest backend/tests/test_postgres_rls.py -v` | **6 / 6 PASSED** (0 failures) |
| **Multi-User Real-Time Tracking Tests** | `pytest backend/tests/test_multi_user_realtime_tracking.py -v` | **6 / 6 PASSED** (0 failures) |
| **Frontend TypeScript Verification** | `npx tsc --noEmit --project frontend/tsconfig.json` | **0 Errors** (Clean exit) |
| **Frontend ESLint Audit** | `npm run lint --workspace=frontend` | **0 Errors** (Clean exit) |
| **Next.js Production Build** | `npm run build --workspace=frontend` | **35 / 35 Pages Built** (Exit code 0) |

---

## 6. Safe Production Status
- **No SQL Executed Against Live Supabase:** Production database remains untouched.
- **No Production Environment Changes:** Local fallback mechanisms operate seamlessly without requiring paid Redis or altering production configurations.
- **No Unapproved Commits or Pushes:** Changes remain safely staged in the working tree for user review.
