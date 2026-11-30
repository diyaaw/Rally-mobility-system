'use client';

import { useEffect } from 'react';
import Sidebar from '@/components/dashboard/Sidebar';
import BottomNav from '@/components/dashboard/BottomNav';
import SosButton from '@/components/dashboard/SosButton';
import RequireAuth from '@/components/dashboard/RequireAuth';
import { useGroup } from '@/hooks/useGroup';
import { locationStore } from '@/lib/geo/locationStore';

function DashboardLocationLifecycle() {
  const { group } = useGroup();

  useEffect(() => {
    if (!group || group.paused) {
      if (!group && locationStore.getState().isTracking) {
        locationStore.stopTracking();
      }
      return;
    }
    locationStore.startTrackingIfAllowed();
  }, [group]);

  return null;
}

export default function DashboardLayout({ children }: { children: React.ReactNode }) {
  return (
    <RequireAuth>
      <DashboardLocationLifecycle />
      <div className="min-h-screen bg-background flex">
        <Sidebar />
        <div className="flex-1 min-w-0 pb-16 md:pb-0">{children}</div>
        <SosButton />
        <BottomNav />
      </div>
    </RequireAuth>
  );
}

