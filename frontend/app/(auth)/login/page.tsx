'use client';

import { useState } from 'react';
import Link from 'next/link';
import { useRouter } from 'next/navigation';
import { motion } from 'framer-motion';
import { Chrome, Github, ArrowRight } from 'lucide-react';
import AuthHero from '@/components/auth/AuthHero';
import SocialButton from '@/components/auth/SocialButton';
import AuthInput from '@/components/auth/AuthInput';
import { useAuth } from '@/lib/auth/AuthProvider';
import { supabase } from '@/lib/supabase/client';
import { loginSchema } from '@/lib/validation';

const STEPS = [
  { number: 1, text: 'Sign in to your account' },
  { number: 2, text: 'Open your live dashboard' },
  { number: 3, text: 'Pick up where you left off' },
];

type FieldErrors = {
  email?: string;
  password?: string;
};

export default function LoginPage() {
  const router = useRouter();
  const { signInWithPassword } = useAuth();
  const [email, setEmail] = useState('');
  const [password, setPassword] = useState('');
  const [loading, setLoading] = useState(false);

  const [error, setError] = useState('');
  const [fieldErrors, setFieldErrors] = useState<FieldErrors>({});

  const handleOAuth = async (provider: 'google' | 'github') => {
    if (loading) return;
    await supabase.auth.signInWithOAuth({
      provider,
      options: {
        redirectTo: `${window.location.origin}/dashboard`,
      },
    });
  };

  const handleSubmit = async (e?: React.FormEvent) => {
    e?.preventDefault();
    if (loading) return;

    setError('');
    const parsed = loginSchema.safeParse({ email, password });
    if (!parsed.success) {
      const nextErrors: FieldErrors = {};
      for (const issue of parsed.error.issues) {
        const key = issue.path[0] as keyof FieldErrors | undefined;
        if (key && !nextErrors[key]) {
          nextErrors[key] = issue.message;
        }
      }
      setFieldErrors(nextErrors);
      return;
    }

    setFieldErrors({});
    setLoading(true);

    const { error: signInError } = await signInWithPassword(
      parsed.data.email,
      parsed.data.password
    );

    if (signInError) {
      setError(signInError);
      setLoading(false);
    } else {
      let destination = '/dashboard';
      if (typeof window !== 'undefined') {
        const params = new URLSearchParams(window.location.search);
        const redirectParam = params.get('redirect');
        if (
          redirectParam &&
          redirectParam.startsWith('/') &&
          !redirectParam.startsWith('//') &&
          !redirectParam.startsWith('/login') &&
          !redirectParam.startsWith('/register')
        ) {
          destination = redirectParam;
        }
      }
      router.push(destination);
    }
  };

  return (
    <main className="flex min-h-screen w-full bg-background selection:bg-white/30 p-2 lg:h-screen lg:overflow-hidden lg:p-4 transition-all duration-500">
      <AuthHero
        heading="Welcome back"
        subtitle="Sign in to reconnect with your group."
        steps={STEPS}
        activeStep={1}
      />

      <div className="flex-1 flex flex-col items-center justify-center py-12 lg:py-6 px-4 sm:px-12 lg:px-16 xl:px-24 overflow-y-auto lg:overflow-hidden">
        <motion.div
          initial={{ opacity: 0 }}
          animate={{ opacity: 1 }}
          transition={{ duration: 0.8, ease: 'easeOut' }}
          className="w-full max-w-xl space-y-8 lg:space-y-6 sm:space-y-10"
        >
          <Link href="/" className="lg:hidden inline-flex items-center">
            <img
              src="/assets/new-rally-logo-transparent.png"
              alt="RALLY"
              className="h-7.5 w-auto object-contain opacity-90 hover:opacity-100 transition-opacity"
            />
          </Link>

          <div>
            <h2 className="text-3xl font-medium tracking-tight text-foreground">Sign in</h2>
            <p className="text-muted-foreground text-sm mt-1.5">Enter your credentials to access your dashboard.</p>
          </div>

          <div className="grid grid-cols-2 gap-4">
            <SocialButton icon={Chrome} label="Google" onClick={() => handleOAuth('google')} />
            <SocialButton icon={Github} label="Github" onClick={() => handleOAuth('github')} />
          </div>

          <div className="relative">
            <div className="absolute inset-0 flex items-center">
              <div className="w-full border-t border-border" />
            </div>
            <div className="relative flex justify-center">
              <span className="bg-background px-4 text-xs font-medium text-muted-foreground uppercase tracking-widest">
                Or
              </span>
            </div>
          </div>

          <form onSubmit={handleSubmit} noValidate className="space-y-4">
            {error && (
              <p role="alert" className="text-red-500 text-sm">
                {error}
              </p>
            )}
            <AuthInput
              label="Email"
              type="email"
              value={email}
              onChange={(val) => {
                setEmail(val);
                if (fieldErrors.email) setFieldErrors((prev) => ({ ...prev, email: undefined }));
              }}
              placeholder="name@company.com"
              autoComplete="email"
              disabled={loading}
              error={fieldErrors.email}
              required
            />
            <AuthInput
              label="Password"
              type="password"
              value={password}
              onChange={(val) => {
                setPassword(val);
                if (fieldErrors.password) setFieldErrors((prev) => ({ ...prev, password: undefined }));
              }}
              placeholder="••••••••"
              autoComplete="current-password"
              disabled={loading}
              error={fieldErrors.password}
              required
            />

            <button
              type="submit"
              disabled={loading}
              aria-busy={loading}
              className="w-full h-14 bg-foreground text-background font-semibold rounded-full hover:bg-white/90 active:scale-[0.98] transition-all mt-4 flex items-center justify-center gap-2 disabled:opacity-70 disabled:cursor-not-allowed"
            >
              {loading ? 'Signing In…' : 'Sign In'}
              {!loading && <ArrowRight className="w-4 h-4" />}
            </button>
          </form>

          <p className="text-center text-sm text-muted-foreground">
            Don&apos;t have an account?{' '}
            <Link href="/register" className="font-semibold text-foreground hover:underline">
              Create account
            </Link>
          </p>
        </motion.div>
      </div>
    </main>
  );
}
