'use client';

import type { LocationData } from '@/types/location';
import type { LocationCreate } from '@/lib/api/types';
import { api } from '@/lib/api/client';
import { rallyGroupServiceLocation } from '@/lib/realtime/RallyGroupService';
import {
  enqueueLocation,
  getQueuedLocations,
  clearQueuedLocations,
} from '@/lib/offlineStore';

export type GpsStatus =
  | 'checking'
  | 'enabled'
  | 'disabled'
  | 'permission_denied'
  | 'unavailable'
  | 'timeout'
  | 'unsupported';

export type GeoErrorType =
  | 'permission_denied'
  | 'device_disabled'
  | 'position_unavailable'
  | 'timeout'
  | 'unsupported';

export interface LocationStoreState {
  location: LocationData | null;
  isTracking: boolean;
  gpsStatus: GpsStatus;
  error: string | null;
  errorType: GeoErrorType | null;
  permissionState: PermissionState | 'unsupported' | 'unknown';
  lastUpdatedAt: number | null;
}

const FAST_INTERVAL_MS = 2500;       // > 15 km/h (4.17 m/s) -> 2-3s
const NORMAL_INTERVAL_MS = 4500;     // 5–15 km/h (1.39–4.17 m/s) -> 4-5s
const STATIONARY_INTERVAL_MS = 12000; // < 5 km/h (< 1.39 m/s) -> 12-15s
const MIN_DISPLACEMENT_METERS = 5;
const MAX_ACCEPTABLE_ACCURACY_METERS = 500;

function haversineMeters(lat1: number, lon1: number, lat2: number, lon2: number): number {
  const R = 6_371_000;
  const dLat = ((lat2 - lat1) * Math.PI) / 180;
  const dLon = ((lon2 - lon1) * Math.PI) / 180;
  const a =
    Math.sin(dLat / 2) ** 2 +
    Math.cos((lat1 * Math.PI) / 180) *
      Math.cos((lat2 * Math.PI) / 180) *
      Math.sin(dLon / 2) ** 2;
  return 2 * R * Math.asin(Math.sqrt(a));
}

function getAdaptiveIntervalMs(speedMps: number | null | undefined): number {
  if (speedMps == null || !Number.isFinite(speedMps) || speedMps < 1.39) {
    return STATIONARY_INTERVAL_MS;
  }
  if (speedMps > 4.17) {
    return FAST_INTERVAL_MS;
  }
  return NORMAL_INTERVAL_MS;
}

class LocationStore {
  private state: LocationStoreState = {
    location: null,
    isTracking: false,
    gpsStatus: 'checking',
    error: null,
    errorType: null,
    permissionState: 'unknown',
    lastUpdatedAt: null,
  };

  private listeners = new Set<(state: LocationStoreState) => void>();
  private watchId: number | null = null;
  private initialized = false;
  private userStopped = false;
  private highAccuracy = true;
  private lastSentAt = 0;
  private lastSentCoords: { lat: number; lng: number } | null = null;
  private lastPositionTimestamp = 0;
  private isFlushing = false;

  getState(): LocationStoreState {
    return this.state;
  }

  subscribe(listener: (state: LocationStoreState) => void): () => void {
    this.listeners.add(listener);
    this.ensureInitialized();
    listener(this.state);
    return () => {
      this.listeners.delete(listener);
    };
  }

  private setState(partial: Partial<LocationStoreState>): void {
    this.state = { ...this.state, ...partial };
    this.listeners.forEach((l) => l(this.state));
  }

  private ensureInitialized(): void {
    if (this.initialized || typeof window === 'undefined') return;
    this.initialized = true;

    if (!('geolocation' in navigator)) {
      this.setState({
        permissionState: 'unsupported',
        gpsStatus: 'unsupported',
        errorType: 'unsupported',
        error: 'This browser does not support geolocation.',
      });
      return;
    }

    // Listen for online reconnect to flush queued locations
    window.addEventListener('online', () => {
      void this.flushQueuedLocations();
    });
    if (typeof document !== 'undefined') {
      document.addEventListener('visibilitychange', () => {
        if (document.visibilityState === 'visible') {
          void this.flushQueuedLocations();
          if (this.state.isTracking && !this.userStopped && 'geolocation' in navigator) {
            navigator.geolocation.getCurrentPosition(
              (pos) => this.handlePosition(pos),
              () => {},
              { enableHighAccuracy: this.highAccuracy, maximumAge: 3000, timeout: 10000 }
            );
          }
        }
      });
    }
    if (navigator.onLine) {
      void this.flushQueuedLocations();
    }

    // Check browser permission state (Chrome/Edge/Firefox; Safari may reject or omit)
    if ('permissions' in navigator && typeof navigator.permissions.query === 'function') {
      navigator.permissions
        .query({ name: 'geolocation' })
        .then((status) => {
          this.applyPermissionState(status.state);
          try {
            status.onchange = () => {
              this.applyPermissionState(status.state);
            };
          } catch {
            // Ignore Safari/older browser quirks
          }
        })
        .catch(() => {
          // Safari or restricted context — mark as disabled/prompt-ready until requested
          if (this.state.gpsStatus === 'checking') {
            this.setState({ gpsStatus: 'disabled', permissionState: 'unknown' });
          }
        });
    } else {
      this.setState({ gpsStatus: 'disabled', permissionState: 'unknown' });
    }
  }

