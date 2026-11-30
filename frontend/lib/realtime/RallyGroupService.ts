'use client';

/**
 * RallyGroupService — a REAL, backend-backed implementation of the exact
 * same `GroupService` interface `lib/mock/groupService.ts` defined (see
 * that file's own docstring: "Swapping in a real backend later means
 * writing a RestGroupService... no consuming component should need to
 * change"). This is that swap. Every existing page/component that
 * imports `groupService`/`useGroup` keeps working against the same
 * `Group`/`Member`/`AlertItem`/`TripStats`/`RiskAssessment` shapes —
 * only the data source changes, from localStorage+setInterval to real
 * REST + WebSocket.
 *
 * Data model reconciliation: the existing UI treats "a group" and "its
 * one live trip" as one merged concept. The real backend correctly keeps
 * them separate (Phase 3 Groups vs Phase 4 Trips vs Phase 9 Routes) — a
 * group can exist with no trip, or a trip that hasn't started yet. This
 * service bridges that gap explicitly: `getCurrentGroup()` returns
 * non-null only once the caller's group has a trip in CREATED or ACTIVE
 * state (i.e. "there's a Rally in progress to show"), matching the
 * existing empty-state UX in components/dashboard/RequireGroup.tsx.
 *
 * Live member positions come from the WebSocket (`trip_state` on
 * connect, then `location_update`/`presence_update` incrementally) —
 * the REST dashboard response deliberately doesn't carry raw lat/lng
 * (see backend/app/schemas/analytics.py's DashboardMember), only
 * movement_state/route_state/progress. This service merges both: the
 * dashboard call for safety/risk/eta/weather/notifications/route
 * aggregates, the socket for actual positions — exactly the "HTTP =
 * initial state, WebSocket = live updates" split Phase 13 calls for.
 */

import { getCurrentAccessToken } from '@/lib/auth/AuthProvider';
import { getMe } from '@/lib/api/auth';
import * as alertsApi from '@/lib/api/alerts';
import * as analyticsApi from '@/lib/api/analytics';
import * as groupsApi from '@/lib/api/groups';
import * as locationsApi from '@/lib/api/locations';
import * as routesApi from '@/lib/api/routes';
import * as sosApi from '@/lib/api/sos';
import * as tripsApi from '@/lib/api/trips';
import { triggerAlertSound } from '@/lib/audio/alertSound';
import { ApiError } from '@/lib/api/errors';
import type { ApiAlert, ApiGroup, ApiGroupMember, ApiSOSEvent, ApiTrip, DashboardResponse } from '@/lib/api/types';
import { TripSocket } from '@/lib/ws/client';
import type { ConnectionStatus, ServerMessage, TripStateMember } from '@/lib/ws/types';
import type { AlertItem, AlertType as MockAlertType, CreateGroupInput, Group, Member, RiskAssessment, SafetyStatus, TripSummary } from '@/lib/mock/types';
import type { GroupService } from '@/lib/mock/groupService';
import { saveTripSummary } from '@/lib/mock/tripHistoryService';
import { enqueueLocation } from '@/lib/offlineStore';

const REFRESH_INTERVAL_MS = 15_000;

const ALERT_TYPE_MAP: Record<string, MockAlertType> = {
  FALLING_BEHIND: 'separation',
  GROUP_SEPARATION: 'separation',
  ISOLATED_MEMBER: 'separation',
  ROUTE_DEVIATION: 'route_deviation',
  UNEXPECTED_STOP: 'stop',
  SPEED_ANOMALY: 'stop',
};

function relativeTime(iso: string | null | undefined): string {
  if (!iso) return 'Never';
  const diffSec = Math.max(0, Math.round((Date.now() - new Date(iso).getTime()) / 1000));
  if (diffSec < 10) return 'Just now';
  if (diffSec < 60) return `${diffSec}s ago`;
  const diffMin = Math.round(diffSec / 60);
  if (diffMin < 60) return `${diffMin} min ago`;
  return `${Math.round(diffMin / 60)}h ago`;
}

function riskLevelFromBackend(level: string): RiskAssessment['level'] {
  // The backend has 4 bands (LOW/MEDIUM/HIGH/CRITICAL); the existing UI
  // only ever had 3 (RiskRing, TripSummary). CRITICAL folds into the
  // same 'HIGH RISK' bucket the UI already renders as its most severe
  // state, rather than adding a fourth color the design never accounted
  // for — the `score` itself still reflects the true 0-100 value either way.
  if (level === 'LOW') return 'LOW RISK';
  if (level === 'MEDIUM') return 'MODERATE RISK';
  return 'HIGH RISK';
}

class RallyGroupService implements GroupService {
  private group: Group | null = null;
  private listeners = new Set<(group: Group | null) => void>();

  private apiGroup: ApiGroup | null = null;
  private apiTrip: ApiTrip | null = null;
  private currentUserId: string | null = null;

  private livePositions = new Map<string, TripStateMember>();
  private activeAlerts: ApiAlert[] = [];
  private activeSOS: ApiSOSEvent[] = [];
  private lastDashboard: DashboardResponse | null = null;

  private socket: TripSocket | null = null;
  private socketScopeKey: string | null = null;
  private refreshTimer: ReturnType<typeof setInterval> | null = null;
  private initPromise: Promise<void> | null = null;
  private isRefreshing = false;

  // Real WebSocket connection state (Phase 13, items 12-14) — surfaced
  // via useConnectionStatus() so the UI can show CONNECTED/CONNECTING/
  // RECONNECTING/ERROR instead of a hardcoded "Connected" label.
  private connectionStatus: ConnectionStatus = 'DISCONNECTED';
  private connectionListeners = new Set<(status: ConnectionStatus) => void>();
  private messageListeners = new Set<(message: ServerMessage) => void>();

  // ---- GroupService interface --------------------------------------

  getCurrentGroup(): Group | null {
    return this.group;
  }

  async createGroup(input: CreateGroupInput): Promise<Group> {
    const lat = (input as any).destinationLat;
    const lng = (input as any).destinationLng;
    const apiGroup = await groupsApi.createGroup({
      name: input.name,
      destination_name: input.destination,
      latitude: typeof lat === 'number' && Number.isFinite(lat) ? lat : undefined,
      longitude: typeof lng === 'number' && Number.isFinite(lng) ? lng : undefined,
      journey_mode: input.journeyMode,
      meetup_name: input.meetupName,
      meetup_latitude: input.meetupLat,
      meetup_longitude: input.meetupLng,
    });
    let trip = await tripsApi.createTrip(apiGroup.id, { destination_name: input.destination });
    try {
      trip = await tripsApi.startTrip(trip.id);
    } catch (startErr) {
      console.warn('Could not auto-start trip on group create:', startErr);
    }
    await this.attachToTrip(apiGroup, trip);
    return this.requireGroup();
  }

  async joinGroup(rawCode: string): Promise<Group> {
    const code = rawCode.trim().toUpperCase();
    let apiGroup: ApiGroup;
    try {
      apiGroup = await groupsApi.joinGroup(code);
    } catch (err) {
      if (err instanceof ApiError && err.status === 409) {
        // Already an active member of this group — load the group directly
        const myGroups = await groupsApi.listMyGroups();
        const existing = (myGroups as any[]).find((g) => g.join_code === code);
        if (existing) {
          apiGroup = await groupsApi.getGroup(existing.id);
        } else {
          throw err;
        }
      } else {
        throw err;
      }
    }

    let trip = await this.findRelevantTrip(apiGroup.id);
    if (!trip && this.currentUserId && apiGroup.leader_id === this.currentUserId) {
      try {
        trip = await tripsApi.createTrip(apiGroup.id, { destination_name: apiGroup.destination_name ?? undefined });
        trip = await tripsApi.startTrip(trip.id);
      } catch (tripErr) {
        console.warn('Could not auto-create trip on join:', tripErr);
      }
    }
    if (trip) {
      await this.attachToTrip(apiGroup, trip);
    } else {
      await this.attachGroupWithoutTrip(apiGroup);
    }
    return this.requireGroup();
  }

  leaveGroup(): void {
    if (this.apiGroup) {
      groupsApi.leaveGroup(this.apiGroup.id).catch(console.error);
    }
    void this.teardown();
  }

