-- ==============================================================================
-- RALLY Supabase Row Level Security (RLS) & Column Integrity Migration
-- Migration: 0001_rls_policies.sql
-- ==============================================================================

-- 1. Enable and Force RLS on all primary tables
ALTER TABLE IF EXISTS public.profiles ENABLE ROW LEVEL SECURITY;
ALTER TABLE IF EXISTS public.profiles FORCE ROW LEVEL SECURITY;

ALTER TABLE IF EXISTS public.groups ENABLE ROW LEVEL SECURITY;
ALTER TABLE IF EXISTS public.groups FORCE ROW LEVEL SECURITY;

ALTER TABLE IF EXISTS public.group_members ENABLE ROW LEVEL SECURITY;
ALTER TABLE IF EXISTS public.group_members FORCE ROW LEVEL SECURITY;

ALTER TABLE IF EXISTS public.trips ENABLE ROW LEVEL SECURITY;
ALTER TABLE IF EXISTS public.trips FORCE ROW LEVEL SECURITY;

ALTER TABLE IF EXISTS public.routes ENABLE ROW LEVEL SECURITY;
ALTER TABLE IF EXISTS public.routes FORCE ROW LEVEL SECURITY;

ALTER TABLE IF EXISTS public.location_history ENABLE ROW LEVEL SECURITY;
ALTER TABLE IF EXISTS public.location_history FORCE ROW LEVEL SECURITY;

ALTER TABLE IF EXISTS public.trip_analytics_snapshots ENABLE ROW LEVEL SECURITY;
ALTER TABLE IF EXISTS public.trip_analytics_snapshots FORCE ROW LEVEL SECURITY;

ALTER TABLE IF EXISTS public.sos_events ENABLE ROW LEVEL SECURITY;
ALTER TABLE IF EXISTS public.sos_events FORCE ROW LEVEL SECURITY;

ALTER TABLE IF EXISTS public.intelligence_events ENABLE ROW LEVEL SECURITY;
ALTER TABLE IF EXISTS public.intelligence_events FORCE ROW LEVEL SECURITY;

ALTER TABLE IF EXISTS public.user_settings ENABLE ROW LEVEL SECURITY;
ALTER TABLE IF EXISTS public.user_settings FORCE ROW LEVEL SECURITY;

ALTER TABLE IF EXISTS public.alerts ENABLE ROW LEVEL SECURITY;
ALTER TABLE IF EXISTS public.alerts FORCE ROW LEVEL SECURITY;

ALTER TABLE IF EXISTS public.notifications ENABLE ROW LEVEL SECURITY;
ALTER TABLE IF EXISTS public.notifications FORCE ROW LEVEL SECURITY;

ALTER TABLE IF EXISTS public.destination_suggestions ENABLE ROW LEVEL SECURITY;
ALTER TABLE IF EXISTS public.destination_suggestions FORCE ROW LEVEL SECURITY;

-- ------------------------------------------------------------------------------
-- 2. Controlled Removal of Any Existing Policies on Core Tables
-- ------------------------------------------------------------------------------
DO $$
DECLARE
    r RECORD;
BEGIN
    FOR r IN (
        SELECT schemaname, tablename, policyname 
        FROM pg_policies 
        WHERE schemaname = 'public' 
          AND tablename IN (
            'profiles', 'groups', 'group_members', 'trips', 'routes', 
            'location_history', 'trip_analytics_snapshots', 'sos_events', 
            'intelligence_events', 'user_settings', 'alerts', 'notifications', 
            'destination_suggestions'
          )
    ) LOOP
        EXECUTE format('DROP POLICY IF EXISTS %I ON %I.%I;', r.policyname, r.schemaname, r.tablename);
    END LOOP;
END $$;

-- ------------------------------------------------------------------------------
-- 3. Hardened Helper Functions (SECURITY DEFINER, explicit search_path)
-- ------------------------------------------------------------------------------
CREATE OR REPLACE FUNCTION public.is_active_group_member(p_group_id uuid)
RETURNS boolean
LANGUAGE sql
STABLE
SECURITY DEFINER
SET search_path = public, pg_temp
AS $$
  SELECT EXISTS (
    SELECT 1 FROM public.group_members gm
    WHERE gm.group_id = p_group_id
      AND gm.user_id = auth.uid()
      AND gm.status = 'ACTIVE'
  );
$$;

CREATE OR REPLACE FUNCTION public.is_group_leader(p_group_id uuid)
RETURNS boolean
LANGUAGE sql
STABLE
SECURITY DEFINER
SET search_path = public, pg_temp
AS $$
  SELECT EXISTS (
    SELECT 1 FROM public.groups g
    WHERE g.id = p_group_id AND g.leader_id = auth.uid()
  ) OR EXISTS (
    SELECT 1 FROM public.group_members gm
    WHERE gm.group_id = p_group_id
      AND gm.user_id = auth.uid()
      AND gm.role = 'LEADER'
      AND gm.status = 'ACTIVE'
  );
