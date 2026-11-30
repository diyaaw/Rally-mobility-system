'use client';

import { createBrowserClient as createSupabaseBrowserClient } from '@supabase/ssr';
import type { SupabaseClient } from '@supabase/supabase-js';
import { env } from '@/lib/env';

/**
 * Browser-side Supabase client singleton using @supabase/ssr.
 *
 * Security considerations:
 * - Using `createBrowserClient` from `@supabase/ssr` persists session tokens in
 *   cookies rather than solely in `localStorage`. This allows Next.js Edge
 *   Middleware (`frontend/middleware.ts`) to inspect and refresh the session
 *   before protected pages render.
 * - Singleton on `globalThis` prevents multiple GoTrueClient instances and
 *   duplicate token-refresh timers across React Fast Refresh / mounts.
 */
interface GlobalWithSupabase {
  __rally_supabase_client__?: SupabaseClient;
}

const globalStore = (typeof globalThis !== 'undefined' ? globalThis : window) as unknown as GlobalWithSupabase;

export function getSupabaseClient(): SupabaseClient {
  if (globalStore.__rally_supabase_client__) {
    return globalStore.__rally_supabase_client__;
  }

  const supabaseUrl = env.supabaseUrl || 'https://placeholder.supabase.co';
  const supabaseAnonKey = env.supabaseAnonKey || 'placeholder-anon-key';

  const client = createSupabaseBrowserClient(supabaseUrl, supabaseAnonKey, {
    auth: {
      persistSession: true,
      autoRefreshToken: true,
      detectSessionInUrl: true,
    },
  });

  globalStore.__rally_supabase_client__ = client;
  return client;
}

export const createBrowserClient = (): SupabaseClient => getSupabaseClient();

export const supabase: SupabaseClient = getSupabaseClient();
