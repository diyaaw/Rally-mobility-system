'use client';

import { useState, useEffect, useCallback } from 'react';
import type { LocationQuality } from '../types/location';
import {
  locationStore,
  type GpsStatus,
  type GeoErrorType,
  type LocationStoreState,
} from '@/lib/geo/locationStore';

export type { GpsStatus, GeoErrorType };

export function useLocation(autoStart: boolean = true) {
  const [state, setState] = useState<LocationStoreState>(() => locationStore.getState());

  useEffect(() => {
    const unsub = locationStore.subscribe(setState);
    if (autoStart && locationStore.getState().permissionState === 'granted' && !locationStore.getState().isTracking) {
      locationStore.startTracking();
    }
    return unsub;
  }, [autoStart]);

  const startTracking = useCallback(() => {
    locationStore.startTracking();
  }, []);

  const stopTracking = useCallback(() => {
    locationStore.stopTracking();
  }, []);

  return {
    location: state.location,
    isTracking: state.isTracking,
    gpsStatus: state.gpsStatus,
    error: state.error,
    errorType: state.errorType,
    permissionState: state.permissionState,
    lastUpdatedAt: state.lastUpdatedAt,
    startTracking,
    stopTracking,
  };
}

export function getLocationQuality(accuracy: number | undefined): LocationQuality {
  if (!accuracy) return 'Poor';
  if (accuracy <= 15) return 'Excellent';
  if (accuracy <= 50) return 'Good';
  if (accuracy <= 100) return 'Fair';
  return 'Poor';
}