$$;

CREATE OR REPLACE FUNCTION public.is_active_trip_member(p_trip_id uuid)
RETURNS boolean
LANGUAGE sql
STABLE
SECURITY DEFINER
SET search_path = public, pg_temp
AS $$
  SELECT EXISTS (
    SELECT 1 FROM public.trips t
    JOIN public.group_members gm ON gm.group_id = t.group_id
    WHERE t.id = p_trip_id
      AND gm.user_id = auth.uid()
      AND gm.status = 'ACTIVE'
  );
$$;

CREATE OR REPLACE FUNCTION public.is_active_trip_leader(p_trip_id uuid)
RETURNS boolean
LANGUAGE sql
STABLE
SECURITY DEFINER
SET search_path = public, pg_temp
AS $$
  SELECT EXISTS (
    SELECT 1 FROM public.trips t
    WHERE t.id = p_trip_id
      AND public.is_group_leader(t.group_id)
  );
$$;

REVOKE EXECUTE ON FUNCTION public.is_active_group_member(uuid) FROM public;
REVOKE EXECUTE ON FUNCTION public.is_group_leader(uuid) FROM public;
REVOKE EXECUTE ON FUNCTION public.is_active_trip_member(uuid) FROM public;
REVOKE EXECUTE ON FUNCTION public.is_active_trip_leader(uuid) FROM public;

GRANT EXECUTE ON FUNCTION public.is_active_group_member(uuid) TO authenticated;
GRANT EXECUTE ON FUNCTION public.is_group_leader(uuid) TO authenticated;
GRANT EXECUTE ON FUNCTION public.is_active_trip_member(uuid) TO authenticated;
GRANT EXECUTE ON FUNCTION public.is_active_trip_leader(uuid) TO authenticated;

-- ------------------------------------------------------------------------------
-- 4. Database Integrity Trigger: group_members
-- ------------------------------------------------------------------------------
CREATE OR REPLACE FUNCTION public.check_group_member_update_integrity()
RETURNS TRIGGER
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public, pg_temp
AS $$
BEGIN
    IF NEW.id IS DISTINCT FROM OLD.id THEN
        RAISE EXCEPTION 'Security Violation: id cannot be changed.';
    END IF;
    IF NEW.group_id IS DISTINCT FROM OLD.group_id THEN
        RAISE EXCEPTION 'Security Violation: group_id cannot be changed.';
    END IF;
    IF NEW.user_id IS DISTINCT FROM OLD.user_id THEN
        RAISE EXCEPTION 'Security Violation: user_id cannot be changed.';
    END IF;

    -- Non-leaders updating their own row cannot alter role or membership status
    IF auth.uid() = OLD.user_id AND NOT public.is_group_leader(OLD.group_id) THEN
        IF NEW.role IS DISTINCT FROM OLD.role THEN
            RAISE EXCEPTION 'Security Violation: Members cannot change their own role.';
        END IF;
        IF NEW.status IS DISTINCT FROM OLD.status THEN
            RAISE EXCEPTION 'Security Violation: Members cannot modify their membership status.';
        END IF;
    END IF;
    RETURN NEW;
END;
$$;

DROP TRIGGER IF EXISTS trg_group_members_integrity ON public.group_members;
CREATE TRIGGER trg_group_members_integrity
    BEFORE UPDATE ON public.group_members
    FOR EACH ROW
    EXECUTE FUNCTION public.check_group_member_update_integrity();

-- ------------------------------------------------------------------------------
-- 5. Database Integrity Trigger: destination_suggestions
-- ------------------------------------------------------------------------------
CREATE OR REPLACE FUNCTION public.check_suggestion_update_integrity()
RETURNS TRIGGER
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public, pg_temp
AS $$
BEGIN
    IF NEW.id IS DISTINCT FROM OLD.id THEN
        RAISE EXCEPTION 'Security Violation: id cannot be changed.';
    END IF;
    IF NEW.group_id IS DISTINCT FROM OLD.group_id THEN
        RAISE EXCEPTION 'Security Violation: group_id cannot be changed.';
    END IF;
    IF NEW.suggested_by IS DISTINCT FROM OLD.suggested_by THEN
        RAISE EXCEPTION 'Security Violation: suggested_by cannot be changed.';
    END IF;
    IF NEW.name IS DISTINCT FROM OLD.name OR 
       NEW.latitude IS DISTINCT FROM OLD.latitude OR 
       NEW.longitude IS DISTINCT FROM OLD.longitude THEN
        RAISE EXCEPTION 'Security Violation: Location and name of suggestion are immutable.';
    END IF;

    -- Author cancellation constraints
    IF auth.uid() = OLD.suggested_by AND NOT public.is_group_leader(OLD.group_id) THEN
        IF NEW.reviewed_by IS NOT NULL OR NEW.reviewed_at IS NOT NULL OR NEW.rejection_reason IS NOT NULL THEN
            RAISE EXCEPTION 'Security Violation: Author cannot populate reviewer fields on cancel.';
        END IF;
        IF NEW.status IS DISTINCT FROM 'REJECTED' THEN
            RAISE EXCEPTION 'Security Violation: Author may only cancel suggestion by setting status to REJECTED.';
        END IF;
    END IF;

    -- Leader review constraints
    IF public.is_group_leader(OLD.group_id) THEN
        IF NEW.status NOT IN ('APPROVED', 'REJECTED') THEN
            RAISE EXCEPTION 'Security Violation: Invalid review status transition.';
        END IF;
    END IF;

    RETURN NEW;