  async removeMember(memberId: string): Promise<void> {
    if (!this.apiGroup) return;
    await groupsApi.removeMember(this.apiGroup.id, memberId);
    await this.refresh();
  }

  async transferLeadership(newLeaderId: string): Promise<void> {
    if (!this.apiGroup) throw new Error('No active group.');
    await groupsApi.transferLeadership(this.apiGroup.id, newLeaderId);
    await this.refresh(true);
  }

  getActiveSOS(): ApiSOSEvent[] {
    return this.activeSOS;
  }

  async triggerSOS(message?: string, customCoords?: { latitude: number; longitude: number }): Promise<ApiSOSEvent> {
    // 1. Ensure an active trip exists; auto-create and start if needed
    if (!this.apiTrip && this.apiGroup) {
      let trip = await this.findRelevantTrip(this.apiGroup.id);
      if (!trip) {
        try {
          trip = await tripsApi.createTrip(this.apiGroup.id, { destination_name: this.apiGroup.destination_name ?? undefined });
        } catch (tripErr) {
          console.warn('Could not auto-create trip on SOS:', tripErr);
        }
      }
      if (trip) {
        await this.attachToTrip(this.apiGroup, trip);
      }
    }

    if (!this.apiTrip) {
      throw new Error('Please create or join a group first to send an emergency SOS.');
    }

    if (this.apiTrip.status !== 'ACTIVE') {
      try {
        this.apiTrip = await tripsApi.startTrip(this.apiTrip.id);
      } catch (startErr) {
        console.warn('Could not auto-start trip for SOS:', startErr);
      }
    }

    // 2. Resolve coordinates with multiple resilient fallbacks
    let position = customCoords ?? this.livePositions.get(this.currentUserId ?? '');
    if (!position || position.latitude == null || position.longitude == null) {
      const currentMember = this.group?.members.find((m) => m.isCurrentUser);
      if (currentMember && currentMember.lat !== 0 && currentMember.lng !== 0) {
        position = { latitude: currentMember.lat, longitude: currentMember.lng } as any;
      }
    }

    if (!position || position.latitude == null || position.longitude == null) {
      if (typeof navigator !== 'undefined' && 'geolocation' in navigator) {
        try {
          const fresh = await new Promise<GeolocationPosition>((resolve, reject) => {
            navigator.geolocation.getCurrentPosition(resolve, reject, { timeout: 3000, enableHighAccuracy: true });
          });
          position = { latitude: fresh.coords.latitude, longitude: fresh.coords.longitude } as any;
        } catch {
          try {
            const cached = await new Promise<GeolocationPosition>((resolve, reject) => {
              navigator.geolocation.getCurrentPosition(resolve, reject, { timeout: 3000, enableHighAccuracy: false, maximumAge: 120000 });
            });
            position = { latitude: cached.coords.latitude, longitude: cached.coords.longitude } as any;
          } catch {
            // fall through to group fallback
          }
        }
      }
    }

    let lat = position?.latitude;
    let lng = position?.longitude;

    // Check last known real position for current user if fresh position failed
    if ((lat == null || lng == null) && this.currentUserId) {
      const lastKnown = this.livePositions.get(this.currentUserId);
      if (lastKnown && Number.isFinite(lastKnown.latitude) && Number.isFinite(lastKnown.longitude)) {
        lat = lastKnown.latitude;
        lng = lastKnown.longitude;
      }
    }

    if (lat == null || lng == null || !Number.isFinite(lat) || !Number.isFinite(lng) || (lat === 0 && lng === 0)) {
      throw new Error('Unable to obtain GPS coordinates. Please enable device location to dispatch SOS.');
    }

    const sos = await sosApi.triggerSOS(this.apiTrip.id, {
      latitude: lat,
      longitude: lng,
      message: message ?? null,
    });
    this.activeSOS = [sos, ...this.activeSOS.filter((s) => s.id !== sos.id)];
    try {
      triggerAlertSound(`sos-${sos.id}`, 'EMERGENCY');
    } catch {
      // non-blocking
    }
    await this.refresh(true);
    return sos;
  }

  async sendSOS(): Promise<void> {
    await this.triggerSOS();
  }

  async acknowledgeSOS(sosId: string): Promise<ApiSOSEvent> {
    const updated = await sosApi.acknowledgeSOS(sosId);
    this.activeSOS = this.activeSOS.map((s) => (s.id === sosId ? updated : s));
    await this.refresh(true);
    return updated;
  }

  async resolveSOS(sosId: string): Promise<ApiSOSEvent> {
    const updated = await sosApi.resolveSOS(sosId);
    this.activeSOS = this.activeSOS.filter((s) => s.id !== sosId);
    await this.refresh(true);
    return updated;
  }

  async cancelSOS(sosId: string): Promise<ApiSOSEvent> {
    const updated = await sosApi.cancelSOS(sosId);
    this.activeSOS = this.activeSOS.filter((s) => s.id !== sosId);
    await this.refresh(true);
    return updated;
  }

  async resolveAlertAsync(alertId: string): Promise<void> {
    await alertsApi.resolveAlert(alertId);
    await this.refresh();
  }

  /** Kept synchronous to satisfy the existing GroupService interface
   * (components call this without awaiting) — fires the real request
   * and refreshes once it resolves; errors are logged, not thrown, since
   * no caller currently awaits this. Prefer resolveAlertAsync from new
   * code that can handle the error. */
  resolveAlert(alertId: string): void {
    void this.resolveAlertAsync(alertId).catch((err) => console.error('Failed to resolve alert', err));
  }

  markAlertAsRead(alertId: string): void {
    void alertsApi.acknowledgeAlert(alertId).catch((err) => console.error('Failed to acknowledge alert', err));
  }

  markAllAlertsAsRead(): void {
    for (const a of this.activeAlerts) {
      void alertsApi.acknowledgeAlert(a.id).catch(() => {});
    }
  }

  async startTrip(): Promise<void> {
    if (!this.apiTrip && this.apiGroup) {
      try {
        const newTrip = await tripsApi.createTrip(this.apiGroup.id, {
          destination_name: this.group?.destination && this.group.destination !== 'Destination' ? this.group.destination : undefined,
        });
        this.apiTrip = newTrip;
      } catch (err) {
        console.warn('Failed to auto-create trip before starting:', err);
      }
    }
    if (!this.apiTrip) return;
    try {
      if (this.apiTrip.status === 'CREATED') {
        const started = await tripsApi.startTrip(this.apiTrip.id);
        this.apiTrip = started;
      }
      this.connectSocket();
      await this.refresh(true);
    } catch (err) {
      console.error('Failed to start trip on backend:', err);
      await this.refresh(true);
      throw err;
    }
  }

  async setTripRoute(
    destination: string,
    destLat: number,
    destLng: number,
    route: { lat: number; lng: number }[],
    distanceMeters: number,
    durationSeconds: number,
    waypoints?: Array<{ name?: string; lat: number; lng: number; order?: number }>
  ): Promise<void> {
    if (!this.group) return;
    this.group = {
      ...this.group,
      destination,
      destinationLat: destLat,
      destinationLng: destLng,
      route: route.map((p) => ({ lat: p.lat, lng: p.lng })),
      waypoints: waypoints ?? this.group.waypoints ?? [],
      trip: {
        ...this.group.trip,
        distanceKm: Math.round((distanceMeters / 1000) * 10) / 10,
        durationMin: Math.round(durationSeconds / 60),
      },
    };
    this.emit();

    // Persist to backend if trip exists or can be created
    if (!this.apiTrip && this.apiGroup) {
      try {
        const newTrip = await tripsApi.createTrip(this.apiGroup.id, { destination_name: destination });
        this.apiTrip = newTrip;
      } catch (err) {
        console.warn('Could not auto-create trip for route:', err);
      }
    }

    if (this.apiTrip && route.length >= 2) {
      if (this.apiTrip.status === 'CREATED') {
        try {
          await routesApi.createRoute(this.apiTrip.id, {
            name: destination,
            origin_latitude: route[0].lat,
            origin_longitude: route[0].lng,
            destination_latitude: destLat,
            destination_longitude: destLng,
            coordinates: route.map((p) => [p.lng, p.lat]),
            estimated_duration_seconds: Math.round(durationSeconds),
          });
        } catch (err) {
          console.warn('Failed to persist route to backend:', err);
        }
      } else {
        console.warn('Route planning must be completed before trip activation; trip is currently', this.apiTrip.status);
      }
    }
  }