  private applyPermissionState(perm: PermissionState): void {
    if (perm === 'granted') {
      this.setState({
        permissionState: 'granted',
        gpsStatus: this.state.errorType === 'position_unavailable' || this.state.errorType === 'timeout'
          ? this.state.gpsStatus
          : 'enabled',
        error: this.state.errorType === 'permission_denied' ? null : this.state.error,
        errorType: this.state.errorType === 'permission_denied' ? null : this.state.errorType,
      });
      if (!this.userStopped && !this.state.isTracking) {
        this.startTracking();
      }
    } else if (perm === 'denied') {
      this.clearWatch();
      this.setState({
        permissionState: 'denied',
        gpsStatus: 'permission_denied',
        isTracking: false,
        errorType: 'permission_denied',
        error: 'Location permission denied. Enable location access in your browser settings to share your location.',
      });
    } else {
      this.setState({
        permissionState: 'prompt',
        gpsStatus: this.state.isTracking ? 'checking' : 'disabled',
      });
    }
  }

  startTracking(): void {
    this.ensureInitialized();
    this.userStopped = false;

    if (typeof window === 'undefined' || !('geolocation' in navigator)) {
      this.setState({
        permissionState: 'unsupported',
        gpsStatus: 'unsupported',
        isTracking: false,
        errorType: 'unsupported',
        error: 'Your browser does not support location services required by RALLY.',
      });
      return;
    }

    if (this.watchId !== null) {
      if (!this.state.isTracking) {
        this.setState({ isTracking: true });
      }
      return;
    }

    this.highAccuracy = true;
    this.setState({
      isTracking: true,
      error: null,
      errorType: null,
      gpsStatus: this.state.permissionState === 'granted' ? 'enabled' : 'checking',
    });

    this.startWatch(true);
  }

  startTrackingIfAllowed(): void {
    this.ensureInitialized();
    if (this.userStopped || this.state.isTracking) return;
    if (this.state.permissionState === 'granted') {
      this.startTracking();
    }
  }

  private handlePosition(position: GeolocationPosition): void {
    const { latitude, longitude, accuracy, speed, heading } = position.coords;

    if (
      typeof latitude !== 'number' ||
      typeof longitude !== 'number' ||
      !Number.isFinite(latitude) ||
      !Number.isFinite(longitude) ||
      latitude < -90 ||
      latitude > 90 ||
      longitude < -180 ||
      longitude > 180 ||
      (latitude === 0 && longitude === 0)
    ) {
      return;
    }

    const fixTimestamp = position.timestamp || Date.now();
    // Ignore stale/out-of-order cached fixes older than our latest processed fix
    if (this.lastPositionTimestamp > 0 && fixTimestamp < this.lastPositionTimestamp) {
      return;
    }

    // Filter out noisy low-accuracy spikes when we already have a reasonably fresh accurate fix
    const prevLoc = this.state.location;
    const hasRecentAccurateFix =
      prevLoc != null &&
      this.state.lastUpdatedAt != null &&
      Date.now() - this.state.lastUpdatedAt < 60_000 &&
      (prevLoc.accuracy ?? 999) <= 150;
    if (typeof accuracy === 'number' && Number.isFinite(accuracy) && accuracy > MAX_ACCEPTABLE_ACCURACY_METERS && hasRecentAccurateFix) {
      return;
    }

    this.lastPositionTimestamp = fixTimestamp;

    const payload: LocationData = {
      latitude,
      longitude,
      accuracy,
      speed,
      heading,
      timestamp: fixTimestamp,
    };

    this.setState({
      location: payload,
      isTracking: true,
      gpsStatus: 'enabled',
      permissionState: 'granted',
      error: null,
      errorType: null,
      lastUpdatedAt: Date.now(),
    });

    this.dispatchLocationUpdate(payload);
  }

