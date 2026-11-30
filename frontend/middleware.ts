import { createServerClient } from '@supabase/ssr';
import { NextResponse, type NextRequest } from 'next/server';

/**
 * Next.js 14 Edge Middleware for Authentication & Route Guarding.
 *
 * Security considerations:
 * - Uses `@supabase/ssr` `createServerClient` to read and transparently refresh
 *   Supabase Auth cookies on incoming requests.
 * - Protects `/dashboard`, `/trip/*`, `/rally/*`, `/create-group`, `/join-group`,
 *   and `/settings` before page components render.
 * - Uses `supabase.auth.getUser()` rather than `getSession()` alone so the JWT
 *   is verified against Supabase Auth rather than trusting raw cookie payloads.
 * - Sanitizes the `redirect` query parameter (internal relative path only) to
 *   prevent open-redirect vulnerabilities and login-redirect loops.
 */

const PROTECTED_PREFIXES = [
  '/dashboard',
  '/trip',
  '/rally',
  '/create-group',
  '/join-group',
  '/settings',
];

function isProtectedRoute(pathname: string): boolean {
  return PROTECTED_PREFIXES.some(
    (prefix) => pathname === prefix || pathname.startsWith(`${prefix}/`)
  );
}

export async function middleware(request: NextRequest) {
  const { pathname, search } = request.nextUrl;

  if (!isProtectedRoute(pathname)) {
    return NextResponse.next();
  }

  let response = NextResponse.next({
    request: {
      headers: request.headers,
    },
  });

  const supabaseUrl = process.env.NEXT_PUBLIC_SUPABASE_URL;
  const supabaseAnonKey = process.env.NEXT_PUBLIC_SUPABASE_ANON_KEY;

  if (!supabaseUrl || !supabaseAnonKey) {
    // Fail closed on protected routes if Supabase env vars are missing
    const loginUrl = new URL('/login', request.url);
    return NextResponse.redirect(loginUrl);
  }

  const supabase = createServerClient(supabaseUrl, supabaseAnonKey, {
    cookies: {
      getAll() {
        return request.cookies.getAll();
      },
      setAll(cookiesToSet) {
        cookiesToSet.forEach(({ name, value }) => {
          request.cookies.set(name, value);
        });
        response = NextResponse.next({
          request: {
            headers: request.headers,
          },
        });
        cookiesToSet.forEach(({ name, value, options }) => {
          response.cookies.set(name, value, options);
        });
      },
    },
  });

  // Verify the authenticated user with Supabase Auth (also triggers cookie refresh if needed)
  let isAuthenticated = false;
  try {
    const {
      data: { user },
      error,
    } = await supabase.auth.getUser();
    isAuthenticated = Boolean(user && !error);
  } catch {
    isAuthenticated = false;
  }

  if (!isAuthenticated) {
    const loginUrl = new URL('/login', request.url);
    const targetPath = `${pathname}${search}`;
    if (
      targetPath.startsWith('/') &&
      !targetPath.startsWith('//') &&
      !targetPath.startsWith('/login') &&
      !targetPath.startsWith('/register')
    ) {
      loginUrl.searchParams.set('redirect', targetPath);
    }
    return NextResponse.redirect(loginUrl);
  }

  return response;
}

export const config = {
  matcher: [
    '/dashboard/:path*',
    '/trip/:path*',
    '/rally/:path*',
    '/create-group/:path*',
    '/join-group/:path*',
    '/settings/:path*',
  ],
};

