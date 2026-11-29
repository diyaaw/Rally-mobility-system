import psycopg
import pytest
import uuid

TEST_DB_URL = "postgresql://postgres:postgres@localhost:5432/postgres"

SCHEMA_SETUP_SQL = """
CREATE EXTENSION IF NOT EXISTS "uuid-ossp";

DO $$ BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'authenticated') THEN
        CREATE ROLE authenticated NOLOGIN;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'anon') THEN
        CREATE ROLE anon NOLOGIN;
    END IF;
END $$;

GRANT USAGE ON SCHEMA public TO authenticated, anon;
GRANT ALL ON ALL TABLES IN SCHEMA public TO authenticated;
GRANT ALL ON ALL SEQUENCES IN SCHEMA public TO authenticated;
GRANT ALL ON ALL ROUTINES IN SCHEMA public TO authenticated;
ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT ALL ON TABLES TO authenticated;
ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT ALL ON SEQUENCES TO authenticated;
ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT ALL ON ROUTINES TO authenticated;

CREATE SCHEMA IF NOT EXISTS auth;
GRANT USAGE ON SCHEMA auth TO authenticated, anon;
CREATE TABLE IF NOT EXISTS auth.users (
    id UUID PRIMARY KEY,
    email TEXT
);

CREATE OR REPLACE FUNCTION auth.uid() RETURNS UUID AS $$
    SELECT NULLIF(current_setting('request.jwt.claim.sub', true), '')::uuid;
$$ LANGUAGE sql STABLE;

CREATE OR REPLACE FUNCTION auth.role() RETURNS TEXT AS $$
    SELECT coalesce(nullif(current_setting('request.jwt.claim.role', true), ''), 'anon');
$$ LANGUAGE sql STABLE;

DO $$ BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_type WHERE typname = 'group_status') THEN
        CREATE TYPE group_status AS ENUM ('ACTIVE', 'COMPLETED', 'ARCHIVED');
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_type WHERE typname = 'journeymode') THEN
        CREATE TYPE journeymode AS ENUM ('MEETUP_FIRST', 'DIRECT_DESTINATION');
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_type WHERE typname = 'sessionstatus') THEN
        CREATE TYPE sessionstatus AS ENUM ('CREATED', 'MEETUP', 'READY', 'ACTIVE', 'PAUSED', 'COMPLETED', 'ARCHIVED');
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_type WHERE typname = 'member_role') THEN
        CREATE TYPE member_role AS ENUM ('LEADER', 'MEMBER');
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_type WHERE typname = 'member_status') THEN
        CREATE TYPE member_status AS ENUM ('ACTIVE', 'LEFT', 'REMOVED');
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_type WHERE typname = 'arrivalstatus') THEN
        CREATE TYPE arrivalstatus AS ENUM ('PENDING', 'ARRIVED', 'DEPARTED');
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_type WHERE typname = 'trip_status') THEN
        CREATE TYPE trip_status AS ENUM ('CREATED', 'ACTIVE', 'COMPLETED', 'CANCELLED');
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_type WHERE typname = 'sos_status') THEN
        CREATE TYPE sos_status AS ENUM ('ACTIVE', 'RESOLVED', 'CANCELLED');
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_type WHERE typname = 'suggestionstatus') THEN
        CREATE TYPE suggestionstatus AS ENUM ('PENDING', 'APPROVED', 'REJECTED');
    END IF;
END $$;

DROP TABLE IF EXISTS destination_suggestions CASCADE;
DROP TABLE IF EXISTS sos_events CASCADE;
DROP TABLE IF EXISTS trips CASCADE;
DROP TABLE IF EXISTS group_members CASCADE;
DROP TABLE IF EXISTS groups CASCADE;
DROP TABLE IF EXISTS profiles CASCADE;

CREATE TABLE profiles (
    id UUID PRIMARY KEY REFERENCES auth.users(id) ON DELETE CASCADE,
    full_name VARCHAR(150),
    avatar_url TEXT,
    created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL
);

CREATE TABLE groups (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    name VARCHAR(150) NOT NULL,
    join_code VARCHAR(20) UNIQUE NOT NULL,
    leader_id UUID REFERENCES profiles(id) ON DELETE SET NULL,
    journey_mode journeymode DEFAULT 'DIRECT_DESTINATION' NOT NULL,
    session_status sessionstatus DEFAULT 'CREATED',
    status group_status DEFAULT 'ACTIVE' NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL
);

CREATE TABLE group_members (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    group_id UUID NOT NULL REFERENCES groups(id) ON DELETE CASCADE,
    user_id UUID NOT NULL REFERENCES profiles(id) ON DELETE CASCADE,
    role member_role NOT NULL DEFAULT 'MEMBER',
    status member_status NOT NULL DEFAULT 'ACTIVE',
    arrival_status arrivalstatus NOT NULL DEFAULT 'PENDING',
    last_seen_at TIMESTAMP WITH TIME ZONE,
    joined_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
    CONSTRAINT uq_group_members_group_user UNIQUE (group_id, user_id)
);

CREATE TABLE trips (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    group_id UUID NOT NULL REFERENCES groups(id) ON DELETE RESTRICT,
    started_by UUID REFERENCES profiles(id) ON DELETE SET NULL,
    status trip_status DEFAULT 'ACTIVE' NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL
);

CREATE TABLE sos_events (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    group_id UUID NOT NULL REFERENCES groups(id) ON DELETE CASCADE,
    trip_id UUID NOT NULL REFERENCES trips(id) ON DELETE CASCADE,
    user_id UUID REFERENCES profiles(id) ON DELETE SET NULL,
    latitude FLOAT NOT NULL,
    longitude FLOAT NOT NULL,
    location TEXT NOT NULL,
    status sos_status NOT NULL DEFAULT 'ACTIVE',
    message TEXT,
    triggered_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
    resolved_at TIMESTAMP WITH TIME ZONE
);

CREATE TABLE destination_suggestions (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    group_id UUID NOT NULL REFERENCES groups(id) ON DELETE CASCADE,
    suggested_by UUID NOT NULL REFERENCES profiles(id) ON DELETE RESTRICT,
    name VARCHAR(255) NOT NULL,
    latitude FLOAT NOT NULL,
    longitude FLOAT NOT NULL,
    status suggestionstatus NOT NULL DEFAULT 'PENDING',
    reviewed_by UUID REFERENCES profiles(id) ON DELETE SET NULL,
    rejection_reason TEXT,
    reviewed_at TIMESTAMP WITH TIME ZONE,
    created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL
);

GRANT ALL ON ALL TABLES IN SCHEMA public TO authenticated;
GRANT ALL ON ALL SEQUENCES IN SCHEMA public TO authenticated;
GRANT ALL ON ALL ROUTINES IN SCHEMA public TO authenticated;
"""