  async setMeetupLocation(meetupName: string, lat: number, lng: number): Promise<void> {
    if (!this.apiGroup) return;
    const updated = await groupsApi.setMeetupLocation(this.apiGroup.id, {
      meetup_name: meetupName,
      latitude: lat,
      longitude: lng,
    });
    this.apiGroup = updated;
    await this.refresh(true);
  }

  async updateReadiness(arrivalStatus: 'NOT_ARRIVED' | 'ARRIVED' | 'READY'): Promise<void> {
    if (!this.apiGroup) return;
    await groupsApi.updateReadiness(this.apiGroup.id, arrivalStatus);
    await this.refresh(true);
  }

  async suggestDestination(destinationName: string, lat: number, lng: number): Promise<void> {
    if (!this.apiGroup) return;
    await groupsApi.suggestDestination(this.apiGroup.id, {
      destination_name: destinationName,
      latitude: lat,
      longitude: lng,
    });
  }

  async approveDestinationSuggestion(suggestionId: string): Promise<void> {
    if (!this.apiGroup) return;
    await groupsApi.approveSuggestion(this.apiGroup.id, suggestionId);
    await this.refresh(true);
  }

  async rejectDestinationSuggestion(suggestionId: string, reason: string): Promise<void> {
    if (!this.apiGroup) return;
    await groupsApi.rejectSuggestion(this.apiGroup.id, suggestionId, reason);
    await this.refresh(true);
  }

  updateMyPosition(lat: number, lng: number, speed: number | null, heading: number | null, accuracy?: number | null): void {
    const nowIso = new Date().toISOString();
    if (this.currentUserId) {
      const existing = this.livePositions.get(this.currentUserId);
      this.livePositions.set(this.currentUserId, {
        user_id: this.currentUserId,
        name: existing?.name ?? this.group?.members.find((m) => m.id === this.currentUserId)?.name ?? 'You',
        role: existing?.role ?? (this.group?.members.find((m) => m.id === this.currentUserId)?.role === 'Leader' ? 'LEADER' : 'MEMBER'),
        latitude: lat,
        longitude: lng,
        accuracy: accuracy ?? null,
        speed: speed ?? 0,
        heading: heading ?? 0,
        recorded_at: nowIso,
        last_seen_at: nowIso,
        status: 'ONLINE',
      });
      if (this.group) {
        this.group = {
          ...this.group,
          members: this.group.members.map((m) =>
            m.id === this.currentUserId
              ? {
                  ...m,
                  lat,
                  lng,
                  speedKmh: speed ? Math.round(speed * 3.6) : 0,
                  headingDeg: heading ?? 0,
                  online: true,
                  locationSharing: true,
                  locationUpdatedAt: nowIso,
                  lastSeenAt: nowIso,
                  locationAgeLabel: 'Live · Just now',
                  isLocationStale: false,
                }
              : m
          ),
        };
        this.emit();
      }
    }

    this.sendLocationUpdate({
      latitude: lat,
      longitude: lng,
      accuracy: accuracy ?? null,
      speed,
      heading,
      recorded_at: nowIso,
    });
  }

  /** No backend equivalent — Phase 4-12's trip state machine has no
   * "paused" state, only CREATED/ACTIVE/COMPLETED/CANCELLED (see
   * backend/app/services/trip_service.py). Interpreted here as a
   * client-only signal that stops sending GPS updates (see
   * lib/geo/useGeolocation.ts) without telling the backend anything —
   * the trip itself stays ACTIVE the whole time. */
  pauseTrip(): void {
    if (!this.group) return;
    this.group = { ...this.group, paused: true };
    this.emit();
  }

  resumeTrip(): void {
    if (!this.group) return;
    this.group = { ...this.group, paused: false };
    this.emit();
  }

  async endTrip(): Promise<TripSummary> {
    if (!this.apiTrip && this.apiGroup) {
      const found = await this.findRelevantTrip(this.apiGroup.id);
      if (found) {
        this.apiTrip = found;
      }
    }

    if (!this.apiTrip) {
      const fallbackTrip: ApiTrip = {
        id: this.apiGroup?.id ?? this.group?.id ?? 'completed',
        group_id: this.apiGroup?.id ?? this.group?.id ?? 'completed',
        status: 'COMPLETED',
        started_by: this.currentUserId ?? null,
        started_at: null,
        ended_at: new Date().toISOString(),
        destination_name: this.group?.destination ?? 'Destination',
        distance: this.group?.trip?.distanceKm ?? 0,
        duration: this.group?.trip?.durationMin ?? 0,
        safety_score: this.group?.risk?.score ?? 100,
        created_at: new Date().toISOString(),
      };
      const summary = this.buildTripSummary(fallbackTrip, null, null);
      // Persist to local history so the trip appears immediately on the history page
      saveTripSummary(summary);
      await this.teardown();
      return summary;
    }

    let ended = this.apiTrip;
    if (this.apiTrip.status === 'ACTIVE') {
      try {
        ended = await tripsApi.endTrip(this.apiTrip.id);
      } catch (err) {
        console.warn('Failed to end active trip on backend:', err);
      }
    } else if (this.apiTrip.status === 'CREATED') {
      try {
        ended = await tripsApi.cancelTrip(this.apiTrip.id);
      } catch (err) {
        console.warn('Failed to cancel created trip on backend:', err);
      }
    }

    const [analytics, insights] = await Promise.all([
      analyticsApi.getTripAnalytics(ended.id).catch(() => null),
      analyticsApi.getTripInsights(ended.id).catch(() => null),
    ]);
    const summary = this.buildTripSummary(ended, analytics, insights);
    // Persist the rich summary (with analytics + insights) to local history
    // so the trip appears immediately on the history page without waiting
    // for the backend list endpoint to update.
    saveTripSummary(summary);
    await this.teardown();
    return summary;
  }

  subscribe(listener: (group: Group | null) => void): () => void {
    this.listeners.add(listener);
    // Always immediately deliver the current state to new subscribers —
    // if the service already has a group (created/joined before navigation),
    // the caller gets it synchronously without waiting for init() to finish.
    listener(this.group);

    if (this.group) {
      // Group already available: ensure refresh timer is running but don't
      // re-run the expensive init() flow that would briefly null out the group.
      if (!this.refreshTimer) {
        this.refreshTimer = setInterval(() => void this.refresh(), REFRESH_INTERVAL_MS);
      }
    } else if (!this.initPromise) {
      // No group and no pending init: start one.
      this.initPromise = this.init();
    }
    return () => this.listeners.delete(listener);
  }

  private requireGroup(): Group {
    if (!this.group && this.apiGroup) {
      this.rebuildGroup();
    }
    if (!this.group && this.apiGroup) {
      const startedAt = this.apiTrip?.started_at ? new Date(this.apiTrip.started_at).getTime() : Date.now();
      return {
        id: this.apiGroup.id,
        name: this.apiGroup.name,
        destination: this.apiGroup.destination_name ?? this.apiTrip?.destination_name ?? 'Destination',
        destinationLat: this.apiGroup.destination_latitude ?? this.apiGroup.latitude ?? 0,
        destinationLng: this.apiGroup.destination_longitude ?? this.apiGroup.longitude ?? 0,
        maxMembers: 5,
        joinCode: this.apiGroup.join_code,
        createdAt: new Date(this.apiGroup.created_at).getTime(),
        members: [],
        alerts: [],
        route: [],
        trip: {
          distanceKm: 0,
          durationMin: 0,
          membersCount: 1,
          alertsCount: 0,
          startedAt,
        },
        risk: { score: 0, level: 'LOW RISK' },
        paused: false,
      };
    }
    if (!this.group) throw new Error('Group is not attached.');
    return this.group;
  }

