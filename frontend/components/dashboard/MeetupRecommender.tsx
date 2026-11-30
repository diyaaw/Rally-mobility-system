'use client';

import React, { useCallback, useEffect, useState } from 'react';
import {
  Sparkles,
  MapPin,
  Clock,
  ShieldCheck,
  Navigation,
  Users,
  CheckCircle2,
  AlertCircle,
  Loader2,
  Search,
  X,
} from 'lucide-react';
import * as groupsApi from '@/lib/api/groups';
import type {
  MeetupCandidateRecommendation,
  MeetupRecommendationResponse,
} from '@/lib/api/types';
import { searchDestination, type Destination } from '@/lib/services/geocoding';
import { rallyGroupService } from '@/lib/realtime/RallyGroupService';

interface MeetupRecommenderProps {
  groupId: string;
  isLeader: boolean;
  currentMeetupName?: string | null;
  onCandidatesChange?: (
    candidates: MeetupCandidateRecommendation[],
    selectedId: string | null
  ) => void;
  onMeetupConfirmed?: (name: string, lat: number, lng: number) => void;
}

function formatDuration(seconds: number): string {
  const mins = Math.max(1, Math.round(seconds / 60));
  if (mins < 60) return `${mins} min`;
  const h = Math.floor(mins / 60);
  const m = mins % 60;
  return m ? `${h}h ${m}m` : `${h}h`;
}

function formatDistance(meters: number): string {
  if (meters < 1000) return `${Math.round(meters)} m`;
  return `${(meters / 1000).toFixed(1)} km`;
}

