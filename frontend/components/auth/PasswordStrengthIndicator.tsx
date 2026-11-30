'use client';

import { useMemo } from 'react';
import { CheckCircle2, Circle } from 'lucide-react';
import { getUtf8ByteLength } from '@/lib/validation';

export interface PasswordRuleResult {
  id: 'length' | 'uppercase' | 'lowercase' | 'number' | 'special';
  label: string;
  met: boolean;
}

export interface PasswordEvaluation {
  rules: PasswordRuleResult[];
  metCount: number;
  allFiveMet: boolean;
  passwordsMatch: boolean;
  strength: 'idle' | 'weak' | 'medium' | 'strong';
}

// Supports all standard ASCII special characters as well as UTF-8 symbols/emojis
const SPECIAL_CHAR_REGEX = /[!@#$%^&*()_+\-=\[\]{};':"\\|,.<>\/?]|[^A-Za-z0-9\s]/;

export function evaluatePasswordRules(
  password: string,
  confirmPassword?: string
): PasswordEvaluation {
  const hasValidLength =
    password.length >= 8 &&
    password.length <= 72 &&
    getUtf8ByteLength(password) <= 72;
  const hasUppercase = /[A-Z]/.test(password);
  const hasLowercase = /[a-z]/.test(password);
  const hasNumber = /[0-9]/.test(password);
  const hasSpecial = SPECIAL_CHAR_REGEX.test(password);

  const rules: PasswordRuleResult[] = [
    { id: 'length', label: '8–72 characters', met: hasValidLength },
    { id: 'uppercase', label: '1 uppercase letter (A–Z)', met: hasUppercase },
    { id: 'lowercase', label: '1 lowercase letter (a–z)', met: hasLowercase },
    { id: 'number', label: '1 number (0–9)', met: hasNumber },
    { id: 'special', label: '1 special symbol (!@#$…)', met: hasSpecial },
  ];

  const metCount = rules.filter((r) => r.met).length;
  const allFiveMet = metCount === rules.length;
  const passwordsMatch =
    typeof confirmPassword === 'string' &&
    confirmPassword.length > 0 &&
    confirmPassword === password;

  let strength: PasswordEvaluation['strength'] = 'idle';
  if (password.length > 0) {
    if (allFiveMet) strength = 'strong';
    else if (metCount >= 3) strength = 'medium';
    else strength = 'weak';
  }

  return { rules, metCount, allFiveMet, passwordsMatch, strength };
}

interface PasswordStrengthIndicatorProps {
  password: string;
  confirmPassword?: string;
  showMatchRule?: boolean;
}

export default function PasswordStrengthIndicator({
  password,
  confirmPassword = '',
  showMatchRule = true,
}: PasswordStrengthIndicatorProps) {
  const evaluation = useMemo(
    () => evaluatePasswordRules(password, confirmPassword),
    [password, confirmPassword]
  );

  const { rules, metCount, passwordsMatch, strength } = evaluation;

  const strengthLabel =
    strength === 'strong'
      ? 'Strong'
      : strength === 'medium'
        ? 'Medium'
        : strength === 'weak'
          ? 'Weak'
          : 'Enter a password';

  const strengthTextColor =
    strength === 'strong'
      ? 'text-emerald-500'
      : strength === 'medium'
        ? 'text-amber-500'
        : strength === 'weak'
          ? 'text-red-500'
          : 'text-muted-foreground';

  const barColor =
    strength === 'strong'
      ? 'bg-emerald-500'
      : strength === 'medium'
        ? 'bg-amber-500'
        : 'bg-red-500';

  // Map 0..5 met rules onto 4 visual segments
  const filledBars =
    metCount === 0 ? 0 : metCount <= 1 ? 1 : metCount <= 2 ? 2 : metCount <= 4 ? 3 : 4;

  const showMatchItem = showMatchRule && confirmPassword.length > 0;

  return (
    <div
      className="rounded-xl bg-card/60 border border-border/60 p-3 space-y-2.5"
      aria-live="polite"
    >
      {/* 4-bar strength meter */}
      <div className="space-y-1.5">
        <div className="flex items-center justify-between text-xs">
          <span className="text-muted-foreground">Password strength</span>
          <span className={`font-medium transition-colors ${strengthTextColor}`}>
            {strengthLabel}
          </span>
        </div>
        <div className="grid grid-cols-4 gap-1.5" aria-hidden="true">
          {[1, 2, 3, 4].map((segment) => (
            <div
              key={segment}
              className={`h-1.5 rounded-full transition-colors duration-200 ${
                segment <= filledBars ? barColor : 'bg-white/10'
              }`}
            />
          ))}
        </div>
      </div>

      {/* Real-time criteria checklist (fixed icon & text sizing prevents layout shift) */}
      <ul className="grid grid-cols-1 sm:grid-cols-2 gap-x-3 gap-y-1.5 text-xs">
        {rules.map((rule) => (
          <li
            key={rule.id}
            className={`flex items-center gap-2 transition-colors duration-150 font-medium ${
              rule.met ? 'text-emerald-500' : 'text-zinc-400'
            }`}
          >
            {rule.met ? (
              <CheckCircle2 className="w-3.5 h-3.5 shrink-0 text-emerald-500" aria-hidden="true" />
            ) : (
              <Circle className="w-3.5 h-3.5 shrink-0 text-zinc-500" aria-hidden="true" />
            )}
            <span>{rule.label}</span>
          </li>
        ))}

        {showMatchItem && (
          <li
            className={`flex items-center gap-2 transition-colors duration-150 font-medium ${
              passwordsMatch ? 'text-emerald-500' : 'text-zinc-400'
            }`}
          >
            {passwordsMatch ? (
              <CheckCircle2 className="w-3.5 h-3.5 shrink-0 text-emerald-500" aria-hidden="true" />
            ) : (
              <Circle className="w-3.5 h-3.5 shrink-0 text-zinc-500" aria-hidden="true" />
            )}
            <span>Passwords match</span>
          </li>
        )}
      </ul>
    </div>
  );
}