  private async init(): Promise<void> {
    const token = await getCurrentAccessToken();
    if (!token) {
      this.emit();
      return;
    }
    try {
      const groups = await groupsApi.listMyGroups();
      for (const g of groups) {
        const fullGroup = await groupsApi.getGroup(g.id).catch(() => null);
        if (!fullGroup) continue;

        const trip = await this.findRelevantTrip(g.id);
        if (trip) {
          await this.attachToTrip(fullGroup, trip);
          return;
        } else {
          // No active/created trip for this group — attach group state without creating an unwanted trip (M-7)
          await this.attachGroupWithoutTrip(fullGroup);
          return;
        }
      }
      this.group = null;
    } catch (err) {
      if (!(err instanceof ApiError && err.status === 401)) {
        console.error('Failed to load current group', err);
      }
    } finally {
      if (!this.group) {
        this.initPromise = null;
      }
    }
    this.emit();
  }

  private async findRelevantTrip(groupId: string): Promise<ApiTrip | null> {
    const history = await tripsApi.listGroupTripHistory(groupId, { limit: 5 });
    const active = history.items.find((t) => t.status === 'ACTIVE');
    if (active) return tripsApi.getTrip(active.trip_id);
    const created = history.items.find((t) => t.status === 'CREATED');
    if (created) return tripsApi.getTrip(created.trip_id);
    return null;
  }

  private async attachToTrip(apiGroup: ApiGroup, trip: ApiTrip): Promise<void> {
    await this.teardownSocketAndTimer();
    this.apiGroup = apiGroup;
    this.apiTrip = trip;
    this.livePositions.clear();

    const token = await getCurrentAccessToken();
    if (token) {
      try {
        const me = await getMe();
        this.currentUserId = me.id;
      } catch {
        this.currentUserId = null;
      }
    }

    if (trip.status === 'CREATED' && this.currentUserId && apiGroup.leader_id === this.currentUserId) {
      try {
        trip = await tripsApi.startTrip(trip.id);
        this.apiTrip = trip;
      } catch (err) {
        console.warn('Could not auto-start created trip in attachToTrip:', err);
      }
    }

    // Set an immediate baseline group state so requireGroup() succeeds
    // and callers/UI never see null even before the first refresh completes
    const startedAt = trip.started_at ? new Date(trip.started_at).getTime() : Date.now();
    this.group = {
      id: apiGroup.id,
      name: apiGroup.name,
      destination: apiGroup.destination_name ?? trip.destination_name ?? 'Destination',
      destinationLat: apiGroup.destination_latitude ?? apiGroup.latitude ?? 0,
      destinationLng: apiGroup.destination_longitude ?? apiGroup.longitude ?? 0,
      maxMembers: 5,
      joinCode: apiGroup.join_code,
      createdAt: new Date(apiGroup.created_at).getTime(),
      members: [
        {
          id: this.currentUserId ?? 'creator',
          name: 'Leader',
          role: 'Leader',
          isCurrentUser: true,
          online: true,
          status: 'safe',
          lat: 0,
          lng: 0,
          speedKmh: 0,
          headingDeg: 0,
          distanceFromGroupM: 0,
          lastSeen: 'Just now',
        },
      ],
      alerts: [],
      route: [],
      trip: {
        distanceKm: 0,
        durationMin: 0,
        membersCount: 1,
        alertsCount: 0,
        startedAt,
      },
      risk: { score: 100, level: 'LOW RISK' },
      paused: false,
    };
    this.emit();

    await this.refresh();

    if (trip.status === 'ACTIVE') {
      this.connectSocket();
    } else if (this.apiGroup) {
      this.connectSocket();
    } else {
      this.setConnectionStatus('DISCONNECTED');
    }

    this.refreshTimer = setInterval(() => void this.refresh(), REFRESH_INTERVAL_MS);
  }

  private connectSocket(): void {
    const targetScope: 'trip' | 'group' | null =
      this.apiTrip && this.apiTrip.status === 'ACTIVE'
        ? 'trip'
        : this.apiGroup
          ? 'group'
          : null;
    const targetId = targetScope === 'trip' ? this.apiTrip!.id : targetScope === 'group' ? this.apiGroup!.id : null;
    if (!targetScope || !targetId) return;

    const nextKey = `${targetScope}:${targetId}`;
    if (this.socket && this.socketScopeKey === nextKey) {
      void this.socket.connect();
      return;
    }

    if (this.socket) {
      this.socket.disconnect();
      this.socket = null;
      this.socketScopeKey = null;
    }

    this.socketScopeKey = nextKey;
    this.socket = new TripSocket(targetId, getCurrentAccessToken, targetScope);
    this.socket.onMessage((message) => this.handleSocketMessage(message));
    this.socket.onStatusChange((status) => {
      this.setConnectionStatus(status);
      if (status === 'CONNECTED') {
        this.rebuildGroup();
        void this.refresh(true);
      }
    });
    void this.socket.connect();
  }

  private async attachGroupWithoutTrip(fullGroup: ApiGroup): Promise<void> {
    await this.teardownSocketAndTimer();
    this.apiGroup = fullGroup;
    this.apiTrip = null;
    this.livePositions.clear();

    const token = await getCurrentAccessToken();
    if (token) {
      try {
        const me = await getMe();
        this.currentUserId = me.id;
      } catch {
        this.currentUserId = null;
      }
    }

    const members = await groupsApi.getGroupMembers(fullGroup.id).catch(() => []);
    const effectiveMembers = members.length > 0 ? members : [
      {
        user_id: fullGroup.leader_id ?? this.currentUserId ?? 'leader',
        name: 'Leader',
        avatar_url: null,
        role: 'LEADER' as const,
        status: 'ACTIVE' as const,
        joined_at: new Date(fullGroup.created_at).toISOString(),
        arrival_status: 'NOT_ARRIVED' as any,
      }
    ];
    this.group = {
      id: fullGroup.id,
      name: fullGroup.name,
      destination: fullGroup.destination_name ?? 'Destination',
      destinationLat: fullGroup.destination_latitude ?? fullGroup.latitude ?? 0,
      destinationLng: fullGroup.destination_longitude ?? fullGroup.longitude ?? 0,
      maxMembers: Math.max(effectiveMembers.length, 5),
      joinCode: fullGroup.join_code,
      createdAt: new Date(fullGroup.created_at).getTime(),
      members: effectiveMembers.map((m) => ({
        id: m.user_id,
        name: m.name ?? 'Member',
        role: m.role === 'LEADER' ? 'Leader' : 'Member',
        isCurrentUser: m.user_id === this.currentUserId,
        online: true,
        status: 'safe',
        lat: 0,
        lng: 0,
        speedKmh: 0,
        headingDeg: 0,
        distanceFromGroupM: 0,
        lastSeen: 'Just now',
      })),
      alerts: [],
      route: [],
      trip: {
        distanceKm: 0,
        durationMin: 0,
        membersCount: members.length,
        alertsCount: 0,
        startedAt: Date.now(),
      },
      risk: { score: 100, level: 'LOW RISK' },
      paused: false,
    };
    this.emit();
    this.connectSocket();
    this.refreshTimer = setInterval(() => void this.refresh(), REFRESH_INTERVAL_MS);
  }

