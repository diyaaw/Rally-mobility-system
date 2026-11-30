'use client';

import { useEffect, useState } from 'react';
import Link from 'next/link';
import { Wifi, WifiOff, Siren } from 'lucide-react';
import type { Group } from '@/lib/mock/types';
import { useLocation } from '@/hooks/useLocation';
import { rallyGroupService } from '@/lib/realtime/RallyGroupService';
import type { ConnectionStatus } from '@/lib/ws/types';

interface TopbarProps {
  group: Group | null;
  online?: boolean;
  gpsState?: 'active' | 'off' | 'waiting' | 'unavailable' | 'denied';
}

const GPS_STYLE = {
  active:      { dot: 'bg-emerald-400', text: 'text-emerald-400', label: 'GPS Active' },
  off:         { dot: 'bg-muted-foreground', text: 'text-muted-foreground', label: 'GPS Off' },
  waiting:     { dot: 'bg-amber-400 animate-pulse', text: 'text-amber-400', label: 'Waiting for GPS' },
  unavailable: { dot: 'bg-red-400', text: 'text-red-400', label: 'GPS Unavailable' },
  denied:      { dot: 'bg-red-400', text: 'text-red-400', label: 'Location Denied' },
};

export default function Topbar({ group, online, gpsState }: TopbarProps) {
  const { location, isTracking, gpsStatus } = useLocation(false);
  const [wsStatus, setWsStatus] = useState<ConnectionStatus>(() => rallyGroupService.getConnectionStatus());

  useEffect(() => {
    return rallyGroupService.subscribeConnectionStatus(setWsStatus);
  }, []);

  const derivedGpsState: keyof typeof GPS_STYLE = (() => {
    if (gpsState) return gpsState;
    if (gpsStatus === 'permission_denied') return 'denied';
    if (gpsStatus === 'unavailable' || gpsStatus === 'unsupported') return 'unavailable';
    if (isTracking && location) return 'active';
    if (isTracking && !location) return 'waiting';
    if (gpsStatus === 'enabled') return 'active';
    if (gpsStatus === 'checking') return 'waiting';
    return 'off';
  })();

  const derivedOnline = online !== undefined ? online : (wsStatus === 'CONNECTED' || wsStatus === 'DISCONNECTED');
  const gps = GPS_STYLE[derivedGpsState];
  const hasSOS = Boolean(group?.activeSOS && group.activeSOS.length > 0);

  return (
    <header className="sticky top-0 z-30 h-14 px-4 md:px-6 flex items-center justify-between bg-card/90 backdrop-blur-md border-b border-border">
      <div className="flex items-center gap-3 min-w-0">
        <p className="text-sm font-semibold text-foreground truncate">
          {group?.name ?? 'RALLY'}
        </p>
        {hasSOS && (
          <Link
            href="/dashboard/trip"
            className="flex items-center gap-1.5 px-2.5 py-0.5 rounded-full bg-red-600 text-white text-[11px] font-black uppercase tracking-wider animate-pulse shadow-[0_0_12px_rgba(239,68,68,0.6)]"
          >
            <Siren className="w-3.5 h-3.5" />
            SOS Active ({group?.activeSOS?.length})
          </Link>
        )}
      </div>

      <div className="flex items-center gap-4 shrink-0">
        <span
          className={`hidden sm:inline-flex items-center gap-1.5 text-xs font-medium ${
            derivedOnline ? 'text-muted-foreground' : 'text-red-400'
          }`}
        >
          {derivedOnline ? <Wifi className="w-3.5 h-3.5" /> : <WifiOff className="w-3.5 h-3.5" />}
          {derivedOnline ? 'Connected' : 'Reconnecting…'}
        </span>

        <span className={`inline-flex items-center gap-1.5 text-xs font-medium ${gps.text}`}>
          <span className={`w-1.5 h-1.5 rounded-full ${gps.dot}`} />
          {gps.label}
        </span>
      </div>
    </header>
  );
}
