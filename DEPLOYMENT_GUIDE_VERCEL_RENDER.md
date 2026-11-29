# RALLY — Production Deployment Guide: Render & Vercel

This guide provides end-to-end instructions for deploying the **RALLY** production stack:
- **Backend:** FastAPI on **Render** (Web Service)
- **Frontend:** Next.js 14 on **Vercel**
- **Database:** Supabase PostgreSQL with PostGIS
- **Realtime / Cache:** Upstash Redis (TLS)

---

## 1. Architecture & Connection Overview

```mermaid
flowchart TD
    Client["User Browser / Mobile"]
    Vercel["Frontend: Vercel (Next.js 14)"]
    Render["Backend: Render (FastAPI / Uvicorn)"]
    SupabaseDB[("Database: Supabase Postgres (PostGIS)")]
    SupabaseAuth["Auth: Supabase Auth (JWT)"]
    UpstashRedis[("Cache & Pub/Sub: Upstash Redis (TLS)")]

    Client -->|"HTTPS (Pages & UI)"| Vercel
    Client -->|"HTTPS (REST APIs)"| Render
    Client -->|"WSS (Live Telemetry & Tracking)"| Render
    Client -->|"Auth Signup / Login"| SupabaseAuth

    Render -->|"SQL / Session Pooler (port 5432)"| SupabaseDB
    Render -->|"Pub/Sub & Transient Telemetry"| UpstashRedis
    Render -->|"Verify Bearer JWT"| SupabaseAuth
```

---

## 2. Part 1: Render Deployment (FastAPI Backend)