RLS_POLICIES_AND_TRIGGERS_SQL = """
ALTER TABLE profiles ENABLE ROW LEVEL SECURITY;
ALTER TABLE groups ENABLE ROW LEVEL SECURITY;
ALTER TABLE group_members ENABLE ROW LEVEL SECURITY;
ALTER TABLE trips ENABLE ROW LEVEL SECURITY;
ALTER TABLE sos_events ENABLE ROW LEVEL SECURITY;
ALTER TABLE destination_suggestions ENABLE ROW LEVEL SECURITY;

ALTER TABLE profiles FORCE ROW LEVEL SECURITY;
ALTER TABLE groups FORCE ROW LEVEL SECURITY;
ALTER TABLE group_members FORCE ROW LEVEL SECURITY;
ALTER TABLE trips FORCE ROW LEVEL SECURITY;
ALTER TABLE sos_events FORCE ROW LEVEL SECURITY;
ALTER TABLE destination_suggestions FORCE ROW LEVEL SECURITY;

CREATE OR REPLACE FUNCTION public.is_active_group_member(p_group_id uuid)
RETURNS boolean LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public, pg_temp AS $$
  SELECT EXISTS (
    SELECT 1 FROM public.group_members gm
    WHERE gm.group_id = p_group_id AND gm.user_id = auth.uid() AND gm.status = 'ACTIVE'
  );
$$;

CREATE OR REPLACE FUNCTION public.is_group_leader(p_group_id uuid)
RETURNS boolean LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public, pg_temp AS $$
  SELECT EXISTS (
    SELECT 1 FROM public.groups g WHERE g.id = p_group_id AND g.leader_id = auth.uid()
  ) OR EXISTS (
    SELECT 1 FROM public.group_members gm
    WHERE gm.group_id = p_group_id AND gm.user_id = auth.uid() AND gm.role = 'LEADER' AND gm.status = 'ACTIVE'
  );
$$;

CREATE OR REPLACE FUNCTION public.is_active_trip_member(p_trip_id uuid)
RETURNS boolean LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public, pg_temp AS $$
  SELECT EXISTS (
    SELECT 1 FROM public.trips t
    JOIN public.group_members gm ON gm.group_id = t.group_id
    WHERE t.id = p_trip_id AND gm.user_id = auth.uid() AND gm.status = 'ACTIVE'
  );
$$;

CREATE OR REPLACE FUNCTION public.is_active_trip_leader(p_trip_id uuid)
RETURNS boolean LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public, pg_temp AS $$
  SELECT EXISTS (
    SELECT 1 FROM public.trips t WHERE t.id = p_trip_id AND public.is_group_leader(t.group_id)
  );
$$;

-- -----------------------------------------------------------------------------
-- Hardened Trigger 1: group_members integrity
-- -----------------------------------------------------------------------------
CREATE OR REPLACE FUNCTION public.check_group_member_update_integrity()
RETURNS TRIGGER LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp AS $$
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

    -- Non-leaders cannot modify their own role or status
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
    FOR EACH ROW EXECUTE FUNCTION public.check_group_member_update_integrity();

-- -----------------------------------------------------------------------------
-- Hardened Trigger 2: destination_suggestions integrity
-- -----------------------------------------------------------------------------
CREATE OR REPLACE FUNCTION public.check_suggestion_update_integrity()
RETURNS TRIGGER LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp AS $$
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

    -- Authors cancelling pending suggestion cannot touch reviewer fields
    IF auth.uid() = OLD.suggested_by AND NOT public.is_group_leader(OLD.group_id) THEN
        IF NEW.reviewed_by IS NOT NULL OR NEW.reviewed_at IS NOT NULL OR NEW.rejection_reason IS NOT NULL THEN
            RAISE EXCEPTION 'Security Violation: Author cannot populate reviewer fields on cancel.';
        END IF;
        IF NEW.status IS DISTINCT FROM 'REJECTED' THEN
            RAISE EXCEPTION 'Security Violation: Author may only cancel suggestion by setting status to REJECTED.';
        END IF;
    END IF;

    -- Leader review guards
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
    FOR EACH ROW EXECUTE FUNCTION public.check_suggestion_update_integrity();

-- -----------------------------------------------------------------------------
-- Hardened Trigger 3: sos_events integrity
-- -----------------------------------------------------------------------------
CREATE OR REPLACE FUNCTION public.check_sos_update_integrity()
RETURNS TRIGGER LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp AS $$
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

    -- Lifecycle state transition validation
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
    FOR EACH ROW EXECUTE FUNCTION public.check_sos_update_integrity();

-- -----------------------------------------------------------------------------
-- RLS Policies
-- -----------------------------------------------------------------------------

-- PROFILES
DROP POLICY IF EXISTS "profiles_read_all" ON public.profiles;
CREATE POLICY "profiles_read_all" ON public.profiles FOR SELECT USING (auth.role() = 'authenticated');
DROP POLICY IF EXISTS "profiles_update_own" ON public.profiles;
CREATE POLICY "profiles_update_own" ON public.profiles FOR UPDATE USING (id = auth.uid()) WITH CHECK (id = auth.uid());

-- GROUPS
DROP POLICY IF EXISTS "groups_member_read" ON public.groups;
CREATE POLICY "groups_member_read" ON public.groups FOR SELECT USING (leader_id = auth.uid() OR public.is_active_group_member(id));
DROP POLICY IF EXISTS "groups_leader_insert" ON public.groups;
-- Enforce authenticated user MUST be the leader_id (no leaderless groups)
CREATE POLICY "groups_leader_insert" ON public.groups FOR INSERT WITH CHECK (leader_id = auth.uid());
DROP POLICY IF EXISTS "groups_leader_update" ON public.groups;
CREATE POLICY "groups_leader_update" ON public.groups FOR UPDATE USING (public.is_group_leader(id)) WITH CHECK (public.is_group_leader(id));

-- GROUP_MEMBERS
DROP POLICY IF EXISTS "group_members_read" ON public.group_members;
CREATE POLICY "group_members_read" ON public.group_members FOR SELECT USING (user_id = auth.uid() OR public.is_active_group_member(group_id));

DROP POLICY IF EXISTS "group_members_insert" ON public.group_members;
CREATE POLICY "group_members_insert" ON public.group_members FOR INSERT WITH CHECK (
    public.is_group_leader(group_id)
    OR (user_id = auth.uid() AND EXISTS (SELECT 1 FROM public.groups g WHERE g.id = group_id AND g.leader_id = auth.uid()))
);

DROP POLICY IF EXISTS "group_members_leader_update" ON public.group_members;
CREATE POLICY "group_members_leader_update" ON public.group_members FOR UPDATE USING (public.is_group_leader(group_id)) WITH CHECK (public.is_group_leader(group_id));

DROP POLICY IF EXISTS "group_members_self_update" ON public.group_members;
CREATE POLICY "group_members_self_update" ON public.group_members FOR UPDATE USING (user_id = auth.uid() AND status = 'ACTIVE') WITH CHECK (user_id = auth.uid() AND role != 'LEADER');

-- TRIPS
DROP POLICY IF EXISTS "trips_member_read" ON public.trips;
CREATE POLICY "trips_member_read" ON public.trips FOR SELECT USING (public.is_active_group_member(group_id));
DROP POLICY IF EXISTS "trips_leader_write" ON public.trips;
CREATE POLICY "trips_leader_write" ON public.trips FOR ALL USING (public.is_group_leader(group_id)) WITH CHECK (public.is_group_leader(group_id));

-- SOS_EVENTS
DROP POLICY IF EXISTS "sos_events_member_read" ON public.sos_events;
CREATE POLICY "sos_events_member_read" ON public.sos_events FOR SELECT USING (public.is_active_trip_member(trip_id));
DROP POLICY IF EXISTS "sos_events_member_insert" ON public.sos_events;
CREATE POLICY "sos_events_member_insert" ON public.sos_events FOR INSERT WITH CHECK (user_id = auth.uid() AND public.is_active_trip_member(trip_id));
DROP POLICY IF EXISTS "sos_events_update" ON public.sos_events;
CREATE POLICY "sos_events_update" ON public.sos_events FOR UPDATE USING (
    public.is_active_trip_member(trip_id) AND (user_id = auth.uid() OR public.is_active_trip_leader(trip_id))
) WITH CHECK (
    public.is_active_trip_member(trip_id) AND (user_id = auth.uid() OR public.is_active_trip_leader(trip_id))
);

-- DESTINATION_SUGGESTIONS
DROP POLICY IF EXISTS "destination_suggestions_member_read" ON public.destination_suggestions;
CREATE POLICY "destination_suggestions_member_read" ON public.destination_suggestions FOR SELECT USING (public.is_active_group_member(group_id));

DROP POLICY IF EXISTS "destination_suggestions_member_insert" ON public.destination_suggestions;
CREATE POLICY "destination_suggestions_member_insert" ON public.destination_suggestions FOR INSERT WITH CHECK (
    suggested_by = auth.uid() AND public.is_active_group_member(group_id)
);

DROP POLICY IF EXISTS "destination_suggestions_leader_review" ON public.destination_suggestions;
CREATE POLICY "destination_suggestions_leader_review" ON public.destination_suggestions FOR UPDATE USING (
    public.is_group_leader(group_id)
) WITH CHECK (
    public.is_group_leader(group_id) AND reviewed_by = auth.uid()
);

DROP POLICY IF EXISTS "destination_suggestions_owner_cancel" ON public.destination_suggestions;
CREATE POLICY "destination_suggestions_owner_cancel" ON public.destination_suggestions FOR UPDATE USING (
    suggested_by = auth.uid() AND status = 'PENDING'
) WITH CHECK (
    suggested_by = auth.uid() AND status = 'REJECTED' AND reviewed_by IS NULL
);
"""