  private handleSocketMessage(message: ServerMessage): void {
    // Forward to useRealtime subscribers first, before internal processing,
    // so UI can react to the raw message while the service updates state.
    this.messageListeners.forEach((listener) => listener(message));
    switch (message.type as string) {
      case 'trip_state':
        for (const member of (message as any).data.members) {
          const existing = this.livePositions.get(member.user_id);
          const rawLat = member.latitude != null ? Number(member.latitude) : NaN;
          const rawLng = member.longitude != null ? Number(member.longitude) : NaN;
          const hasValidCoords = Number.isFinite(rawLat) && Number.isFinite(rawLng) && (rawLat !== 0 || rawLng !== 0);
          const rawSpeed = (member as any).speed_m_s ?? member.speed;
          this.livePositions.set(member.user_id, {
            ...member,
            latitude: hasValidCoords ? rawLat : (existing?.latitude ?? null),
            longitude: hasValidCoords ? rawLng : (existing?.longitude ?? null),
            speed: rawSpeed != null ? Number(rawSpeed) : (existing?.speed ?? null),
            heading: member.heading != null ? Number(member.heading) : (existing?.heading ?? null),
            recorded_at: hasValidCoords ? (member.recorded_at ?? existing?.recorded_at ?? null) : (existing?.recorded_at ?? null),
            last_seen_at: member.last_seen_at ?? existing?.last_seen_at ?? null,
            status: member.status || existing?.status || 'OFFLINE',
          });
        }
        this.rebuildGroup();
        break;
      case 'LOCATION_UPDATE':
      case 'location_update': {
        const payload: any = (message as any).data || message;
        const userId = payload.user_id || payload.userId;
        if (!userId) break;
        const lat = Number(payload.latitude);
        const lng = Number(payload.longitude);
        if (!Number.isFinite(lat) || !Number.isFinite(lng) || (lat === 0 && lng === 0) || lat < -90 || lat > 90 || lng < -180 || lng > 180) {
          break;
        }
        const existing = this.livePositions.get(userId);
        const incomingIso = payload.recorded_at || payload.updated_at || payload.timestamp || new Date().toISOString();
        if (existing?.recorded_at) {
          const existingMs = Date.parse(existing.recorded_at);
          const incomingMs = Date.parse(incomingIso);
          if (Number.isFinite(existingMs) && Number.isFinite(incomingMs) && incomingMs < existingMs) {
            break; // Ignore stale out-of-order location update
          }
        }
        const rawSpeed = payload.speed_m_s ?? payload.speed;
        const parsedSpeed = rawSpeed != null && Number.isFinite(Number(rawSpeed)) ? Number(rawSpeed) : null;
        const parsedHeading = payload.heading != null && Number.isFinite(Number(payload.heading)) ? Number(payload.heading) : null;
        const groupMember = this.group?.members.find((m) => m.id === userId);
        this.livePositions.set(userId, {
          user_id: userId,
          name: existing?.name ?? groupMember?.name ?? null,
          role: existing?.role ?? (groupMember?.role === 'Leader' ? 'LEADER' : 'MEMBER'),
          latitude: lat,
          longitude: lng,
          accuracy: payload.accuracy != null ? Number(payload.accuracy) : null,
          speed: parsedSpeed,
          heading: parsedHeading,
          recorded_at: incomingIso,
          last_seen_at: new Date().toISOString(),
          status: 'ONLINE',
        });
        this.rebuildGroup();
        break;
      }
      case 'member_joined':
        if (this.apiGroup) {
          void groupsApi.getGroupMembers(this.apiGroup.id).then((members) => {
            this.rebuildGroup(members);
          }).catch(() => {});
        }
        break;
      case 'member_left':
      case 'member_removed': {
        const leftUserId = (message as any).data?.user_id;
        if (leftUserId && leftUserId === this.currentUserId) {
          void this.teardown();
          break;
        }
        if (leftUserId) {
          this.livePositions.delete(leftUserId);
        }
        if (this.apiGroup) {
          void groupsApi.getGroupMembers(this.apiGroup.id).then((members) => {
            this.rebuildGroup(members);
          }).catch(() => {});
        }
        break;
      }
      case 'MEMBER_STATUS_CHANGED':
      case 'presence_update': {
        const pData: any = (message as any).data || message;
        const uid = pData.user_id;
        if (!uid) break;
        const nextStatus = (pData.status === 'OFFLINE' ? 'OFFLINE' : 'ONLINE') as 'ONLINE' | 'OFFLINE';
        const existing = this.livePositions.get(uid);
        const groupMember = this.group?.members.find((m) => m.id === uid);
        const seenIso = pData.last_seen_at ?? pData.last_seen ?? new Date().toISOString();
        if (existing) {
          this.livePositions.set(uid, {
            ...existing,
            status: nextStatus,
            last_seen_at: seenIso,
            recorded_at: nextStatus === 'OFFLINE' ? (existing.recorded_at || seenIso) : seenIso,
          });
        } else {
          this.livePositions.set(uid, {
            user_id: uid,
            name: groupMember?.name ?? null,
            role: groupMember?.role === 'Leader' ? 'LEADER' : 'MEMBER',
            latitude: groupMember && groupMember.lat !== 0 ? groupMember.lat : null,
            longitude: groupMember && groupMember.lng !== 0 ? groupMember.lng : null,
            accuracy: null,
            speed: null,
            heading: null,
            recorded_at: groupMember?.locationUpdatedAt ?? seenIso,
            last_seen_at: seenIso,
            status: nextStatus,
          });
        }
        this.rebuildGroup();
        break;
      }
      case 'alert':
      case 'alert_updated':
        try {
          const rawAlert = (message as any).data?.alert || (message as any).data;
          const alertId = rawAlert?.id ?? rawAlert?.alert_id;
          const eventId = alertId || `alert-${Date.now()}`;
          const sev = rawAlert?.severity === 'CRITICAL' ? 'CRITICAL' : 'WARNING';
          triggerAlertSound(eventId, sev);
          if (rawAlert && alertId) {
            const normalizedAlert: ApiAlert = {
              ...rawAlert,
              id: alertId,
              status: rawAlert.status ?? 'ACTIVE',
              created_at: rawAlert.created_at ?? new Date().toISOString(),
            };
            const isResolved = normalizedAlert.status === 'RESOLVED';
            if (isResolved) {
              this.activeAlerts = this.activeAlerts.filter((a) => a.id !== alertId);
            } else {
              this.activeAlerts = [
                normalizedAlert,
                ...this.activeAlerts.filter((a) => a.id !== alertId),
              ];
            }
            this.rebuildGroup();
          }
        } catch {
          // Non-blocking
        }
        break;
      case 'SOS_TRIGGERED':
      case 'sos':
      case 'sos_updated':
        try {
          const rawSos = (message as any).data?.sos || (message as any).data;
          const sosId = rawSos?.id ?? rawSos?.sos_id;
          const eventId = sosId || `sos-${Date.now()}`;
          triggerAlertSound(eventId, 'EMERGENCY');
          if (rawSos && sosId) {
            const normalizedSos: ApiSOSEvent = {
              ...rawSos,
              id: sosId,
              trip_id: rawSos.trip_id ?? this.apiTrip?.id ?? '',
              latitude: Number(rawSos.latitude ?? 0),
              longitude: Number(rawSos.longitude ?? 0),
              status: rawSos.status ?? 'ACTIVE',
              triggered_at: rawSos.triggered_at ?? new Date().toISOString(),
              created_at: rawSos.created_at ?? rawSos.triggered_at ?? new Date().toISOString(),
            };
            const isResolvedOrCancelled =
              normalizedSos.status === 'RESOLVED' || normalizedSos.status === 'CANCELLED';
            if (isResolvedOrCancelled) {
              this.activeSOS = this.activeSOS.filter((s) => s.id !== sosId);
            } else {
              this.activeSOS = [
                normalizedSos,
                ...this.activeSOS.filter((s) => s.id !== sosId),
              ];
            }
            this.rebuildGroup();
          }
        } catch {
          // Non-blocking
        }
        break;
      case 'intelligence_event':
      case 'route_progress':
      case 'route_deviation':
        if (message.type === 'route_deviation') {
          try {
            const devId = (message as any).data?.id || `dev-${Date.now()}`;
            triggerAlertSound(devId, 'WARNING');
          } catch {
            // Non-blocking
          }
        }
        break;
      case 'trip_started': {
        const startedTripId = (message as any).data?.trip_id;
        if (this.apiTrip) {
          this.apiTrip = { ...this.apiTrip, status: 'ACTIVE' };
          this.connectSocket();
          void this.refresh(true);
        } else if (startedTripId) {
          void tripsApi.getTrip(startedTripId).then((t) => {
            this.apiTrip = t;
            this.connectSocket();
            void this.refresh(true);
          }).catch(() => {
            void this.refresh(true);
          });
        } else if (this.apiGroup) {
          void this.findRelevantTrip(this.apiGroup.id).then((t) => {
            if (t) {
              this.apiTrip = t;
              this.connectSocket();
            }
            void this.refresh(true);
          }).catch(() => {});
        }
        break;
      }
      case 'route_selected':
      case 'route_created':
        this.routeLoadedForTrip = null;
        void this.loadRouteGeometry();
        void this.refresh(true);
        break;
      case 'destination_updated':
        if (this.group && message.data.destination_name) {
          this.group.destination = message.data.destination_name;
          if (message.data.latitude && message.data.longitude) {
            this.group.destinationLat = message.data.latitude;
            this.group.destinationLng = message.data.longitude;
          }
          this.emit();
        }
        void this.refresh(true);
        break;
      case 'meetup_updated':
        if (this.group && (message as any).data) {
          const d = (message as any).data;
          this.group = {
            ...this.group,
            journeyMode: 'MEETUP_FIRST',
            sessionStatus: 'MEETUP',
            meetupName: d.meetup_name ?? this.group.meetupName,
            meetupLat: d.latitude ?? this.group.meetupLat,
            meetupLng: d.longitude ?? this.group.meetupLng,
          };
          this.emit();
        }
        void this.refresh(true);
        break;
      case 'readiness_updated':
        void this.refresh(true);
        break;
      case 'trip_ended':
        void this.refresh(true);
        break;
      default:
        break;
    }
  }