END;
$$;

DROP TRIGGER IF EXISTS trg_suggestion_integrity ON public.destination_suggestions;
CREATE TRIGGER trg_suggestion_integrity
    BEFORE UPDATE ON public.destination_suggestions
    FOR EACH ROW
    EXECUTE FUNCTION public.check_suggestion_update_integrity();

-- ------------------------------------------------------------------------------
-- 6. Database Integrity Trigger: sos_events
-- ------------------------------------------------------------------------------
CREATE OR REPLACE FUNCTION public.check_sos_update_integrity()
RETURNS TRIGGER
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public, pg_temp
AS $$
BEGIN
    IF NEW.id IS DISTINCT FROM OLD.id THEN
        RAISE EXCEPTION 'Security Violation: id cannot be changed.';
    END IF;
    IF NEW.user_id IS DISTINCT FROM OLD.user_id THEN
        RAISE EXCEPTION 'Security Violation: user_id cannot be changed on SOS.';
    END IF;
    IF NEW.group_id IS DISTINCT FROM OLD.group_id THEN
        RAISE EXCEPTION 'Security Violation: group_id cannot be changed on SOS.';
    END IF;
    IF NEW.trip_id IS DISTINCT FROM OLD.trip_id THEN
        RAISE EXCEPTION 'Security Violation: trip_id cannot be changed on SOS.';
    END IF;
    IF NEW.latitude IS DISTINCT FROM OLD.latitude OR 
       NEW.longitude IS DISTINCT FROM OLD.longitude OR 
       NEW.location IS DISTINCT FROM OLD.location THEN
        RAISE EXCEPTION 'Security Violation: Incident trigger coordinates and location are immutable.';
    END IF;
    IF NEW.triggered_at IS DISTINCT FROM OLD.triggered_at THEN
        RAISE EXCEPTION 'Security Violation: triggered_at timestamp is immutable.';
    END IF;

    -- Validate permitted status transitions
    IF OLD.status = 'RESOLVED' AND NEW.status IS DISTINCT FROM 'RESOLVED' THEN
        RAISE EXCEPTION 'Security Violation: Resolved SOS event cannot be reopened.';
    END IF;
    IF OLD.status = 'CANCELLED' AND NEW.status IS DISTINCT FROM 'CANCELLED' THEN
        RAISE EXCEPTION 'Security Violation: Cancelled SOS event cannot be reopened.';
    END IF;
    RETURN NEW;
END;
$$;

DROP TRIGGER IF EXISTS trg_sos_integrity ON public.sos_events;
CREATE TRIGGER trg_sos_integrity
    BEFORE UPDATE ON public.sos_events
    FOR EACH ROW
    EXECUTE FUNCTION public.check_sos_update_integrity();

-- ==============================================================================
-- 7. Table Policies
-- ==============================================================================

-- 1. PROFILES
CREATE POLICY "profiles_read_all" ON public.profiles
  FOR SELECT USING (auth.role() = 'authenticated');

CREATE POLICY "profiles_update_own" ON public.profiles
  FOR UPDATE USING (id = auth.uid())
  WITH CHECK (id = auth.uid());

CREATE POLICY "profiles_insert_own" ON public.profiles
  FOR INSERT WITH CHECK (id = auth.uid());

-- 2. USER_SETTINGS
CREATE POLICY "user_settings_own_all" ON public.user_settings
  FOR ALL USING (user_id = auth.uid())
  WITH CHECK (user_id = auth.uid());

-- 3. GROUPS
CREATE POLICY "groups_member_read" ON public.groups
  FOR SELECT USING (leader_id = auth.uid() OR public.is_active_group_member(id));

CREATE POLICY "groups_leader_insert" ON public.groups
  FOR INSERT WITH CHECK (leader_id = auth.uid());