def set_auth(cursor, user_id, role="authenticated"):
    cursor.execute("RESET ROLE;")
    cursor.execute(f"SET request.jwt.claim.sub = '{user_id}';")
    cursor.execute(f"SET request.jwt.claim.role = '{role}';")
    cursor.execute("SET ROLE authenticated;")

def clear_auth(cursor):
    cursor.execute("RESET ROLE;")
    cursor.execute("RESET request.jwt.claim.sub;")
    cursor.execute("RESET request.jwt.claim.role;")

@pytest.fixture(scope="module")
def db_conn():
    conn = psycopg.connect(TEST_DB_URL, autocommit=True)
    with conn.cursor() as cur:
        cur.execute(SCHEMA_SETUP_SQL)
        cur.execute(RLS_POLICIES_AND_TRIGGERS_SQL)
    yield conn
    conn.close()

def test_rls_group_creation_leader_enforcement(db_conn):
    with db_conn.cursor() as cur:
        clear_auth(cur)
        u1 = uuid.uuid4()
        u2 = uuid.uuid4()
        cur.execute("INSERT INTO auth.users (id, email) VALUES (%s, 'u1@t.com'), (%s, 'u2@t.com')", (u1, u2))
        cur.execute("INSERT INTO profiles (id, full_name) VALUES (%s, 'Leader'), (%s, 'Impostor')", (u1, u2))

        set_auth(cur, u1)
        # 1. Leaderless group creation rejected
        with pytest.raises(psycopg.Error):
            cur.execute("INSERT INTO groups (name, join_code, leader_id) VALUES ('NoLeader', 'NL01', NULL)")

        # 2. Assigning someone else as leader on insert rejected
        with pytest.raises(psycopg.Error):
            cur.execute("INSERT INTO groups (name, join_code, leader_id) VALUES ('FakeLeader', 'FL01', %s)", (u2,))

        # 3. Legitimate group creation succeeds
        cur.execute("INSERT INTO groups (name, join_code, leader_id) VALUES ('Legit Group', 'LG01', %s) RETURNING id", (u1,))
        assert cur.fetchone() is not None