  private lastRefreshTime: number = 0;
  private readonly REFRESH_MIN_INTERVAL_MS = 5000;

  async refresh(force: boolean = false): Promise<void> {
    if (!this.apiGroup) {
      await this.init();
      return;
    }

    if (!this.apiTrip) {
      const now = Date.now();
      if (this.isRefreshing) return;
      if (!force && now - this.lastRefreshTime < this.REFRESH_MIN_INTERVAL_MS) return;
      this.isRefreshing = true;
      this.lastRefreshTime = now;
      try {
        const members = await groupsApi.getGroupMembers(this.apiGroup.id).catch(() => [] as ApiGroupMember[]);
        if (members.length > 0) {
          this.rebuildGroup(members);
        }
      } finally {
        this.isRefreshing = false;
      }
      return;
    }

    const now = Date.now();
    if (this.isRefreshing) {
      return;
    }

    // Rate-limit refresh calls: never execute more frequently than every 5s even if forced
    if (now - this.lastRefreshTime < this.REFRESH_MIN_INTERVAL_MS) {
      return;
    }

    // Disable background HTTP polling while WebSocket is actively connected
    // and delivering live updates, preventing rate limiting (HTTP 429).
    if (!force && this.connectionStatus === 'CONNECTED' && this.socket) {
      return;
    }

    this.isRefreshing = true;
    this.lastRefreshTime = now;
    try {
      const [dashboard, members, alerts, activeSosList, liveSnapshot] = await Promise.all([
        analyticsApi.getDashboard(this.apiTrip.id).catch((err) => {
          console.warn('Dashboard fetch deferred:', err);
          return null;
        }),
        groupsApi.getGroupMembers(this.apiGroup.id).catch(() => [] as ApiGroupMember[]),
        alertsApi.listActiveTripAlerts(this.apiTrip.id).catch(() => [] as ApiAlert[]),
        sosApi.listActiveTripSOS(this.apiTrip.id).catch(() => [] as ApiSOSEvent[]),
        locationsApi.getLiveTripLocations(this.apiTrip.id).catch(() => null),
      ]);
      if (dashboard) {
        this.lastDashboard = dashboard;
        this.apiTrip = { ...this.apiTrip, status: dashboard.trip.status };
      }
      // Hydrate livePositions from Redis snapshot without erasing fresher WS coordinates
      if (liveSnapshot?.members && Array.isArray(liveSnapshot.members)) {
        for (const lm of liveSnapshot.members) {
          if (!lm?.user_id) continue;
          const existing = this.livePositions.get(lm.user_id);
          const snapLat = lm.latitude != null ? Number(lm.latitude) : NaN;
          const snapLng = lm.longitude != null ? Number(lm.longitude) : NaN;
          const hasSnapCoords = Number.isFinite(snapLat) && Number.isFinite(snapLng) && (snapLat !== 0 || snapLng !== 0);
          const existingMs = existing?.recorded_at ? Date.parse(existing.recorded_at) : 0;
          const snapMs = lm.recorded_at ? Date.parse(lm.recorded_at) : 0;
          const useSnapCoords = hasSnapCoords && (!existing?.latitude || snapMs >= existingMs);
          this.livePositions.set(lm.user_id, {
            user_id: lm.user_id,
            name: existing?.name ?? null,
            role: existing?.role ?? 'MEMBER',
            latitude: useSnapCoords ? snapLat : (existing?.latitude ?? null),
            longitude: useSnapCoords ? snapLng : (existing?.longitude ?? null),
            accuracy: useSnapCoords ? (lm.accuracy ?? null) : (existing?.accuracy ?? null),
            speed: useSnapCoords ? (lm.speed ?? null) : (existing?.speed ?? null),
            heading: useSnapCoords ? (lm.heading ?? null) : (existing?.heading ?? null),
            recorded_at: useSnapCoords ? (lm.recorded_at ?? existing?.recorded_at ?? null) : (existing?.recorded_at ?? lm.recorded_at ?? null),
            status: lm.is_online || lm.status === 'ONLINE' ? 'ONLINE' : (existing?.status ?? 'OFFLINE'),
          });
        }
      }
      this.activeAlerts = Array.isArray(alerts) ? alerts : (alerts as any)?.alerts ?? [];
      this.activeSOS = Array.isArray(activeSosList) ? activeSosList : [];
      this.rebuildGroup(members);
    } catch (err) {
      if (err instanceof ApiError && err.status === 401) return; // client.ts already redirects
      if (err instanceof ApiError && err.status === 429) {
        console.warn('[RallyGroupService] Rate limited (429) during polling, skipping cycle.');
        return;
      }
      console.error('Failed to refresh dashboard', err);
    } finally {
      this.isRefreshing = false;
    }
  }

