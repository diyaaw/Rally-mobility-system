'use client';

import dynamic from 'next/dynamic';
import type { AlertItem, Group } from '@/lib/mock/types';

const LiveMap = dynamic(() => import('./LiveMap'), {
  ssr: false,
  loading: () => (
    <div className="w-full h-full min-h-[360px] flex items-center justify-center bg-zinc-900 text-zinc-400 rounded-2xl">
      Loading live map...
    </div>
  ),
});

export interface ConvoyMapProps {
  group?: Group;
  showStart?: boolean;
  alerts?: AlertItem[];
  route?: Array<{ lat: number; lng: number }> | Array<[number, number]> | null;
  routeAlternatives?: Array<{
    id: string;
    coordinates: { lat: number; lng: number }[];
    selected: boolean;
  }>;
  onRouteSelect?: (id: string) => void;
  customDestination?: { lat: number; lng: number; name: string };
  waypoints?: Array<{ name?: string; lat: number; lng: number; order?: number }>;
  showNoRoutePrompt?: boolean;
  onSetDestination?: () => void;
}

/**
 * ConvoyMap — unified real-time convoy map wrapper rendering planned OSRM
 * routes, per-member travelled trails, 60 FPS LERP marker interpolation, and
 * independent online / stale (>30s) / offline visual states.
 */
export default function ConvoyMap(props: ConvoyMapProps) {
  return <LiveMap {...props} />;
}