def test_rls_group_members_security(db_conn):
    with db_conn.cursor() as cur:
        clear_auth(cur)
        u1 = uuid.uuid4()
        u2 = uuid.uuid4()
        cur.execute("INSERT INTO auth.users (id, email) VALUES (%s, %s), (%s, %s)", (u1, 'u1@test.com', u2, 'u2@test.com'))
        cur.execute("INSERT INTO profiles (id, full_name) VALUES (%s, 'Leader 1'), (%s, 'Member 2')", (u1, u2))
        
        set_auth(cur, u1)
        cur.execute("INSERT INTO groups (name, join_code, leader_id) VALUES ('Group A', 'J100', %s) RETURNING id", (u1,))
        g1 = cur.fetchone()[0]
        cur.execute("INSERT INTO group_members (group_id, user_id, role, status) VALUES (%s, %s, 'LEADER', 'ACTIVE')", (g1, u1))
        
        cur.execute("INSERT INTO group_members (group_id, user_id, role, status) VALUES (%s, %s, 'MEMBER', 'ACTIVE') RETURNING id", (g1, u2))
        m2_id = cur.fetchone()[0]

        set_auth(cur, u2)
        # Member cannot promote self to LEADER
        with pytest.raises(psycopg.Error, match="Security Violation: Members cannot change their own role"):
            cur.execute("UPDATE group_members SET role = 'LEADER' WHERE id = %s", (m2_id,))

        # Member cannot change status
        with pytest.raises(psycopg.Error, match="Security Violation: Members cannot modify their membership status"):
            cur.execute("UPDATE group_members SET status = 'REMOVED' WHERE id = %s", (m2_id,))

        # Member cannot change group_id
        g2 = uuid.uuid4()
        with pytest.raises(psycopg.Error, match="Security Violation: group_id cannot be changed"):
            cur.execute("UPDATE group_members SET group_id = %s WHERE id = %s", (g2, m2_id))

        # Member CAN update arrival_status and last_seen_at
        cur.execute("UPDATE group_members SET arrival_status = 'ARRIVED', last_seen_at = now() WHERE id = %s", (m2_id,))
        cur.execute("SELECT arrival_status FROM group_members WHERE id = %s", (m2_id,))
        assert cur.fetchone()[0] == 'ARRIVED'