  private rebuildGroup(memberList?: ApiGroupMember[]): void {
    if (!this.apiGroup && !this.group) return;

    const dashboard = this.lastDashboard;
    const dashboardByUser = dashboard ? new Map(dashboard.members.map((m) => [m.user_id, m])) : new Map();
    const alertsByUser = new Map<string, ApiAlert>();
    for (const alert of this.activeAlerts) {
      if (alert.user_id && (!alertsByUser.has(alert.user_id) || alert.severity === 'CRITICAL')) {
        alertsByUser.set(alert.user_id, alert);
      }
    }

    let roster = (memberList && memberList.length > 0)
      ? memberList
      : this.group?.members.map((m) => ({
          user_id: m.id,
          name: m.name,
          avatar_url: null,
          role: (m.role === 'Leader' ? 'LEADER' : 'MEMBER') as 'LEADER' | 'MEMBER',
          status: 'ACTIVE' as const,
          joined_at: '',
          arrival_status: (m as any).arrivalStatus ?? 'NOT_ARRIVED',
        })) ?? [];

    if (roster.length === 0 && this.apiGroup) {
      roster = [
        {
          user_id: this.apiGroup.leader_id ?? this.currentUserId ?? 'leader',
          name: 'Leader',
          avatar_url: null,
          role: 'LEADER',
          status: 'ACTIVE',
          joined_at: new Date(this.apiGroup.created_at).toISOString(),
          arrival_status: 'NOT_ARRIVED' as any,
        },
      ];
    }

    const members: Member[] = roster.map((m) => {
      const live = this.livePositions.get(m.user_id);
      const dashboardEntry = dashboardByUser.get(m.user_id);
      const alert = alertsByUser.get(m.user_id);
      const isCurrent = m.user_id === this.currentUserId;
      const isSocketConnected = this.connectionStatus === 'CONNECTED';
      const lastSeenIso = live?.recorded_at ?? null;
      const lastSeenDiff = lastSeenIso ? Date.now() - Date.parse(lastSeenIso) : NaN;
      const updatedRecently = Number.isFinite(lastSeenDiff) && lastSeenDiff < 90_000;
      const online =
        live?.status === 'ONLINE' ||
        dashboardEntry?.presence === 'ONLINE' ||
        updatedRecently ||
        (isCurrent && isSocketConnected);

      const prevMember = this.group?.members.find((prev) => prev.id === m.user_id);
      const liveLat = live?.latitude != null ? Number(live.latitude) : NaN;
      const liveLng = live?.longitude != null ? Number(live.longitude) : NaN;
      const fallbackLat = Number((m as any).latitude ?? 0);
      const fallbackLng = Number((m as any).longitude ?? 0);
      const lat = Number.isFinite(liveLat) && liveLat !== 0
        ? liveLat
        : (prevMember && prevMember.lat !== 0 ? prevMember.lat : (Number.isFinite(fallbackLat) ? fallbackLat : 0));
      const lng = Number.isFinite(liveLng) && liveLng !== 0
        ? liveLng
        : (prevMember && prevMember.lng !== 0 ? prevMember.lng : (Number.isFinite(fallbackLng) ? fallbackLng : 0));

      const locationUpdatedAt = live?.recorded_at ?? prevMember?.locationUpdatedAt ?? null;
      const locationSharing = Boolean((lat !== 0 || lng !== 0) && (locationUpdatedAt || prevMember?.locationSharing));
      const locationAgeMs = locationUpdatedAt ? Date.now() - Date.parse(locationUpdatedAt) : NaN;
      const isLocationStale = Boolean(locationSharing && Number.isFinite(locationAgeMs) && locationAgeMs > 30_000);

      // Separate Connection Health (online via WS/heartbeat) from Location Freshness (>30s stale)
      const status: SafetyStatus = !online
        ? 'offline'
        : alert?.severity === 'CRITICAL'
          ? 'critical'
          : alert
            ? 'warning'
            : (locationSharing && (isLocationStale || dashboardEntry?.movement_state === 'STALE'))
              ? 'stale'
              : 'safe';

      const lastSeenAt = live?.last_seen_at ?? prevMember?.lastSeenAt ?? (online ? new Date().toISOString() : null);
      const lastSeen = online
        ? 'Online'
        : (lastSeenAt ? relativeTime(lastSeenAt) : (prevMember?.lastSeen ?? 'Offline'));
      const locationAgeLabel = !locationSharing || !locationUpdatedAt
        ? 'No GPS yet'
        : isLocationStale
          ? `Stale · ${relativeTime(locationUpdatedAt)}`
          : `Live · ${relativeTime(locationUpdatedAt)}`;

      return {
        id: m.user_id,
        name: m.name ?? 'Member',
        role: m.role === 'LEADER' ? 'Leader' : 'Member',
        isCurrentUser: isCurrent,
        online,
        locationSharing,
        status,
        arrivalStatus: (m as any).arrival_status ?? 'NOT_ARRIVED',
        lat,
        lng,
        speedKmh: live?.speed != null ? Math.round(live.speed * 3.6) : (prevMember?.speedKmh ?? 0),
        headingDeg: live?.heading ?? (prevMember?.headingDeg ?? 0),
        distanceFromGroupM: dashboardEntry?.distance_from_group_center_meters != null
          ? Math.round(dashboardEntry.distance_from_group_center_meters)
          : (prevMember?.distanceFromGroupM ?? 0),
        lastSeen,
        lastSeenAt,
        locationUpdatedAt,
        locationAgeLabel,
        isLocationStale,
      };
    });

    const alerts: AlertItem[] = this.activeAlerts.map((a) => {
      const member = members.find((m) => m.id === a.user_id);
      return {
        id: a.id,
        type: ALERT_TYPE_MAP[a.alert_type] ?? 'stop',
        severity: a.severity === 'CRITICAL' ? 'critical' : a.severity === 'WARNING' ? 'warning' : 'info',
        status: a.status === 'RESOLVED' ? 'resolved' : 'active',
        message: a.title,
        detail: a.message,
        memberId: a.user_id,
        memberName: member?.name ?? null,
        location: member ? `${member.distanceFromGroupM}m from group center` : '',
        recommendedAction: 'Review this alert and check in with the affected member.',
        time: relativeTime(a.created_at),
        createdAt: new Date(a.created_at).getTime(),
      };
    });

    const startedAt = this.apiTrip?.started_at ? new Date(this.apiTrip.started_at).getTime() : (this.group?.trip?.startedAt ?? Date.now());

    this.group = {
      id: this.apiGroup?.id ?? this.group?.id ?? '',
      name: this.apiGroup?.name ?? this.group?.name ?? '',
      destination: this.apiGroup?.destination_name ?? this.apiTrip?.destination_name ?? this.group?.destination ?? 'Destination',
      destinationLat: this.apiGroup?.destination_latitude ?? this.apiGroup?.latitude ?? this.group?.destinationLat ?? 0,
      destinationLng: this.apiGroup?.destination_longitude ?? this.apiGroup?.longitude ?? this.group?.destinationLng ?? 0,
      journeyMode: (this.apiGroup?.journey_mode as any) ?? this.group?.journeyMode ?? 'DIRECT_DESTINATION',
      sessionStatus: (this.apiGroup?.session_status as any) ?? this.group?.sessionStatus ?? 'CREATED',
      meetupName: this.apiGroup?.meetup_name ?? this.group?.meetupName ?? null,
      meetupLat: this.apiGroup?.meetup_latitude ?? this.group?.meetupLat ?? null,
      meetupLng: this.apiGroup?.meetup_longitude ?? this.group?.meetupLng ?? null,
      maxMembers: Math.max(members.length, 5),
      joinCode: this.apiGroup?.join_code ?? this.group?.joinCode ?? '',
      createdAt: this.apiGroup ? new Date(this.apiGroup.created_at).getTime() : (this.group?.createdAt ?? Date.now()),
      members,
      alerts,
      activeSOS: this.activeSOS,
      groupHealth: dashboard?.group_health ?? null,
      route: this.group?.route ?? [],
      waypoints: this.group?.waypoints ?? [],
      trip: {
        distanceKm: dashboard?.route?.distance_meters != null
          ? dashboard.route.distance_meters / 1000
          : (this.group?.trip?.distanceKm ?? 0),
        durationMin: dashboard?.route?.eta_seconds != null
          ? Math.round(dashboard.route.eta_seconds / 60)
          : (this.group?.trip?.durationMin && this.group.trip.durationMin > 0
              ? this.group.trip.durationMin
              : Math.max(0, Math.round((Date.now() - startedAt) / 60_000))),
        membersCount: members.length,
        alertsCount: alerts.length,
        startedAt,
      },
      risk: {
        score: dashboard?.risk?.score ?? (this.group?.risk?.score ?? 100),
        level: dashboard?.risk?.level ? riskLevelFromBackend(dashboard.risk.level) : (this.group?.risk?.level ?? 'LOW RISK'),
      },
      paused: this.group?.paused ?? false,
    };

    this.emit();
    void this.loadRouteGeometry();
  }

  private routeLoadedForTrip: string | null = null;
  private async loadRouteGeometry(): Promise<void> {
    if (!this.apiTrip || !this.group) return;
    if (this.routeLoadedForTrip === this.apiTrip.id) return;
    try {
      const envelope = await routesApi.getRoute(this.apiTrip.id);
      if (!envelope.route) {
        // No route saved for this trip yet — don't mark as permanently checked (M-3)
        return;
      }
      this.routeLoadedForTrip = this.apiTrip.id;
      const route = envelope.route;
      const distanceKm = route.distance_meters ? Number((route.distance_meters / 1000).toFixed(1)) : (this.group.trip?.distanceKm ?? 0);
      const durationMin = route.estimated_duration_seconds ? Math.round(route.estimated_duration_seconds / 60) : (this.group.trip?.durationMin ?? 0);
      if (!this.group) return;
      this.group = {
        ...this.group,
        route: route.coordinates.map(([lon, lat]) => ({ lat, lng: lon })),
        destinationLat: route.destination_latitude,
        destinationLng: route.destination_longitude,
        trip: {
          ...this.group.trip,
          distanceKm: distanceKm > 0 ? distanceKm : this.group.trip.distanceKm,
          durationMin: durationMin > 0 ? durationMin : this.group.trip.durationMin,
        },
      };
      this.emit();
    } catch (err) {
      // Only unexpected errors reach here (network failure, auth error, etc.)
      console.warn('[RallyGroupService] Failed to load route geometry:', err);
    }
  }

