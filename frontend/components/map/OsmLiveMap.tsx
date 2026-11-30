'use client';

/**
 * OsmLiveMap – Interactive Leaflet / OpenStreetMap implementation for RALLY.
 *
 * Supports both Light and Dark themes dynamically using high-contrast Esri
 * Canvas tiles (World Light Gray and World Dark Gray).
 */

import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { useRouter } from 'next/navigation';
import {
  LocateFixed,
  Plus,
  Minus,
  Maximize,
  Route as RouteIcon,
  MapPin,
  X,
} from 'lucide-react';
import type { AlertItem, Group } from '@/lib/mock/types';
import type { MeetupCandidateRecommendation } from '@/lib/api/types';
import { STATUS_STYLE } from '@/components/dashboard/status';
import { rallyGroupService } from '@/lib/realtime/RallyGroupService';
import type { ServerMessage } from '@/lib/ws/types';
import { useTheme } from '@/lib/theme/ThemeProvider';
import { calculateRoute } from '@/lib/services/routing';
import { useLocation } from '@/hooks/useLocation';

import 'leaflet/dist/leaflet.css';

interface RouteAlt {
  id: string;
  coordinates: { lat: number; lng: number }[];
  selected: boolean;
}

export interface OsmLiveMapProps {
  group?: Group;
  showStart?: boolean;
  alerts?: AlertItem[];
  route?: Array<{ lat: number; lng: number }> | Array<[number, number]> | null;
  routeAlternatives?: RouteAlt[];
  onRouteSelect?: (id: string) => void;
  customDestination?: { lat: number; lng: number; name: string };
  waypoints?: Array<{ name?: string; lat: number; lng: number; order?: number }>;
  meetupCandidates?: MeetupCandidateRecommendation[];
  selectedMeetupId?: string | null;
  showNoRoutePrompt?: boolean;
  onSetDestination?: () => void;
  deviceLoc?: { lat: number; lng: number } | null;
}