def test_rls_cross_group_leader_isolation(db_conn):
    with db_conn.cursor() as cur:
        clear_auth(cur)
        l1 = uuid.uuid4()
        l2 = uuid.uuid4()
        m1 = uuid.uuid4()
        cur.execute("INSERT INTO auth.users (id, email) VALUES (%s, %s), (%s, %s), (%s, %s)", 
                    (l1, 'l1@test.com', l2, 'l2@test.com', m1, 'm1@test.com'))
        cur.execute("INSERT INTO profiles (id, full_name) VALUES (%s, 'L1'), (%s, 'L2'), (%s, 'M1')", (l1, l2, m1))

        set_auth(cur, l1)
        cur.execute("INSERT INTO groups (name, join_code, leader_id) VALUES ('G1', 'J101', %s) RETURNING id", (l1,))
        g1 = cur.fetchone()[0]
        cur.execute("INSERT INTO group_members (group_id, user_id, role, status) VALUES (%s, %s, 'LEADER', 'ACTIVE')", (g1, l1))
        cur.execute("INSERT INTO group_members (group_id, user_id, role, status) VALUES (%s, %s, 'MEMBER', 'ACTIVE') RETURNING id", (g1, m1))
        m1_row_id = cur.fetchone()[0]

        set_auth(cur, l2)
        cur.execute("INSERT INTO groups (name, join_code, leader_id) VALUES ('G2', 'J102', %s) RETURNING id", (l2,))
        g2 = cur.fetchone()[0]
        cur.execute("INSERT INTO group_members (group_id, user_id, role, status) VALUES (%s, %s, 'LEADER', 'ACTIVE')", (g2, l2))

        # l2 cannot modify members of Group 1
        cur.execute("UPDATE group_members SET status = 'REMOVED' WHERE id = %s", (m1_row_id,))
        cur.execute("SELECT status FROM group_members WHERE id = %s", (m1_row_id,))
        assert cur.fetchone() is None