### Step 1: Create Web Service
1. Log into your [Render Dashboard](https://dashboard.render.com).
2. Click **New +** -> **Web Service**.
3. Connect your GitHub repository: `https://github.com/keshavbanger/rally.git` (select branch `master`).

### Step 2: Configure Service Settings
| Setting | Recommended Value | Note |
| :--- | :--- | :--- |
| **Name** | `rally-backend` | Or your chosen service name |
| **Region** | `Singapore` or closest to Supabase | Keep close to `aws-0-ap-northeast-2` |
| **Branch** | `master` | Primary production branch |
| **Root Directory** | `backend` | **Crucial:** Points to FastAPI root |
| **Runtime** | `Python 3` | Python 3.11 / 3.12 |
| **Build Command** | `pip install -r requirements.txt` | Standard pip dependency installation |
| **Start Command** | `uvicorn app.main:app --host 0.0.0.0 --port $PORT` | Production async ASGI runner |
| **Plan** | `Free` (or Starter for no cold starts) | Optimized for pool size 5+10 |

---

### Step 3: Configure Render Environment Variables
In the Render Service Dashboard, navigate to **Environment** and add the following variables:

#### Core Infrastructure & Secrets
| Key | Example / Value | Description |
| :--- | :--- | :--- |
| `ENVIRONMENT` | `production` | Enforces production fail-fast validations |
| `DATABASE_URL` | `postgresql+psycopg://postgres.<ref>:<pwd>@aws-0-ap-northeast-2.pooler.supabase.com:5432/postgres` | Supabase Session Pooler connection string |
| `DIRECT_DATABASE_URL` | `postgresql+psycopg://postgres.<ref>:<pwd>@aws-0-ap-northeast-2.pooler.supabase.com:5432/postgres` | Direct connection for Alembic migrations |
| `REDIS_URL` | `rediss://default:<token>@pro-humpback-227773.upstash.io:6379` | Active Upstash Redis TLS connection string |
| `SUPABASE_URL` | `https://<project-ref>.supabase.co` | Supabase API project endpoint |
| `SUPABASE_ANON_KEY` | `eyJhbGci...` | Supabase Anon Key (from Supabase dashboard) |
| `SUPABASE_SERVICE_ROLE_KEY` | `eyJhbGci...` | Supabase Service Role Key (Keep secret) |
| `JWT_SECRET` | `09673179-b284-450c-967c-6776f559b775` | Supabase JWT Secret for token verification |
| `JWT_ALGORITHM` | `HS256` | Standard JWT algorithm |

#### Connection Pool & Performance Knobs
| Key | Value | Description |
| :--- | :--- | :--- |
| `DATABASE_POOL_SIZE` | `5` | Base persistent SQLAlchemy pool connections |
| `DATABASE_MAX_OVERFLOW` | `10` | Maximum burst connections (Total max = 15) |
| `DATABASE_POOL_TIMEOUT_SECONDS` | `30` | Timeout before giving up on pooled connection |
| `DATABASE_POOL_RECYCLE_SECONDS` | `300` | Proactively recycles connections before Supabase idle prune |
| `MAX_WS_CONNECTIONS_PER_USER` | `3` | Limits concurrent tabs per member |

#### CORS & Security
| Key | Example / Value | Description |
| :--- | :--- | :--- |
| `FRONTEND_URL` | `https://<your-app>.vercel.app` | Allowed CORS origin (comma-separated if multiple) |
| `CORS_ALLOWED_ORIGINS` | `https://<your-app>.vercel.app` | Explicit CORS match |
| `DEMO_MODE` | `false` | **Must be false** in production |
| `ENABLE_DOCS` | `false` | Disables `/docs` and `/redoc` in public production |

Click **Save Changes** and allow Render to trigger the initial deployment.

---

## 3. Part 2: Vercel Deployment (Next.js 14 Frontend)

### Step 1: Import Project to Vercel
1. Log into your [Vercel Dashboard](https://vercel.com).
2. Click **Add New...** -> **Project**.
3. Import the GitHub repository: `https://github.com/keshavbanger/rally.git`.

### Step 2: Configure Build & Root Directory
In the Project Configuration screen:
- **Framework Preset:** `Next.js`
- **Root Directory:** Click **Edit** and select `frontend`.
- **Build Command:** `npm run build` (or leave default `next build`)
- **Output Directory:** Leave default (`.next`)
- **Install Command:** Leave default (`npm install` / `npm ci`)

---

### Step 3: Configure Vercel Environment Variables
Add the following client-side environment variables in Vercel:

| Key | Example Value | Description |
| :--- | :--- | :--- |
| `NEXT_PUBLIC_API_URL` | `https://<your-render-backend>.onrender.com` | Render FastAPI base URL (use `https://`, **no trailing slash**) |
| `NEXT_PUBLIC_WS_URL` | `wss://<your-render-backend>.onrender.com` | Render WebSocket base URL (use `wss://`, **no trailing slash**) |
| `NEXT_PUBLIC_SUPABASE_URL` | `https://<project-ref>.supabase.co` | Supabase Project URL |
| `NEXT_PUBLIC_SUPABASE_ANON_KEY` | `eyJhbGciOiJIUzI1NiIsInR5cCI6...` | Public Supabase anonymous client key |
| `NEXT_PUBLIC_GOOGLE_MAPS_API_KEY` | `AIzaSy...` | Google Maps API key (optional; Leaflet fallback available) |

Click **Deploy**. Vercel will build the Next.js application (generating static/dynamic pages) and assign a production URL: `https://<your-app>.vercel.app`.

---

## 4. Part 3: Synchronizing CORS & Domain Bindings

Once Vercel finishes deploying, you will receive your live domain (e.g., `https://rally-delta.vercel.app`):

1. **Update Render Environment:**
   - Go to your **Render Backend** -> **Environment**.
   - Update `FRONTEND_URL` and `CORS_ALLOWED_ORIGINS` to match your Vercel domain:
     ```env
     FRONTEND_URL=https://rally-delta.vercel.app
     CORS_ALLOWED_ORIGINS=https://rally-delta.vercel.app
     ```
   - Click **Save Changes**. Render will redeploy with CORS permissions active for your Vercel frontend.

2. **Supabase Auth Redirect URL (Crucial):**
   - Open [Supabase Dashboard](https://supabase.com/dashboard) -> **Authentication** -> **URL Configuration**.
   - Set **Site URL** to: `https://<your-app>.vercel.app`
   - In **Redirect URLs**, add:
     - `https://<your-app>.vercel.app/**`
     - `https://<your-app>.vercel.app/auth/callback`
   - This ensures email confirmation and magic links redirect to your production frontend.

---

## 5. Post-Deployment Verification Checklist

Execute these preflight checks against your live production deployment:

### 1. Verify Backend Health & Redis Integration
Run this curl command in your terminal:
```bash
curl -s https://<your-render-backend>.onrender.com/api/v1/health
```
**Expected Response:**
```json
{
  "status": "ok",
  "database": "connected",
  "redis": "connected",
  "intelligence_worker": "running",
  "version": "0.1.0"
}
```
> [!IMPORTANT]
> If `"redis"` returns `"unreachable"` or `"not_configured"`, check `REDIS_URL` in Render. If `"database"` returns `"unreachable"`, check `DATABASE_URL`.

### 2. Verify Readiness Probe
```bash
curl -I https://<your-render-backend>.onrender.com/api/v1/health/ready
```
**Expected Response:**
```http
HTTP/2 200 
content-type: application/json
```

### 3. Verify Live Frontend Access
1. Open `https://<your-app>.vercel.app` in your browser.
2. Sign up or log in with an email account.
3. Create a test group. Copy the 6-character Rally Join Code.
4. Join the group from a second device / incognito browser.
5. Verify live map rendering and WebSocket real-time position updates.

---

## 6. Troubleshooting Common Production Issues

### Issue A: CORS Error in Browser Console (`Access-Control-Allow-Origin`)
- **Cause:** `FRONTEND_URL` on Render does not match the exact Vercel URL (e.g. missing `https://`, trailing slash, or mismatched subdomain).
- **Fix:** Update `FRONTEND_URL=https://<your-app>.vercel.app` on Render and ensure no trailing slash exists.

### Issue B: WebSocket Handshake 403 / Disconnected
- **Cause:** JWT token expired or invalid user profile.
- **Fix:** Confirm `JWT_SECRET` on Render matches your Supabase Project JWT secret exactly.

### Issue C: Render Free Tier Cold Starts (~50s delay)
- **Cause:** Render Free Tier spins down after 15 minutes of inactivity.
- **Mitigation:** Use an external cron ping (such as [cron-job.org](https://cron-job.org) or UptimeRobot) to ping `https://<your-backend>.onrender.com/api/v1/health` every 10 minutes, or upgrade to Render Starter tier ($7/month).