CREATE POLICY "groups_leader_update" ON public.groups
  FOR UPDATE USING (public.is_group_leader(id))
  WITH CHECK (public.is_group_leader(id));

-- 4. GROUP_MEMBERS
CREATE POLICY "group_members_read" ON public.group_members
  FOR SELECT USING (user_id = auth.uid() OR public.is_active_group_member(group_id));

CREATE POLICY "group_members_insert" ON public.group_members
  FOR INSERT WITH CHECK (
    public.is_group_leader(group_id)
    OR (user_id = auth.uid() AND EXISTS (SELECT 1 FROM public.groups g WHERE g.id = group_id AND g.leader_id = auth.uid()))
  );

CREATE POLICY "group_members_leader_update" ON public.group_members
  FOR UPDATE USING (public.is_group_leader(group_id))
  WITH CHECK (public.is_group_leader(group_id));

CREATE POLICY "group_members_self_update" ON public.group_members
  FOR UPDATE USING (user_id = auth.uid() AND status = 'ACTIVE')
  WITH CHECK (user_id = auth.uid() AND role != 'LEADER');

-- 5. TRIPS
CREATE POLICY "trips_member_read" ON public.trips
  FOR SELECT USING (public.is_active_group_member(group_id));

CREATE POLICY "trips_leader_write" ON public.trips
  FOR ALL USING (public.is_group_leader(group_id))
  WITH CHECK (public.is_group_leader(group_id));

-- 6. ROUTES
CREATE POLICY "routes_member_read" ON public.routes
  FOR SELECT USING (public.is_active_trip_member(trip_id));

CREATE POLICY "routes_leader_write" ON public.routes
  FOR ALL USING (public.is_active_trip_leader(trip_id))
  WITH CHECK (public.is_active_trip_leader(trip_id));

-- 7. LOCATION_HISTORY & TRIP_ANALYTICS_SNAPSHOTS
CREATE POLICY "location_history_member_read" ON public.location_history
  FOR SELECT USING (public.is_active_trip_member(trip_id));

CREATE POLICY "location_history_self_insert" ON public.location_history
  FOR INSERT WITH CHECK (
    user_id = auth.uid() AND public.is_active_trip_member(trip_id)
  );

CREATE POLICY "trip_analytics_snapshots_member_read" ON public.trip_analytics_snapshots
  FOR SELECT USING (public.is_active_trip_member(trip_id));

-- 8. SOS_EVENTS
CREATE POLICY "sos_events_member_read" ON public.sos_events
  FOR SELECT USING (public.is_active_trip_member(trip_id));

CREATE POLICY "sos_events_member_insert" ON public.sos_events
  FOR INSERT WITH CHECK (
    user_id = auth.uid() AND public.is_active_trip_member(trip_id)
  );

CREATE POLICY "sos_events_update" ON public.sos_events
  FOR UPDATE USING (
    public.is_active_trip_member(trip_id)
    AND (user_id = auth.uid() OR public.is_active_trip_leader(trip_id))
  )
  WITH CHECK (
    public.is_active_trip_member(trip_id)
    AND (user_id = auth.uid() OR public.is_active_trip_leader(trip_id))
  );

-- 9. INTELLIGENCE_EVENTS & ALERTS
CREATE POLICY "intelligence_events_member_read" ON public.intelligence_events
  FOR SELECT USING (public.is_active_trip_member(trip_id));

CREATE POLICY "alerts_member_read" ON public.alerts
  FOR SELECT USING (public.is_active_group_member(group_id));

-- 10. NOTIFICATIONS
CREATE POLICY "notifications_own_read" ON public.notifications
  FOR SELECT USING (user_id = auth.uid());

CREATE POLICY "notifications_own_update" ON public.notifications
  FOR UPDATE USING (user_id = auth.uid())
  WITH CHECK (user_id = auth.uid());

-- 11. DESTINATION_SUGGESTIONS
CREATE POLICY "destination_suggestions_member_read" ON public.destination_suggestions
  FOR SELECT USING (public.is_active_group_member(group_id));

CREATE POLICY "destination_suggestions_member_insert" ON public.destination_suggestions
  FOR INSERT WITH CHECK (
    suggested_by = auth.uid() AND public.is_active_group_member(group_id)
  );

CREATE POLICY "destination_suggestions_leader_review" ON public.destination_suggestions
  FOR UPDATE USING (public.is_group_leader(group_id))
  WITH CHECK (public.is_group_leader(group_id) AND reviewed_by = auth.uid());

CREATE POLICY "destination_suggestions_owner_cancel" ON public.destination_suggestions
  FOR UPDATE USING (suggested_by = auth.uid() AND status = 'PENDING')
  WITH CHECK (suggested_by = auth.uid() AND status = 'REJECTED' AND reviewed_by IS NULL);