def test_rls_destination_suggestions_workflow(db_conn):
    with db_conn.cursor() as cur:
        clear_auth(cur)
        leader = uuid.uuid4()
        member = uuid.uuid4()
        outsider = uuid.uuid4()
        cur.execute("INSERT INTO auth.users (id, email) VALUES (%s, 'l@t.com'), (%s, 'm@t.com'), (%s, 'o@t.com')", (leader, member, outsider))
        cur.execute("INSERT INTO profiles (id, full_name) VALUES (%s, 'L'), (%s, 'M'), (%s, 'O')", (leader, member, outsider))

        set_auth(cur, leader)
        cur.execute("INSERT INTO groups (name, join_code, leader_id) VALUES ('Rally Group', 'J200', %s) RETURNING id", (leader,))
        g_id = cur.fetchone()[0]
        cur.execute("INSERT INTO group_members (group_id, user_id, role, status) VALUES (%s, %s, 'LEADER', 'ACTIVE')", (g_id, leader))
        cur.execute("INSERT INTO group_members (group_id, user_id, role, status) VALUES (%s, %s, 'MEMBER', 'ACTIVE')", (g_id, member))

        set_auth(cur, member)
        cur.execute("""
            INSERT INTO destination_suggestions (group_id, suggested_by, name, latitude, longitude)
            VALUES (%s, %s, 'Scenic Lake', 12.9716, 77.5946) RETURNING id
        """, (g_id, member))
        sug_id = cur.fetchone()[0]

        # Member cannot approve own suggestion
        with pytest.raises(psycopg.Error):
            cur.execute("UPDATE destination_suggestions SET status = 'APPROVED' WHERE id = %s", (sug_id,))

        # Member cannot populate reviewer fields on cancel
        with pytest.raises(psycopg.Error, match="Author cannot populate reviewer fields on cancel"):
            cur.execute("UPDATE destination_suggestions SET status = 'REJECTED', rejection_reason = 'Cancelled by me' WHERE id = %s", (sug_id,))

        # Member CAN cleanly cancel own suggestion
        cur.execute("UPDATE destination_suggestions SET status = 'REJECTED' WHERE id = %s", (sug_id,))
        cur.execute("SELECT status FROM destination_suggestions WHERE id = %s", (sug_id,))
        assert cur.fetchone()[0] == 'REJECTED'