  private startWatch(enableHighAccuracy: boolean): void {
    this.clearWatch();
    if (typeof window === 'undefined' || !('geolocation' in navigator)) return;

    this.watchId = navigator.geolocation.watchPosition(
      (position) => this.handlePosition(position),
      (err) => {
        if (err.code === err.PERMISSION_DENIED) {
          this.clearWatch();
          this.setState({
            isTracking: false,
            permissionState: 'denied',
            gpsStatus: 'permission_denied',
            errorType: 'permission_denied',
            error: 'Location permission denied. Enable location access in your browser settings to share your location.',
          });
        } else if (err.code === err.POSITION_UNAVAILABLE) {
          if (enableHighAccuracy) {
            // Fallback to standard accuracy (Wi-Fi/network) on desktop Chrome/Safari
            this.highAccuracy = false;
            this.startWatch(false);
          }
          this.setState({
            gpsStatus: 'unavailable',
            errorType: 'position_unavailable',
            error: 'Location unavailable. Please check that device location services are enabled.',
          });
        } else if (err.code === err.TIMEOUT) {
          if (enableHighAccuracy) {
            this.highAccuracy = false;
            this.startWatch(false);
          }
          this.setState({
            gpsStatus: 'timeout',
            errorType: 'timeout',
            error: 'Location request timed out. Retrying...',
          });
        }
      },
      {
        enableHighAccuracy,
        maximumAge: enableHighAccuracy ? 0 : 15000,
        timeout: enableHighAccuracy ? 15000 : 25000,
      }
    );
  }

  private dispatchLocationUpdate(loc: LocationData): void {
    const now = Date.now();
    const elapsedMs = now - this.lastSentAt;
    const minIntervalMs = getAdaptiveIntervalMs(loc.speed);
    const movedMeters = this.lastSentCoords
      ? haversineMeters(this.lastSentCoords.lat, this.lastSentCoords.lng, loc.latitude, loc.longitude)
      : Infinity;

    // Adaptive GPS sampling + 5m displacement filter (bypass only on initial fix or >30s heartbeat)
    if (this.lastSentCoords) {
      if (elapsedMs < minIntervalMs) {
        return;
      }
      if (movedMeters < MIN_DISPLACEMENT_METERS && elapsedMs < 30_000) {
        return;
      }
    }

    this.lastSentAt = now;
    this.lastSentCoords = { lat: loc.latitude, lng: loc.longitude };

    try {
      rallyGroupServiceLocation.updateMyPosition(
        loc.latitude,
        loc.longitude,
        loc.speed,
        loc.heading,
        loc.accuracy
      );
    } catch {
      // Service might not be attached to a group yet
    }

    const isSocketOpen = rallyGroupServiceLocation.isSocketConnected();
    const isOnline = typeof navigator !== 'undefined' && navigator.onLine;
    const tripId = rallyGroupServiceLocation.getTripId();

    if (!isSocketOpen && tripId) {
      const locationPayload: LocationCreate = {
        latitude: loc.latitude,
        longitude: loc.longitude,
        accuracy: loc.accuracy ?? null,
        speed: loc.speed ?? null,
        heading: loc.heading ?? null,
        recorded_at: new Date(loc.timestamp).toISOString(),
      };

      if (!isOnline) {
        void enqueueLocation(locationPayload);
      } else {
        void api.post(`/trips/${tripId}/locations`, locationPayload).catch(() => {
          void enqueueLocation(locationPayload);
        });
      }
    }
  }

  stopTracking(): void {
    this.userStopped = true;
    this.clearWatch();
    this.setState({
      isTracking: false,
      gpsStatus: this.state.permissionState === 'granted' ? 'enabled' : 'disabled',
      error: null,
      errorType: null,
    });
  }

  private clearWatch(): void {
    if (this.watchId !== null && typeof window !== 'undefined' && 'geolocation' in navigator) {
      navigator.geolocation.clearWatch(this.watchId);
      this.watchId = null;
    }
  }

  async flushQueuedLocations(): Promise<void> {
    if (this.isFlushing) return;
    if (typeof navigator !== 'undefined' && !navigator.onLine) return;

    this.isFlushing = true;
    try {
      const queued = await getQueuedLocations();
      if (!queued || queued.length === 0) return;

      const tripId = rallyGroupServiceLocation.getTripId();
      if (!tripId) return;

      const batchEndpoint = `/trips/${tripId}/locations/batch`;
      const singleEndpoint = `/trips/${tripId}/locations`;

      let success = false;
      try {
        await api.post(batchEndpoint, { locations: queued });
        success = true;
      } catch {
        try {
          for (const item of queued) {
            await api.post(singleEndpoint, {
              latitude: item.latitude,
              longitude: item.longitude,
              accuracy: item.accuracy ?? null,
              speed: item.speed ?? null,
              heading: item.heading ?? null,
              recorded_at: item.recorded_at ?? null,
            });
          }
          success = true;
        } catch {
          // Will retry on next online event
        }
      }

      if (success) {
        await clearQueuedLocations();
      }
    } finally {
      this.isFlushing = false;
    }
  }
}

export const locationStore = new LocationStore();