export default function MeetupRecommender({
  groupId,
  isLeader,
  currentMeetupName,
  onCandidatesChange,
  onMeetupConfirmed,
}: MeetupRecommenderProps) {
  const [open, setOpen] = useState(false);
  const [loading, setLoading] = useState(false);
  const [confirming, setConfirming] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [data, setData] = useState<MeetupRecommendationResponse | null>(null);
  const [selectedId, setSelectedId] = useState<string | null>(null);

  // Manual fallback search
  const [manualMode, setManualMode] = useState(false);
  const [manualQuery, setManualQuery] = useState('');
  const [manualResults, setManualResults] = useState<Destination[]>([]);
  const [searchingManual, setSearchingManual] = useState(false);
  const [selectedManual, setSelectedManual] = useState<Destination | null>(null);

  const fetchRecommendations = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const res = await groupsApi.getMeetupRecommendations(groupId);
      setData(res);
      if (res.status === 'READY' && res.recommendations.length > 0) {
        const best = res.recommendations.find((r) => r.is_best) ?? res.recommendations[0];
        setSelectedId((prev) => (prev && res.recommendations.some((r) => r.id === prev) ? prev : best.id));
        onCandidatesChange?.(res.recommendations, best.id);
      } else {
        onCandidatesChange?.([], null);
      }
      if (res.status === 'NO_SUITABLE_LOCATION') {
        setManualMode(true);
      }
    } catch (err: any) {
      setError(err?.message || 'Failed to compute meetup recommendations.');
    } finally {
      setLoading(false);
    }
  }, [groupId, onCandidatesChange]);

  // Auto-refresh while waiting for all members' locations when WebSocket events arrive
  useEffect(() => {
    if (!open || !isLeader) return;
    const unsub = rallyGroupService.subscribeMessages((msg) => {
      if (
        data?.status === 'WAITING_FOR_LOCATIONS' &&
        (msg.type === 'location_update' ||
          msg.type === 'member_joined' ||
          msg.type === 'member_left' ||
          msg.type === 'member_removed')
      ) {
        void fetchRecommendations();
      }
    });
    return unsub;
  }, [open, isLeader, data?.status, fetchRecommendations]);

  useEffect(() => {
    if (!manualMode || !manualQuery.trim()) {
      setManualResults([]);
      return;
    }
    const timer = setTimeout(async () => {
      setSearchingManual(true);
      try {
        const places = await searchDestination(manualQuery.trim());
        setManualResults(places);
      } catch {
        setManualResults([]);
      } finally {
        setSearchingManual(false);
      }
    }, 350);
    return () => clearTimeout(timer);
  }, [manualMode, manualQuery]);

  const handleOpen = () => {
    setOpen(true);
    void fetchRecommendations();
  };

  const handleCancel = async () => {
    setOpen(false);
    setManualMode(false);
    setSelectedManual(null);
    onCandidatesChange?.([], null);
    try {
      await groupsApi.cancelMeetupCreation(groupId);
    } catch {
      // non-blocking
    }
  };

  const handleSelectCandidate = (id: string) => {
    setSelectedId(id);
    setSelectedManual(null);
    setManualMode(false);
    if (data?.recommendations) {
      onCandidatesChange?.(data.recommendations, id);
    }
  };

  const handleConfirm = async () => {
    if (confirming) return;
    const chosenCandidate = data?.recommendations.find((r) => r.id === selectedId);
    const target = selectedManual
      ? {
          name: selectedManual.name,
          address: selectedManual.name,
          latitude: selectedManual.latitude,
          longitude: selectedManual.longitude,
          is_manual: true,
        }
      : chosenCandidate
        ? {
            name: chosenCandidate.name,
            address: chosenCandidate.address,
            latitude: chosenCandidate.latitude,
            longitude: chosenCandidate.longitude,
            ai_explanation: chosenCandidate.ai_explanation,
            is_manual: false,
          }
        : null;

    if (!target) return;

    setConfirming(true);
    setError(null);
    try {
      const tripId = rallyGroupService.getTripId();
      await groupsApi.confirmMeetup(groupId, {
        ...target,
        trip_id: tripId,
      });
      await rallyGroupService.refresh(true);
      onMeetupConfirmed?.(target.name, target.latitude, target.longitude);
      onCandidatesChange?.([], null);
      setOpen(false);
    } catch (err: any) {
      setError(err?.message || 'Failed to confirm meetup location.');
    } finally {
      setConfirming(false);
    }
  };

  if (!isLeader) {
    if (!currentMeetupName) return null;
    return (
      <div className="rounded-2xl border border-amber-500/30 bg-amber-500/10 p-4 flex items-center gap-3">
        <MapPin className="w-5 h-5 text-amber-400 shrink-0" />
        <div className="min-w-0">
          <p className="text-[10px] font-bold uppercase tracking-wider text-amber-400">Confirmed Meetup Point</p>
          <p className="text-sm font-semibold text-foreground truncate">{currentMeetupName}</p>
        </div>
      </div>
    );
  }

  return (
    <div className="rounded-2xl border border-border bg-card p-5 space-y-4">
      <div className="flex items-center justify-between gap-2">
        <div className="flex items-center gap-2 min-w-0">
          <Sparkles className="w-4 h-4 text-rally-blue shrink-0" />
          <div className="min-w-0">
            <h3 className="text-sm font-semibold text-foreground">AI Meetup Point</h3>
            {currentMeetupName && !open && (
              <p className="text-xs text-muted-foreground truncate">
                Current: <span className="text-amber-400 font-medium">{currentMeetupName}</span>
              </p>
            )}
          </div>
        </div>
        {!open ? (
          <button
            type="button"
            onClick={handleOpen}
            className="px-3 py-1.5 rounded-xl bg-rally-blue text-white text-xs font-semibold hover:bg-rally-blue/90 transition-colors shrink-0"
          >
            {currentMeetupName ? 'Change Meetup' : 'Create Meetup'}
          </button>
        ) : (
          <button
            type="button"
            onClick={handleCancel}
            className="p-1.5 rounded-lg text-muted-foreground hover:text-foreground hover:bg-white/5 transition-colors"
            title="Cancel meetup creation"
          >
            <X className="w-4 h-4" />
          </button>
        )}
      </div>

      {open && (
        <div className="space-y-4">
          {error && (
            <div className="p-3 rounded-xl bg-red-500/10 border border-red-500/20 text-red-400 text-xs flex items-start gap-2">
              <AlertCircle className="w-4 h-4 shrink-0 mt-0.5" />
              <span>{error}</span>
            </div>
          )}

          {loading && !data && (
            <div className="py-6 flex items-center justify-center gap-2 text-xs text-muted-foreground">
              <Loader2 className="w-4 h-4 animate-spin text-rally-blue" />
              <span>Collecting group member locations & computing routes…</span>
            </div>
          )}

          {/* WAITING FOR MEMBER LOCATIONS */}
          {data?.status === 'WAITING_FOR_LOCATIONS' && (
            <div className="space-y-3">
              <div className="p-3 rounded-xl bg-amber-500/10 border border-amber-500/30 text-xs space-y-1">
                <p className="font-semibold text-amber-400 flex items-center gap-1.5">
                  <Users className="w-3.5 h-3.5" />
                  Waiting for {data.missing_members_count} member{data.missing_members_count !== 1 ? 's' : ''}
                </p>
                <p className="text-muted-foreground">
                  {data.ready_members_count} of {data.total_active_members} active members have shared a valid, recent location.
                </p>
              </div>

              <div className="space-y-1.5">
                {data.member_locations.map((m) => (
                  <div key={m.user_id} className="flex items-center justify-between text-xs px-3 py-2 rounded-lg bg-background/50 border border-border">
                    <span className="font-medium text-foreground truncate">{m.name}</span>
                    <span
                      className={
                        m.status === 'VALID'
                          ? 'text-emerald-400 font-semibold'
                          : m.status === 'STALE'
                            ? 'text-amber-400 font-semibold'
                            : 'text-red-400 font-semibold'
                      }
                    >
                      {m.status === 'VALID'
                        ? 'Location Ready'
                        : m.status === 'STALE'
                          ? 'Location Stale'
                          : m.status === 'INACCURATE'
                            ? 'Low Accuracy'
                            : 'Waiting for GPS'}
                    </span>
                  </div>
                ))}
              </div>

              <div className="flex items-center gap-2">
                <button
                  type="button"
                  onClick={() => void fetchRecommendations()}
                  disabled={loading}
                  className="flex-1 py-2 rounded-xl border border-border text-xs font-semibold text-foreground hover:bg-white/5 transition-colors flex items-center justify-center gap-1.5"
                >
                  {loading && <Loader2 className="w-3.5 h-3.5 animate-spin" />}
                  Re-check Locations
                </button>
                <button
                  type="button"
                  onClick={() => setManualMode((v) => !v)}
                  className="px-3 py-2 rounded-xl border border-border text-xs font-semibold text-muted-foreground hover:text-foreground transition-colors"
                >
                  Pick Manually
                </button>
              </div>
            </div>
          )}

          {/* TOP 3 AI RECOMMENDATIONS */}
          {data?.status === 'READY' && data.recommendations.length > 0 && !manualMode && (
            <div className="space-y-3">
              <div className="flex items-center justify-between text-xs">
                <span className="text-emerald-400 font-semibold flex items-center gap-1">
                  <CheckCircle2 className="w-3.5 h-3.5" />
                  All {data.total_active_members} locations verified
                </span>
                <button
                  type="button"
                  onClick={() => setManualMode(true)}
                  className="text-rally-blue hover:underline font-medium"
                >
                  Choose manually
                </button>
              </div>

              <div className="space-y-2.5">
                {data.recommendations.map((rec, idx) => {
                  const isSelected = selectedId === rec.id;
                  return (
                    <button
                      type="button"
                      key={rec.id}
                      onClick={() => handleSelectCandidate(rec.id)}
                      className={`w-full text-left p-3.5 rounded-xl border transition-all space-y-2 ${
                        isSelected
                          ? 'border-rally-blue bg-rally-blue/10'
                          : 'border-border bg-background/40 hover:border-border/80'
                      }`}
                    >
                      <div className="flex items-start justify-between gap-2">
                        <div className="min-w-0">
                          <div className="flex items-center gap-1.5 flex-wrap">
                            <span className="text-xs font-bold text-foreground">
                              #{idx + 1} {rec.name}
                            </span>
                            {rec.is_best && (
                              <span className="px-1.5 py-0.5 rounded text-[10px] font-bold bg-emerald-500/20 text-emerald-400">
                                BEST OVERALL
                              </span>
                            )}
                          </div>
                          <p className="text-[11px] text-muted-foreground truncate mt-0.5">{rec.address}</p>
                        </div>
                        <span className="text-xs font-bold text-rally-blue shrink-0">
                          {Math.round(rec.suitability_score)}/100
                        </span>
                      </div>

                      <div className="flex items-center gap-3 text-[11px] text-muted-foreground">
                        <span className="flex items-center gap-1">
                          <Clock className="w-3 h-3" /> Total {formatDuration(rec.total_travel_time_seconds)}
                        </span>
                        <span className="flex items-center gap-1">
                          <ShieldCheck className="w-3 h-3" /> Safety {rec.safety_score.toFixed(1)}
                        </span>
                        <span className="flex items-center gap-1">
                          <Navigation className="w-3 h-3" /> Access {rec.accessibility_score.toFixed(1)}
                        </span>
                      </div>

                      <p className="text-[11px] text-foreground/90 leading-relaxed bg-card/60 p-2 rounded-lg border border-border/50">
                        {rec.ai_explanation}
                      </p>

                      {rec.member_travel.length > 0 && (
                        <div className="grid grid-cols-1 gap-1 pt-1 border-t border-border/40">
                          {rec.member_travel.map((mt) => (
                            <div key={mt.user_id} className="flex items-center justify-between text-[11px] text-muted-foreground">
                              <span className="truncate">{mt.name}</span>
                              <span className="font-mono">
                                {formatDistance(mt.distance_meters)} · {formatDuration(mt.duration_seconds)}
                              </span>
                            </div>
                          ))}
                        </div>
                      )}
                    </button>
                  );
                })}
              </div>
            </div>
          )}

          {/* MANUAL PICKER FALLBACK */}
          {manualMode && (
            <div className="space-y-2.5">
              <div className="flex items-center justify-between text-xs">
                <span className="font-semibold text-foreground">Search a meetup place manually</span>
                {data?.status === 'READY' && data.recommendations.length > 0 && (
                  <button
                    type="button"
                    onClick={() => {
                      setManualMode(false);
                      setSelectedManual(null);
                    }}
                    className="text-rally-blue hover:underline font-medium"
                  >
                    Back to AI suggestions
                  </button>
                )}
              </div>
              <div className="relative">
                <Search className="w-3.5 h-3.5 text-muted-foreground absolute left-3 top-3" />
                <input
                  value={manualQuery}
                  onChange={(e) => setManualQuery(e.target.value)}
                  placeholder="Search cafe, park, landmark…"
                  className="w-full bg-background border border-border rounded-xl pl-8 pr-3 py-2 text-xs text-foreground focus:outline-none focus:border-rally-blue"
                />
              </div>
              {searchingManual && (
                <p className="text-[11px] text-muted-foreground">Searching places…</p>
              )}
              {manualResults.length > 0 && (
                <div className="max-h-40 overflow-y-auto space-y-1 border border-border rounded-xl p-1.5 bg-background">
                  {manualResults.map((place, i) => (
                    <button
                      type="button"
                      key={i}
                      onClick={() => {
                        setSelectedManual(place);
                        setManualQuery(place.name);
                        setManualResults([]);
                      }}
                      className="w-full text-left px-2.5 py-2 rounded-lg text-xs hover:bg-white/5 text-foreground truncate"
                    >
                      {place.name}
                    </button>
                  ))}
                </div>
              )}
              {selectedManual && (
                <p className="text-xs text-emerald-400 font-medium">
                  Selected: {selectedManual.name}
                </p>
              )}
            </div>
          )}

          {/* CONFIRM / CANCEL ACTIONS */}
          {(selectedId || selectedManual) && (
            <div className="flex items-center gap-2 pt-2 border-t border-border">
              <button
                type="button"
                onClick={handleConfirm}
                disabled={confirming}
                className="flex-1 py-2.5 rounded-xl bg-emerald-500 text-black text-xs font-bold hover:bg-emerald-400 transition-colors disabled:opacity-50 flex items-center justify-center gap-1.5"
              >
                {confirming && <Loader2 className="w-3.5 h-3.5 animate-spin" />}
                Confirm Meetup Point
              </button>
              <button
                type="button"
                onClick={handleCancel}
                disabled={confirming}
                className="px-4 py-2.5 rounded-xl border border-border text-xs font-semibold text-muted-foreground hover:text-foreground transition-colors"
              >
                Cancel
              </button>
            </div>
          )}
        </div>
      )}
    </div>
  );
}