def test_rls_sos_events_integrity(db_conn):
    with db_conn.cursor() as cur:
        clear_auth(cur)
        leader = uuid.uuid4()
        member = uuid.uuid4()
        cur.execute("INSERT INTO auth.users (id, email) VALUES (%s, 'sl@t.com'), (%s, 'sm@t.com')", (leader, member))
        cur.execute("INSERT INTO profiles (id, full_name) VALUES (%s, 'SL'), (%s, 'SM')", (leader, member))

        set_auth(cur, leader)
        cur.execute("INSERT INTO groups (name, join_code, leader_id) VALUES ('SOS Group', 'J300', %s) RETURNING id", (leader,))
        g_id = cur.fetchone()[0]
        cur.execute("INSERT INTO group_members (group_id, user_id, role, status) VALUES (%s, %s, 'LEADER', 'ACTIVE')", (g_id, leader))
        cur.execute("INSERT INTO group_members (group_id, user_id, role, status) VALUES (%s, %s, 'MEMBER', 'ACTIVE')", (g_id, member))

        cur.execute("INSERT INTO trips (group_id, started_by) VALUES (%s, %s) RETURNING id", (g_id, leader))
        t_id = cur.fetchone()[0]

        set_auth(cur, member)
        cur.execute("""
            INSERT INTO sos_events (group_id, trip_id, user_id, latitude, longitude, location, message)
            VALUES (%s, %s, %s, 12.9716, 77.5946, 'POINT(77.5946 12.9716)', 'Flat tire')
            RETURNING id
        """, (g_id, t_id, member))
        sos_id = cur.fetchone()[0]

        # Cannot change coordinates
        with pytest.raises(psycopg.Error, match="Incident trigger coordinates and location are immutable"):
            cur.execute("UPDATE sos_events SET latitude = 13.0 WHERE id = %s", (sos_id,))

        # Cannot change user_id
        with pytest.raises(psycopg.Error, match="user_id cannot be changed on SOS"):
            cur.execute("UPDATE sos_events SET user_id = %s WHERE id = %s", (leader, sos_id))

        # Initiator can resolve own SOS
        cur.execute("UPDATE sos_events SET status = 'RESOLVED', resolved_at = now() WHERE id = %s", (sos_id,))
        cur.execute("SELECT status FROM sos_events WHERE id = %s", (sos_id,))
        assert cur.fetchone()[0] == 'RESOLVED'

        # Cannot reopen resolved SOS
        with pytest.raises(psycopg.Error, match="Resolved SOS event cannot be reopened"):
            cur.execute("UPDATE sos_events SET status = 'ACTIVE' WHERE id = %s", (sos_id,))

def test_rls_profiles_security(db_conn):
    with db_conn.cursor() as cur:
        clear_auth(cur)
        u1 = uuid.uuid4()
        u2 = uuid.uuid4()
        cur.execute("INSERT INTO auth.users (id, email) VALUES (%s, 'p1@t.com'), (%s, 'p2@t.com')", (u1, u2))
        cur.execute("INSERT INTO profiles (id, full_name, avatar_url) VALUES (%s, 'Alice', 'https://avatar1.png'), (%s, 'Bob', 'https://avatar2.png')", (u1, u2))

        set_auth(cur, u1)
        cur.execute("SELECT id, full_name, avatar_url FROM profiles WHERE id = %s", (u2,))
        row = cur.fetchone()
        assert row[1] == 'Bob'

        cur.execute("UPDATE profiles SET full_name = 'Hacked' WHERE id = %s", (u2,))
        cur.execute("SELECT full_name FROM profiles WHERE id = %s", (u2,))
        assert cur.fetchone()[0] == 'Bob'

        cur.execute("UPDATE profiles SET full_name = 'Alice Smith' WHERE id = %s", (u1,))
        cur.execute("SELECT full_name FROM profiles WHERE id = %s", (u1,))
        assert cur.fetchone()[0] == 'Alice Smith'