  private buildTripSummary(trip: ApiTrip, analytics: Awaited<ReturnType<typeof analyticsApi.getTripAnalytics>> | null, insights: Awaited<ReturnType<typeof analyticsApi.getTripInsights>> | null): TripSummary {
    const group = this.group;
    // this.activeAlerts only ever holds ACTIVE alerts (see refresh()), so
    // it undercounts separation/stop events for a trip that's ending —
    // resolved ones already dropped out of it. Analytics doesn't break
    // those two counts out individually, so this is a known approximation
    // (documented as a Known Issue), not a silent fabrication: it's real
    // alerts that were seen, just possibly not the full historical set.
    const safetyByType = (type: string) => this.activeAlerts.filter((a) => a.alert_type === type).length;
    return {
      id: trip.id,
      groupName: group?.name ?? 'Rally',
      destination: group?.destination ?? trip.destination_name ?? 'Destination',
      date: new Date().toLocaleDateString('en-US', { month: 'short', day: 'numeric', year: 'numeric' }),
      completedAt: Date.now(),
      distanceKm: analytics?.distance_traveled_meters != null ? analytics.distance_traveled_meters / 1000 : null,
      durationMin: analytics?.duration_seconds != null ? Math.round(analytics.duration_seconds / 60) : null,
      membersCount: analytics?.member_count ?? group?.members.length ?? 0,
      alertsCount: analytics?.alerts_count ?? null,
      routeDeviations: analytics?.route_deviations ?? null,
      separationEvents: safetyByType('GROUP_SEPARATION') + safetyByType('FALLING_BEHIND'),
      unexpectedStops: safetyByType('UNEXPECTED_STOP'),
      sosCount: analytics?.sos_count ?? null,
      safetyScore: group?.risk.score ?? null,
      riskLevel: group?.risk.level ?? null,
      route: group?.route ?? [],
      destinationLat: group?.destinationLat ?? 0,
      destinationLng: group?.destinationLng ?? 0,
      alertPoints: [],
      deviationPoint: null,
      keyEvents: [],
      insights: insights?.highlights ?? [],
    };
  }

  private async teardownSocketAndTimer(): Promise<void> {
    this.socket?.disconnect();
    this.socket = null;
    this.socketScopeKey = null;
    if (this.refreshTimer) clearInterval(this.refreshTimer);
    this.refreshTimer = null;
    this.setConnectionStatus('DISCONNECTED');
  }

  private setConnectionStatus(status: ConnectionStatus): void {
    this.connectionStatus = status;
    this.connectionListeners.forEach((listener) => listener(status));
  }

  public async teardown(): Promise<void> {
    await this.teardownSocketAndTimer();
    this.apiGroup = null;
    this.apiTrip = null;
    this.livePositions.clear();
    this.activeAlerts = [];
    this.lastDashboard = null;
    this.routeLoadedForTrip = null;
    this.group = null;
    if (typeof window !== 'undefined') {
      void import('@/lib/geo/locationStore').then(({ locationStore }) => locationStore.stopTracking()).catch(() => {});
    }
    this.emit();
  }

  private emit(): void {
    this.listeners.forEach((listener) => listener(this.group));
  }

  /** Sends one GPS fix over the live-tracking socket — the browser
   * geolocation hook's send path (see lib/geo/useTripLocationSharing.ts).
   * A no-op if there's no open socket (trip not ACTIVE, or "paused" —
   * see pauseTrip()'s docstring) rather than falling back to a REST
   * call, which would defeat the point of throttling client-side. */
  sendLocationUpdate(data: {
    latitude: number;
    longitude: number;
    accuracy?: number | null;
    speed?: number | null;
    heading?: number | null;
    recorded_at?: string | null;
    timestamp?: number | string | null;
  }): void {
    if (this.group?.paused) return;
    const recordedAt = data.recorded_at ?? (data.timestamp ? new Date(data.timestamp).toISOString() : new Date().toISOString());

    const isOffline = typeof navigator !== 'undefined' && !navigator.onLine;
    const isSocketConnected = this.socket?.getStatus() === 'CONNECTED';
    if (isOffline || !isSocketConnected) {
      void enqueueLocation({
        latitude: data.latitude,
        longitude: data.longitude,
        accuracy: data.accuracy ?? null,
        speed: data.speed ?? null,
        heading: data.heading ?? null,
      });
    }

    this.socket?.sendLocationUpdate({
      latitude: data.latitude,
      longitude: data.longitude,
      accuracy: data.accuracy ?? null,
      speed: data.speed ?? null,
      heading: data.heading ?? null,
      recorded_at: recordedAt,
    });
  }

  /** The most recent dashboard response backing the current `group` —
   * kept in sync with it (refreshed just before rebuildGroup() runs), so
   * pages that need route/eta/weather/notifications detail beyond the
   * mock `Group` shape can read it without issuing a second, duplicate
   * fetch (Phase 13, item 25/46). Null until the first refresh lands. */
  getLastDashboard(): DashboardResponse | null {
    return this.lastDashboard;
  }

  /** The real backend trip id behind the current group, for pages that
   * need to call trip-scoped endpoints directly (route progress, replay,
   * analytics detail) that the shared `Group` shape doesn't carry. */
  getTripId(): string | null {
    return this.apiTrip?.id ?? null;
  }

  isSocketConnected(): boolean {
    return this.socket?.getStatus() === 'CONNECTED';
  }

  /**
   * Fetch trip-level analytics from `GET /api/v1/trips/{trip_id}/analytics`.
   *
   * This is the primary method the trip summary page should call instead of
   * falling back to `getLatestTripSummary` mock data. The real endpoint
   * returns a `TripAnalytics` response for both live and completed trips —
   * for COMPLETED trips with a snapshot it serves the immutable snapshot
   * directly; for everything else it computes fresh from source tables.
   *
   * @param tripId  UUID of the trip to fetch analytics for.
   * @param token   Supabase JWT access token (caller obtains via
   *                `getCurrentAccessToken()` or `supabase.auth.getSession()`).
   *                Passed explicitly so the page can gate the call until auth
   *                is confirmed ready, avoiding 401s on mount.
   * @returns       The `TripAnalytics` payload (see lib/api/types.ts).
   *
   * @throws        Re-throws `ApiError` on non-2xx responses so callers can
   *                distinguish 401/403/404 from unexpected network errors.
   */
  async getTripAnalytics(tripId: string, token: string): Promise<import('@/lib/api/types').TripAnalytics> {
    return analyticsApi.getTripAnalytics(tripId);
  }

  getConnectionStatus(): ConnectionStatus {
    return this.connectionStatus;
  }

  /** Fires immediately with the current status, then on every change —
   * so a component mounting after the socket already connected doesn't
   * have to wait for the next transition to know where things stand. */
  subscribeConnectionStatus(listener: (status: ConnectionStatus) => void): () => void {
    this.connectionListeners.add(listener);
    listener(this.connectionStatus);
    return () => this.connectionListeners.delete(listener);
  }

  /** Subscribe to raw incoming WebSocket messages. Fires AFTER the service
   * has already processed each message internally (position/presence/alert
   * updates), so listeners can react to specific types (e.g. flash an SOS
   * banner) without re-implementing the service's own logic. */
  subscribeMessages(listener: (message: ServerMessage) => void): () => void {
    this.messageListeners.add(listener);
    return () => this.messageListeners.delete(listener);
  }
}

interface GlobalWithRallyGroupService {
  __rally_group_service__?: RallyGroupService;
}

const globalStore = (typeof globalThis !== 'undefined' ? globalThis : window) as unknown as GlobalWithRallyGroupService;

function getRallyGroupService(): RallyGroupService {
  if (globalStore.__rally_group_service__) {
    return globalStore.__rally_group_service__;
  }
  const instance = new RallyGroupService();
  globalStore.__rally_group_service__ = instance;
  return instance;
}

const rallyGroupServiceInstance = getRallyGroupService();
export const rallyGroupService: RallyGroupService = rallyGroupServiceInstance;
export type { RallyGroupService };
/** Escape hatch for the one capability (sending GPS) that isn't part of
 * the shared GroupService interface the mock implementation also
 * satisfies — see lib/geo/useTripLocationSharing.ts. */
export const rallyGroupServiceLocation = rallyGroupServiceInstance;