export default function OsmLiveMap({
  group,
  showStart = false,
  alerts,
  route,
  routeAlternatives,
  onRouteSelect,
  customDestination,
  waypoints,
  meetupCandidates,
  selectedMeetupId,
  showNoRoutePrompt,
  onSetDestination,
  deviceLoc: propDeviceLoc,
}: OsmLiveMapProps) {
  const router = useRouter();
  const { resolvedTheme } = useTheme();
  const mapContainerRef = useRef<HTMLDivElement | null>(null);
  const mapInstanceRef = useRef<any>(null);
  const [L, setL] = useState<any>(null);
  const [showRoute, setShowRoute] = useState(true);
  const [showInfoBanner, setShowInfoBanner] = useState(true);

  // Markers and layers refs for clean Leaflet lifecycle updates
  const tilesLayerRef = useRef<any>(null);
  const markersLayerRef = useRef<any>(null);
  const memberMarkersLayerRef = useRef<any>(null);
  const memberTrailsLayerRef = useRef<any>(null);
  const memberMarkersRef = useRef<Map<string, any>>(new Map());
  const memberCirclesRef = useRef<Map<string, any>>(new Map());
  const memberTrailPolylinesRef = useRef<Map<string, any>>(new Map());
  const memberTrailsRef = useRef<Map<string, [number, number][]>>(new Map());
  const memberAnimRef = useRef<
    Map<string, { currentLat: number; currentLng: number; targetLat: number; targetLng: number }>
  >(new Map());
  const polylinesLayerRef = useRef<any>(null);
  const [nowMs, setNowMs] = useState<number>(() => Date.now());

  // Refresh staleness clock every 5s so >45s outdated members show the badge promptly
  useEffect(() => {
    const timer = setInterval(() => setNowMs(Date.now()), 5000);
    return () => clearInterval(timer);
  }, []);

  const isLight = resolvedTheme === 'light';

  // ── Shared single-source device location ─────────────────────────────────
  const { location: storeLocation } = useLocation(false);
  const storeDeviceLoc = useMemo(
    () => (storeLocation ? { lat: storeLocation.latitude, lng: storeLocation.longitude } : null),
    [storeLocation]
  );

  const deviceLoc = propDeviceLoc || storeDeviceLoc;

  // ── Real-time member locations & socket updates ───────────────────────────
  const [livePositions, setLivePositions] = useState<
    Map<string, { lat: number; lng: number; speedKmh?: number; headingDeg?: number; updatedAt: number }>
  >(() => {
    const init = new Map<string, { lat: number; lng: number; speedKmh?: number; headingDeg?: number; updatedAt: number }>();
    if (group?.members) {
      for (const m of group.members) {
        if (m.lat && m.lng && (m.lat !== 0 || m.lng !== 0)) {
          init.set(m.id, {
            lat: m.lat,
            lng: m.lng,
            speedKmh: m.speedKmh,
            headingDeg: m.headingDeg,
            updatedAt: Date.now(),
          });
        }
      }
    }
    return init;
  });

  useEffect(() => {
    const unsubMessages = rallyGroupService.subscribeMessages((msg: ServerMessage) => {
      try {
        if (msg.type === 'trip_state') {
          const members = (msg as any).data?.members || [];
          setLivePositions((prev) => {
            const next = new Map(prev);
            for (const m of members) {
              const lat = Number(m.latitude);
              const lng = Number(m.longitude);
              if (Number.isFinite(lat) && Number.isFinite(lng) && (lat !== 0 || lng !== 0)) {
                const rawSpd = m.speed_m_s ?? m.speed;
                const rawHdg = m.heading_deg ?? m.heading;
                const tsMs = m.updated_at || m.recorded_at ? Date.parse(m.updated_at || m.recorded_at) : NaN;
                next.set(m.user_id, {
                  lat,
                  lng,
                  speedKmh: rawSpd != null && Number.isFinite(Number(rawSpd)) ? Math.round(Number(rawSpd) * 3.6) : undefined,
                  headingDeg: rawHdg != null && Number.isFinite(Number(rawHdg)) ? Number(rawHdg) : undefined,
                  updatedAt: Number.isFinite(tsMs) ? tsMs : Date.now(),
                });
              }
            }
            return next;
          });
        } else if (msg.type === 'location_update') {
          const payload: any = (msg as any).data || msg;
          const userId = payload.user_id || payload.userId;
          if (!userId) return;

          const lat = typeof payload.latitude === 'number' ? payload.latitude : parseFloat(payload.latitude);
          const lng = typeof payload.longitude === 'number' ? payload.longitude : parseFloat(payload.longitude);

          if (
            !Number.isFinite(lat) ||
            !Number.isFinite(lng) ||
            (lat === 0 && lng === 0) ||
            lat < -90 ||
            lat > 90 ||
            lng < -180 ||
            lng > 180
          ) {
            return;
          }

          const rawSpd = payload.speed_m_s ?? payload.speed;
          const rawSpeed = rawSpd != null ? Number(rawSpd) : undefined;
          const rawHdg = payload.heading_deg ?? payload.heading;
          const rawHeading = rawHdg != null ? Number(rawHdg) : undefined;
          const tsMs = payload.updated_at || payload.recorded_at ? Date.parse(payload.updated_at || payload.recorded_at) : NaN;

          setLivePositions((prev) => {
            const next = new Map(prev);
            next.set(userId, {
              lat,
              lng,
              speedKmh: rawSpeed != null && Number.isFinite(rawSpeed) ? Math.round(rawSpeed * 3.6) : undefined,
              headingDeg: rawHeading != null && Number.isFinite(rawHeading) ? rawHeading : undefined,
              updatedAt: Number.isFinite(tsMs) ? tsMs : Date.now(),
            });
            return next;
          });
        }
      } catch (err) {
        console.warn('OsmLiveMap: location parse error:', err);
      }
    });

    return () => {
      unsubMessages();
    };
  }, []);

  const [autoRoute, setAutoRoute] = useState<{ lat: number; lng: number }[]>([]);

  // ── Route alternatives calculation ────────────────────────────────────────
  const effectiveRouteAlts = useMemo<RouteAlt[]>(() => {
    if (routeAlternatives && routeAlternatives.length > 0) {
      return routeAlternatives;
    }
    if (route && Array.isArray(route) && route.length > 0) {
      const coords: { lat: number; lng: number }[] = route.map((pt: any) => {
        if (Array.isArray(pt)) {
          return { lat: pt[0], lng: pt[1] };
        }
        return { lat: pt.lat, lng: pt.lng };
      });
      return [{ id: 'active', coordinates: coords, selected: true }];
    }
    if (group?.route && Array.isArray(group.route) && group.route.length > 0) {
      return [{ id: 'active', coordinates: group.route, selected: true }];
    }
    if (autoRoute.length > 0) {
      return [{ id: 'auto', coordinates: autoRoute, selected: true }];
    }
    return [];
  }, [routeAlternatives, route, group?.route, autoRoute]);

  const hasRoute = effectiveRouteAlts.length > 0;
  const shouldShowNoRoutePrompt = showNoRoutePrompt && !hasRoute;

  // ── Valid members calculation ─────────────────────────────────────────────
  const effectiveMembers = useMemo(() => {
    const raw = group?.members ?? [];
    return raw
      .map((m) => {
        const live = livePositions.get(m.id);
        if (live) {
          return {
            ...m,
            lat: live.lat,
            lng: live.lng,
            speedKmh: live.speedKmh ?? m.speedKmh,
            headingDeg: live.headingDeg ?? m.headingDeg,
          };
        }
        return m;
      })
      .filter(
        (m) =>
          typeof m.lat === 'number' &&
          typeof m.lng === 'number' &&
          Number.isFinite(m.lat) &&
          Number.isFinite(m.lng) &&
          (m.lat !== 0 || m.lng !== 0) &&
          m.lat >= -90 &&
          m.lat <= 90 &&
          m.lng >= -180 &&
          m.lng <= 180
      );
  }, [group?.members, livePositions]);

  const destLat = customDestination ? customDestination.lat : (group?.destinationLat ?? 0);
  const destLng = customDestination ? customDestination.lng : (group?.destinationLng ?? 0);
  const destName = customDestination ? customDestination.name : (group?.destination ?? 'Destination');
  const hasDestination = (destLat !== 0 || destLng !== 0) && Number.isFinite(destLat) && Number.isFinite(destLng);

  // ── Center coordinate ─────────────────────────────────────────────────────
  const center: [number, number] = useMemo(() => {
    if (deviceLoc) return [deviceLoc.lat, deviceLoc.lng];
    if (effectiveMembers.length > 0) {
      return [
        effectiveMembers.reduce((s, m) => s + m.lat, 0) / effectiveMembers.length,
        effectiveMembers.reduce((s, m) => s + m.lng, 0) / effectiveMembers.length,
      ];
    }
    if (hasDestination) return [destLat, destLng];
    return [32.3166, 77.1578];
  }, [deviceLoc, effectiveMembers, hasDestination, destLat, destLng]);

  // ── Auto-calculate road route when destination is present but no route exists ──
  useEffect(() => {
    if (routeAlternatives && routeAlternatives.length > 0) return;
    if (route && Array.isArray(route) && route.length > 0) return;
    if (group?.route && Array.isArray(group.route) && group.route.length > 0) return;
    if (!hasDestination) return;

    const startPt = deviceLoc
      ? { lat: deviceLoc.lat, lng: deviceLoc.lng }
      : (effectiveMembers[0] ? { lat: effectiveMembers[0].lat, lng: effectiveMembers[0].lng } : null);

    if (!startPt || (startPt.lat === 0 && startPt.lng === 0)) return;

    const destPt = { lat: destLat, lng: destLng };
    const effectiveWps = waypoints && waypoints.length > 0 ? waypoints : (group?.waypoints ?? []);
    const intermediates = effectiveWps
      .filter((w) => w.lat && w.lng && (w.lat !== 0 || w.lng !== 0))
      .map((w) => ({ lat: w.lat, lng: w.lng }));

    let cancelled = false;
    calculateRoute(startPt, destPt, intermediates.length > 0 ? intermediates : undefined)
      .then((routes) => {
        if (!cancelled && routes.length > 0) {
          const rec = routes.find((r) => r.isRecommended) || routes[0];
          setAutoRoute(rec.coordinates);
        }
      })
      .catch((err) => {
        console.warn('OsmLiveMap: auto route calculation error:', err);
      });

    return () => {
      cancelled = true;
    };
  }, [hasDestination, destLat, destLng, deviceLoc, effectiveMembers, waypoints, group?.waypoints, routeAlternatives, route, group?.route]);

  // ── Import Leaflet on client mount ─────────────────────────────────────────
  useEffect(() => {
    let active = true;
    import('leaflet').then((mod) => {
      if (active) setL(mod.default || mod);
    });
    return () => {
      active = false;
    };
  }, []);

  // ── Initialize Leaflet Map Instance ────────────────────────────────────────
  useEffect(() => {
    if (!L || !mapContainerRef.current || mapInstanceRef.current) return;

    const map = L.map(mapContainerRef.current, {
      center,
      zoom: 14,
      zoomControl: false,
      attributionControl: false,
    });

    // Attribution control
    L.control
      .attribution({
        prefix: '<a href="https://leafletjs.com" target="_blank" style="color:#64748b;">Leaflet</a> | &copy; <a href="https://www.openstreetmap.org/copyright" style="color:#64748b;">OSM</a>',
        position: 'bottomright',
      })
      .addTo(map);

    // Layer groups
    const tilesLayer = L.layerGroup().addTo(map);
    const polylinesLayer = L.layerGroup().addTo(map);
    const memberTrailsLayer = L.layerGroup().addTo(map);
    const markersLayer = L.layerGroup().addTo(map);
    const memberMarkersLayer = L.layerGroup().addTo(map);

    tilesLayerRef.current = tilesLayer;
    polylinesLayerRef.current = polylinesLayer;
    memberTrailsLayerRef.current = memberTrailsLayer;
    markersLayerRef.current = markersLayer;
    memberMarkersLayerRef.current = memberMarkersLayer;
    mapInstanceRef.current = map;

    const currentMemberMarkers = memberMarkersRef.current;
    const currentMemberCircles = memberCirclesRef.current;
    const currentTrailPolylines = memberTrailPolylinesRef.current;
    const currentTrails = memberTrailsRef.current;

    return () => {
      currentMemberMarkers.clear();
      currentMemberCircles.clear();
      currentTrailPolylines.clear();
      currentTrails.clear();
      map.remove();
      mapInstanceRef.current = null;
      tilesLayerRef.current = null;
      polylinesLayerRef.current = null;
      memberTrailsLayerRef.current = null;
      markersLayerRef.current = null;
      memberMarkersLayerRef.current = null;
    };
  }, [L]); // eslint-disable-line react-hooks/exhaustive-deps

  // ── Update Tiles on Theme Change ───────────────────────────────────────────
  useEffect(() => {
    if (!L || !mapInstanceRef.current || !tilesLayerRef.current) return;

    tilesLayerRef.current.clearLayers();
    const variant = isLight ? 'Light' : 'Dark';

    L.tileLayer(
      `https://server.arcgisonline.com/ArcGIS/rest/services/Canvas/World_${variant}_Gray_Base/MapServer/tile/{z}/{y}/{x}`,
      {
        maxZoom: 16,
        attribution: '&copy; Esri &mdash; OpenStreetMap contributors',
      }
    ).addTo(tilesLayerRef.current);

    L.tileLayer(
      `https://server.arcgisonline.com/ArcGIS/rest/services/Canvas/World_${variant}_Gray_Reference/MapServer/tile/{z}/{y}/{x}`,
      {
        maxZoom: 16,
      }
    ).addTo(tilesLayerRef.current);
  }, [L, isLight]);

  // ── Render Polylines ───────────────────────────────────────────────────────
  useEffect(() => {
    if (!L || !mapInstanceRef.current || !polylinesLayerRef.current) return;

    polylinesLayerRef.current.clearLayers();

    if (!showRoute || effectiveRouteAlts.length === 0) return;

    effectiveRouteAlts.forEach((alt) => {
      const latlngs = alt.coordinates.map((pt) => [pt.lat, pt.lng]);
      if (latlngs.length < 2) return;

      const polyline = L.polyline(latlngs, {
        color: alt.selected ? '#00C2FF' : (isLight ? '#94A3B8' : '#4B5563'),
        weight: alt.selected ? 5 : 4,
        opacity: alt.selected ? 0.95 : 0.6,
        dashArray: alt.selected ? undefined : '6, 8',
      });

      if (onRouteSelect) {
        polyline.on('click', () => onRouteSelect(alt.id));
      }

      polyline.addTo(polylinesLayerRef.current);
    });
  }, [L, showRoute, effectiveRouteAlts, onRouteSelect, isLight]);

  // ── Render Markers ────────────────────────────────────────────────────────
  useEffect(() => {
    if (!L || !mapInstanceRef.current || !markersLayerRef.current) return;

    markersLayerRef.current.clearLayers();

    const popupBg = isLight ? '#FFFFFF' : '#0F172A';
    const popupText = isLight ? '#0F172A' : '#F8FAFC';
    const popupSub = isLight ? '#64748B' : '#94A3B8';
    const popupBorder = isLight ? '#E2E8F0' : 'rgba(255,255,255,0.12)';

    // 1. Destination Marker
    if (hasDestination) {
      const destIcon = L.divIcon({
        className: 'rally-dest-marker',
        html: `
          <div style="position:relative;width:34px;height:34px;display:flex;align-items:center;justify-content:center;">
            <div style="width:16px;height:16px;border-radius:4px;background:#00C2FF;transform:rotate(45deg);box-shadow:0 0 14px rgba(0,194,255,0.9);border:2px solid #ffffff;"></div>
          </div>
        `,
        iconSize: [34, 34],
        iconAnchor: [17, 17],
      });

      const destMarker = L.marker([destLat, destLng], { icon: destIcon }).addTo(markersLayerRef.current);
      destMarker.bindPopup(`
        <div style="background:${popupBg};color:${popupText};padding:6px 10px;border-radius:8px;font-family:sans-serif;box-shadow:0 4px 14px rgba(0,0,0,0.12);border:1px solid ${popupBorder};">
          <div style="font-weight:700;font-size:12px;color:#00C2FF;">${destName}</div>
          <div style="font-size:11px;color:${popupSub};">Trip Destination</div>
        </div>
      `);
    }

    // 1b. Common Meetup Marker (visually distinct from destination)
    const meetupLat = group?.meetupLat ?? 0;
    const meetupLng = group?.meetupLng ?? 0;
    const meetupName = group?.meetupName || 'Meetup Point';
    const hasMeetup = meetupLat !== 0 && meetupLng !== 0;

    if (hasMeetup) {
      const meetupIcon = L.divIcon({
        className: 'rally-meetup-marker',
        html: `
          <div style="position:relative;width:32px;height:32px;display:flex;align-items:center;justify-content:center;">
            <div style="position:absolute;width:100%;height:100%;border-radius:50%;background:#F59E0B;opacity:0.3;animation:pulse 2s infinite;"></div>
            <div style="width:24px;height:24px;border-radius:50%;background:#F59E0B;border:2px solid #ffffff;box-shadow:0 0 14px rgba(245,158,11,0.9);display:flex;align-items:center;justify-content:center;color:#000;font-size:11px;font-weight:900;">🚩</div>
          </div>
        `,
        iconSize: [32, 32],
        iconAnchor: [16, 16],
      });

      const meetupMarker = L.marker([meetupLat, meetupLng], { icon: meetupIcon }).addTo(markersLayerRef.current);
      meetupMarker.bindPopup(`
        <div style="background:${popupBg};color:${popupText};padding:6px 10px;border-radius:8px;font-family:sans-serif;box-shadow:0 4px 14px rgba(0,0,0,0.12);border:1px solid ${popupBorder};">
          <div style="font-weight:700;font-size:12px;color:#F59E0B;">🚩 ${meetupName}</div>
          <div style="font-size:11px;color:${popupSub};">Common Meetup Point</div>
        </div>
      `);
    }

    // 1c. AI Meetup Candidate Markers
    (meetupCandidates ?? []).forEach((cand, idx) => {
      const isSel = cand.id === selectedMeetupId;
      const bg = isSel ? '#34D399' : '#FBBF24';
      const candIcon = L.divIcon({
        className: 'rally-meetup-cand',
        html: `
          <div style="width:28px;height:28px;border-radius:50%;background:${bg};color:#000;font-weight:800;font-size:12px;display:flex;align-items:center;justify-content:center;border:2px solid #fff;box-shadow:0 2px 10px rgba(0,0,0,0.4);">
            ${idx + 1}
          </div>
        `,
        iconSize: [28, 28],
        iconAnchor: [14, 14],
      });
      const marker = L.marker([cand.latitude, cand.longitude], { icon: candIcon }).addTo(markersLayerRef.current);
      marker.bindPopup(`
        <div style="background:${popupBg};color:${popupText};padding:6px 10px;border-radius:8px;font-family:sans-serif;border:1px solid ${popupBorder};">
          <div style="font-weight:700;font-size:12px;">#${idx + 1} ${cand.name}</div>
          <div style="font-size:11px;color:${popupSub};">${cand.address}</div>
        </div>
      `);
    });

    // 2. Start Marker
    if (showStart && effectiveRouteAlts[0]?.coordinates?.[0]) {
      const startPt = effectiveRouteAlts[0].coordinates[0];
      const startIcon = L.divIcon({
        className: 'rally-start-marker',
        html: `
          <div style="position:relative;width:28px;height:28px;display:flex;align-items:center;justify-content:center;">
            <div style="width:14px;height:14px;border-radius:50%;background:#10B981;border:2px solid #ffffff;box-shadow:0 0 12px rgba(16,185,129,0.9);"></div>
          </div>
        `,
        iconSize: [28, 28],
        iconAnchor: [14, 14],
      });

      const startMarker = L.marker([startPt.lat, startPt.lng], { icon: startIcon }).addTo(markersLayerRef.current);
      startMarker.bindPopup(`
        <div style="background:${popupBg};color:${popupText};padding:6px 10px;border-radius:8px;font-family:sans-serif;box-shadow:0 4px 14px rgba(0,0,0,0.12);border:1px solid ${popupBorder};">
          <div style="font-weight:700;font-size:12px;color:#10B981;">Trip Origin</div>
        </div>
      `);
    }

    // 2b. Intermediate Waypoint Markers (Stops)
    const effectiveWaypoints = waypoints && waypoints.length > 0
      ? waypoints
      : (group?.waypoints ?? []);

    effectiveWaypoints.forEach((wp, idx) => {
      if (!wp.lat || !wp.lng || (wp.lat === 0 && wp.lng === 0)) return;
      const stopNumber = wp.order ?? (idx + 1);
      const stopIcon = L.divIcon({
        className: 'rally-stop-marker',
        html: `
          <div style="position:relative;width:34px;height:34px;display:flex;align-items:center;justify-content:center;">
            <div style="width:22px;height:22px;border-radius:50%;background:#00C2FF;border:2px solid #ffffff;box-shadow:0 0 10px rgba(0,194,255,0.8);display:flex;align-items:center;justify-content:center;color:#000;font-size:11px;font-weight:900;">
              ${stopNumber}
            </div>
            <div style="position:absolute;bottom:-14px;left:50%;transform:translateX(-50%);font-size:9px;font-weight:800;color:#00C2FF;background:${isLight ? '#FFFFFF' : '#0F172A'};padding:1px 4px;border-radius:3px;border:1px solid #00C2FF;letter-spacing:0.02em;white-space:nowrap;box-shadow:0 1px 3px rgba(0,0,0,0.2);">
              Stop ${stopNumber}: ${(wp.name || 'Stop').split(',')[0]}
            </div>
          </div>
        `,
        iconSize: [34, 34],
        iconAnchor: [17, 17],
      });

      const stopMarker = L.marker([wp.lat, wp.lng], { icon: stopIcon }).addTo(markersLayerRef.current);
      stopMarker.bindPopup(`
        <div style="background:${popupBg};color:${popupText};padding:6px 10px;border-radius:8px;font-family:sans-serif;box-shadow:0 4px 14px rgba(0,0,0,0.12);border:1px solid ${popupBorder};">
          <div style="font-weight:700;font-size:12px;color:#00C2FF;">Stop ${stopNumber}: ${wp.name || 'Intermediate Stop'}</div>
          <div style="font-size:11px;color:${popupSub};">Waypoint along route</div>
        </div>
      `);
    });

    // 3. Alerts
    if (alerts && alerts.length > 0) {
      alerts.forEach((alert) => {
        const m = effectiveMembers.find((mem) => mem.id === alert.memberId);
        if (!m) return;
        const alertIcon = L.divIcon({
          className: 'rally-alert-marker',
          html: `
            <div style="width:24px;height:24px;border-radius:6px;background:#F59E0B;border:2px solid #000;display:flex;align-items:center;justify-content:center;color:#000;font-size:12px;font-weight:900;box-shadow:0 0 10px rgba(245,158,11,0.8);">!</div>
          `,
          iconSize: [24, 24],
          iconAnchor: [12, 12],
        });

        const alertMarker = L.marker([m.lat + 0.0007, m.lng + 0.0007], { icon: alertIcon }).addTo(markersLayerRef.current);
        alertMarker.bindPopup(`
          <div style="background:${popupBg};color:${popupText};padding:6px 10px;border-radius:8px;font-family:sans-serif;box-shadow:0 4px 14px rgba(0,0,0,0.12);border:1px solid ${popupBorder};">
            <div style="font-weight:700;font-size:12px;color:#F59E0B;">${alert.message}</div>
            <div style="font-size:11px;color:${popupSub};">${alert.detail || 'Incident Reported'}</div>
          </div>
        `);
      });
    }

    // 4. Group Members & Current User — smoothly update existing Leaflet markers by user_id
    const memberLayer = memberMarkersLayerRef.current;
    if (!memberLayer) return;

    const hasCurrentUser = effectiveMembers.some((m) => m.isCurrentUser);
    const membersToRender = [...effectiveMembers];
    if (!hasCurrentUser && deviceLoc) {
      const currentInGroup = group?.members?.find((m) => m.isCurrentUser);
      membersToRender.push({
        id: currentInGroup?.id ?? 'me',
        name: currentInGroup?.name ?? 'You',
        isCurrentUser: true,
        lat: deviceLoc.lat,
        lng: deviceLoc.lng,
        speedKmh: 0,
        status: 'safe',
      } as any);
    }

    const activeIds = new Set(membersToRender.map((m: any) => String(m.id)));
    // Remove markers and animation state for members no longer present
    for (const [id, marker] of memberMarkersRef.current.entries()) {
      if (!activeIds.has(id)) {
        memberLayer.removeLayer(marker);
        memberMarkersRef.current.delete(id);
        memberAnimRef.current.delete(id);
      }
    }
    for (const [id, circle] of memberCirclesRef.current.entries()) {
      if (!activeIds.has(id)) {
        memberLayer.removeLayer(circle);
        memberCirclesRef.current.delete(id);
      }
    }

    membersToRender.forEach((m: any) => {
      const memberId = String(m.id);
      const lat = Number(m.lat);
      const lng = Number(m.lng);
      if (!Number.isFinite(lat) || !Number.isFinite(lng) || (lat === 0 && lng === 0)) return;

      const liveMeta = livePositions.get(memberId);
      const isOutdated = liveMeta ? nowMs - liveMeta.updatedAt > 30_000 : false;
      const isMemberOffline = !m.online || m.status === 'offline';
      const isMemberStale = !isMemberOffline && (m.status === 'stale' || Boolean(m.isLocationStale) || isOutdated);
      const style = STATUS_STYLE[m.status as keyof typeof STATUS_STYLE] || STATUS_STYLE.safe;
      const initial = (m.name || 'M').charAt(0).toUpperCase();
      const displayName = m.isCurrentUser ? 'YOU' : (m.name || 'Member').split(' ')[0];
      const headingDeg = typeof m.headingDeg === 'number' && Number.isFinite(m.headingDeg) ? m.headingDeg : null;
      const markerOpacity = isMemberStale && !isMemberOffline ? 'opacity:0.45;' : '';
      const badgeSuffix = isMemberStale && !isMemberOffline ? ' · Location Outdated' : '';

      // Record travelled path trail (separate from planned OSRM route polyline)
      const trailLayer = memberTrailsLayerRef.current;
      if (trailLayer) {
        const pts = memberTrailsRef.current.get(memberId) ?? [];
        const lastPt = pts[pts.length - 1];
        if (!lastPt || Math.abs(lastPt[0] - lat) > 1e-5 || Math.abs(lastPt[1] - lng) > 1e-5) {
          pts.push([lat, lng]);
          if (pts.length > 100) pts.shift();
          memberTrailsRef.current.set(memberId, pts);
        }
        if (pts.length >= 2) {
          const existingTrail = memberTrailPolylinesRef.current.get(memberId);
          if (existingTrail) {
            existingTrail.setLatLngs(pts);
          } else {
            const trailLine = L.polyline(pts, {
              color: m.isCurrentUser ? '#00C2FF' : style.hex,
              weight: 2.5,
              opacity: 0.45,
              dashArray: '4, 6',
            }).addTo(trailLayer);
            memberTrailPolylinesRef.current.set(memberId, trailLine);
          }
        }
      }

      const memberIcon = L.divIcon({
        className: 'rally-member-marker',
        html: `
          <div style="position:relative;width:44px;height:44px;display:flex;align-items:center;justify-content:center;${markerOpacity}">
            ${headingDeg !== null && !isMemberOffline ? `
              <div style="position:absolute;inset:0;transform:rotate(${headingDeg}deg);transition:transform 0.35s ease-out;pointer-events:none;display:flex;justify-content:center;">
                <div style="width:0;height:0;border-left:5px solid transparent;border-right:5px solid transparent;border-bottom:8px solid ${style.hex};margin-top:-2px;"></div>
              </div>
            ` : ''}
            ${!isMemberOffline ? `
              <div style="position:absolute;width:100%;height:100%;border-radius:50%;background:${style.hex};opacity:${isMemberStale ? 0.15 : 0.35};animation:pulse 2s cubic-bezier(0.4, 0, 0.6, 1) infinite;"></div>
              <div style="width:28px;height:28px;border-radius:50%;background:${isLight ? '#FFFFFF' : '#0A0A0A'};border:2px ${isMemberStale ? 'dashed' : 'solid'} ${style.hex};color:${isLight ? '#0F172A' : '#ffffff'};font-size:11px;font-weight:800;display:flex;align-items:center;justify-content:center;box-shadow:0 0 12px ${style.hex};">
                ${initial}
              </div>
              <div style="position:absolute;bottom:-14px;left:50%;transform:translateX(-50%);font-size:9px;font-weight:800;color:${isMemberStale ? '#F59E0B' : style.hex};background:${isLight ? '#FFFFFF' : '#0F172A'};padding:1px 4px;border-radius:3px;border:1px solid ${isMemberStale ? '#F59E0B' : style.hex};letter-spacing:0.02em;white-space:nowrap;box-shadow:0 1px 3px rgba(0,0,0,0.2);">
                ${displayName}${badgeSuffix}
              </div>
            ` : `
              <div style="width:28px;height:28px;border-radius:50%;background:${isLight ? '#E2E8F0' : '#1E293B'};border:2px dashed #94A3B8;color:#94A3B8;font-size:11px;font-weight:800;display:flex;align-items:center;justify-content:center;opacity:0.85;">
                ${initial}
              </div>
              <div style="position:absolute;bottom:-14px;left:50%;transform:translateX(-50%);font-size:9px;font-weight:800;color:#94A3B8;background:${isLight ? '#FFFFFF' : '#0F172A'};padding:1px 4px;border-radius:3px;border:1px solid #94A3B8;letter-spacing:0.02em;white-space:nowrap;box-shadow:0 1px 3px rgba(0,0,0,0.2);">
                ${displayName} (Offline)
              </div>
            `}
          </div>
        `,
        iconSize: [44, 44],
        iconAnchor: [22, 22],
      });

      const connectionLine = isMemberOffline
        ? `⚠️ OFFLINE · Last seen: ${m.lastSeen || 'Offline'}`
        : `● ONLINE · ${m.speedKmh ?? 0} km/h`;
      const gpsLine = m.locationAgeLabel || (isMemberStale ? 'Stale GPS' : 'Live GPS');

      const popupHtml = `
        <div style="background:${popupBg};color:${popupText};padding:6px 10px;border-radius:8px;font-family:sans-serif;min-width:140px;box-shadow:0 4px 14px rgba(0,0,0,0.12);border:1px solid ${popupBorder};">
          <div style="font-weight:700;font-size:12px;display:flex;align-items:center;gap:4px;">
            <span>${m.name}</span>
            ${m.isCurrentUser ? '<span style="color:#00C2FF;font-size:10px;">(You)</span>' : ''}
          </div>
          <div style="font-size:11px;color:${isMemberOffline ? '#94A3B8' : isOutdated ? '#F59E0B' : style.hex};margin-top:2px;">
            ${isMemberOffline ? `⚠️ OFFLINE · Last seen: ${m.lastSeen || 'Recently'}` : (isOutdated ? `⏳ Location Outdated / Reconnecting` : (isMemberStale ? `⏳ STALE · Last seen: ${m.lastSeen || 'Recently'}` : `● ${style.label} · ${m.speedKmh ?? 0} km/h`))}
          </div>
          ${m.distanceFromGroupM ? `<div style="font-size:10px;color:${popupSub};margin-top:2px;">${m.distanceFromGroupM}m from group</div>` : ''}
        </div>
      `;

      // Pulse circle for current user if online
      let circleRef: any = null;
      if (m.isCurrentUser && !isMemberOffline) {
        const existingCircle = memberCirclesRef.current.get(memberId);
        if (existingCircle) {
          circleRef = existingCircle;
        } else {
          const circle = L.circle([lat, lng], {
            radius: 35,
            color: '#00C2FF',
            fillColor: '#00C2FF',
            fillOpacity: 0.15,
            weight: 1.5,
          }).addTo(memberLayer);
          memberCirclesRef.current.set(memberId, circle);
          circleRef = circle;
        }
      } else {
        const existingCircle = memberCirclesRef.current.get(memberId);
        if (existingCircle) {
          memberLayer.removeLayer(existingCircle);
          memberCirclesRef.current.delete(memberId);
        }
      }

      const existingMarker = memberMarkersRef.current.get(memberId);
      const anim = memberAnimRef.current.get(memberId);
      if (existingMarker) {
        // Set LERP target instead of teleporting; animation loop moves marker smoothly
        if (anim) {
          anim.targetLat = lat;
          anim.targetLng = lng;
        } else {
          memberAnimRef.current.set(memberId, {
            currentLat: lat,
            currentLng: lng,
            targetLat: lat,
            targetLng: lng,
          });
          existingMarker.setLatLng([lat, lng]);
        }
        existingMarker.setIcon(memberIcon);
        existingMarker.setPopupContent(popupHtml);
      } else {
        memberAnimRef.current.set(memberId, {
          currentLat: lat,
          currentLng: lng,
          targetLat: lat,
          targetLng: lng,
        });
        const marker = L.marker([lat, lng], { icon: memberIcon }).addTo(memberLayer);
        marker.bindPopup(popupHtml);
        memberMarkersRef.current.set(memberId, marker);
      }
    });
  }, [L, effectiveMembers, group?.members, group?.meetupLat, group?.meetupLng, group?.meetupName, deviceLoc, hasDestination, destLat, destLng, destName, showStart, effectiveRouteAlts, alerts, isLight, waypoints, group?.waypoints, livePositions, nowMs, meetupCandidates, selectedMeetupId]);

  // ── requestAnimationFrame LERP Marker Interpolation ──────────────────────
  useEffect(() => {
    if (!L || typeof window === 'undefined') return;
    let rafId = 0;
    const LERP_FRACTION = 0.18;

    const tick = () => {
      for (const [id, anim] of memberAnimRef.current.entries()) {
        const dLat = anim.targetLat - anim.currentLat;
        const dLng = anim.targetLng - anim.currentLng;
        if (Math.abs(dLat) > 1e-6 || Math.abs(dLng) > 1e-6) {
          anim.currentLat = anim.currentLat + dLat * LERP_FRACTION;
          anim.currentLng = anim.currentLng + dLng * LERP_FRACTION;
          const marker = memberMarkersRef.current.get(id);
          if (marker) {
            marker.setLatLng([anim.currentLat, anim.currentLng]);
          }
          const circle = memberCirclesRef.current.get(id);
          if (circle) {
            circle.setLatLng([anim.currentLat, anim.currentLng]);
          }
        }
      }
      rafId = window.requestAnimationFrame(tick);
    };

    rafId = window.requestAnimationFrame(tick);
    return () => window.cancelAnimationFrame(rafId);
  }, [L]);

  // ── Auto-fit group on initial load ────────────────────────────────────────
  const initialFitDoneRef = useRef(false);
  useEffect(() => {
    if (!L || !mapInstanceRef.current || initialFitDoneRef.current) return;

    const points: [number, number][] = [];
    effectiveMembers.forEach((m) => points.push([m.lat, m.lng]));
    if (hasDestination) points.push([destLat, destLng]);
    if (deviceLoc) points.push([deviceLoc.lat, deviceLoc.lng]);
    const effectiveWps = waypoints && waypoints.length > 0 ? waypoints : (group?.waypoints ?? []);
    effectiveWps.forEach((wp) => {
      if (wp.lat && wp.lng && (wp.lat !== 0 || wp.lng !== 0)) points.push([wp.lat, wp.lng]);
    });
    effectiveRouteAlts.forEach((alt) => alt.coordinates.forEach((c) => points.push([c.lat, c.lng])));

    if (points.length >= 2) {
      mapInstanceRef.current.fitBounds(points, { padding: [50, 50], maxZoom: 16 });
      initialFitDoneRef.current = true;
    } else if (points.length === 1) {
      mapInstanceRef.current.setView(points[0], 15);
      initialFitDoneRef.current = true;
    } else {
      mapInstanceRef.current.setView(center, 14);
      initialFitDoneRef.current = true;
    }
  }, [L, effectiveMembers, hasDestination, destLat, destLng, deviceLoc, effectiveRouteAlts, center, waypoints, group?.waypoints]);

  // ── Controls Handlers ─────────────────────────────────────────────────────
  const handleLocateMe = useCallback(() => {
    if (!mapInstanceRef.current) return;
    const me = effectiveMembers.find((m) => m.isCurrentUser);
    if (me) {
      mapInstanceRef.current.flyTo([me.lat, me.lng], 16, { duration: 0.8 });
    } else if (deviceLoc) {
      mapInstanceRef.current.flyTo([deviceLoc.lat, deviceLoc.lng], 16, { duration: 0.8 });
    }
  }, [effectiveMembers, deviceLoc]);

  const handleFitGroup = useCallback(() => {
    if (!mapInstanceRef.current) return;
    const points: [number, number][] = [];
    effectiveMembers.forEach((m) => points.push([m.lat, m.lng]));
    if (hasDestination) points.push([destLat, destLng]);
    if (deviceLoc) points.push([deviceLoc.lat, deviceLoc.lng]);
    const effectiveWps = waypoints && waypoints.length > 0 ? waypoints : (group?.waypoints ?? []);
    effectiveWps.forEach((wp) => {
      if (wp.lat && wp.lng && (wp.lat !== 0 || wp.lng !== 0)) points.push([wp.lat, wp.lng]);
    });
    effectiveRouteAlts.forEach((alt) => alt.coordinates.forEach((c) => points.push([c.lat, c.lng])));

    if (points.length >= 2) {
      mapInstanceRef.current.fitBounds(points, { padding: [60, 60] });
    } else if (points.length === 1) {
      mapInstanceRef.current.flyTo(points[0], 15, { duration: 0.6 });
    }
  }, [effectiveMembers, hasDestination, destLat, destLng, deviceLoc, effectiveRouteAlts, waypoints, group?.waypoints]);

  const handleZoomIn = useCallback(() => {
    mapInstanceRef.current?.zoomIn();
  }, []);

  const handleZoomOut = useCallback(() => {
    mapInstanceRef.current?.zoomOut();
  }, []);

  return (
    <div className="relative w-full h-full min-h-[420px] rounded-2xl overflow-hidden border border-border bg-card">
      {/* Leaflet map container */}
      <div ref={mapContainerRef} className="w-full h-full z-0" style={{ minHeight: '420px' }} />

      {/* ── OpenStreetMap Mode Info Pill ───────────────────────────────── */}
      {showInfoBanner && (
        <div className="absolute top-3 left-3 z-[1000] flex items-center gap-2 bg-card/90 backdrop-blur-md px-3 py-1.5 rounded-full border border-border text-xs shadow-md transition-all text-foreground">
          <div className="w-2 h-2 rounded-full bg-sky-400 animate-pulse" />
          <span className="font-semibold text-foreground">OpenStreetMap Live</span>
          <button
            type="button"
            onClick={() => setShowInfoBanner(false)}
            className="text-muted-foreground hover:text-foreground ml-1 p-0.5"
            title="Dismiss notification"
          >
            <X className="w-3 h-3" />
          </button>
        </div>
      )}

      {/* ── Set Destination Prompt ──────────────────────────────────────── */}
      {shouldShowNoRoutePrompt && (
        <div className="absolute bottom-5 left-1/2 -translate-x-1/2 z-[1000] flex items-center gap-2">
          <button
            type="button"
            onClick={() => {
              if (onSetDestination) {
                onSetDestination();
              } else {
                router.push('/dashboard/route');
              }
            }}
            className="flex items-center gap-2 px-4 py-2.5 rounded-full bg-card/95 hover:bg-muted active:scale-95 backdrop-blur border border-border text-xs font-semibold text-foreground shadow-xl transition-all cursor-pointer pointer-events-auto"
            title="Set Destination"
          >
            <MapPin className="w-3.5 h-3.5 text-rally-blue shrink-0" />
            <span>Set Destination</span>
          </button>
        </div>
      )}

      {/* ── Floating Map Controls ────────────────────────────────────────── */}
      <div className="absolute top-4 right-4 z-[1000] flex flex-col gap-2">
        <button
          type="button"
          onClick={handleLocateMe}
          title="Recenter on my location"
          aria-label="Recenter"
          className="w-9 h-9 rounded-xl flex items-center justify-center border border-border bg-card/90 backdrop-blur text-foreground hover:bg-muted transition-colors shadow-sm"
        >
          <LocateFixed className="w-4 h-4" />
        </button>

        <div className="flex flex-col rounded-xl overflow-hidden border border-border bg-card/90 backdrop-blur shadow-sm">
          <button
            type="button"
            onClick={handleZoomIn}
            title="Zoom in"
            aria-label="Zoom in"
            className="w-9 h-9 flex items-center justify-center text-foreground hover:bg-muted transition-colors"
          >
            <Plus className="w-4 h-4" />
          </button>
          <div className="h-px bg-border" />
          <button
            type="button"
            onClick={handleZoomOut}
            title="Zoom out"
            aria-label="Zoom out"
            className="w-9 h-9 flex items-center justify-center text-foreground hover:bg-muted transition-colors"
          >
            <Minus className="w-4 h-4" />
          </button>
        </div>

        <button
          type="button"
          onClick={handleFitGroup}
          title="Fit entire group in view"
          aria-label="Fit group"
          className="w-9 h-9 rounded-xl flex items-center justify-center border border-border bg-card/90 backdrop-blur text-foreground hover:bg-muted transition-colors shadow-sm"
        >
          <Maximize className="w-4 h-4" />
        </button>

        <button
          type="button"
          onClick={() => setShowRoute((v) => !v)}
          title="Toggle route polyline"
          aria-label="Toggle route"
          className={`w-9 h-9 rounded-xl flex items-center justify-center border backdrop-blur transition-colors shadow-sm ${showRoute
            ? 'bg-rally-blue/20 border-rally-blue/50 text-rally-blue'
            : 'bg-card/90 border-border text-foreground hover:bg-muted'
            }`}
        >
          <RouteIcon className="w-4 h-4" />
        </button>
      </div>
    </div>
  );
}
