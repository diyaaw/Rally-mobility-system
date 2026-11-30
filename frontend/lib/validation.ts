import { z } from 'zod';

/**
 * Shared Email & Password Validation Utilities (Zod)
 *
 * Security considerations:
 * - Email sanitization trims leading/trailing whitespace and normalizes to lowercase
 *   to prevent duplicate accounts (`User@Domain.com ` vs `user@domain.com`).
 * - Strict RFC 5322-aligned regex + 254-char cap (RFC 5321 path limit) + no consecutive
 *   dots (`..`), while preserving valid plus-addressing (`user+rally@domain.com`).
 * - Password max length capped at 72 UTF-8 bytes to prevent bcrypt DoS / silent truncation.
 * - Leading/trailing whitespace is explicitly rejected on signup/reset so accidental
 *   spaces don't cause silent lockouts.
 * - Common breached/weak patterns and email-prefix reuse are blocked client-side
 *   (and mirrored on the FastAPI backend).
 */

export const EMAIL_MAX_LENGTH = 254;
export const PASSWORD_MIN_LENGTH = 8;
export const PASSWORD_MAX_BYTES = 72;

// RFC 5322-aligned regex allowing plus addressing (+), dots, hyphens, underscores in local part,
// and requiring valid domain labels with a TLD of at least 2 alphabetic characters.
const STRICT_EMAIL_REGEX =
  /^[a-z0-9!#$%&'*+/=?^_`{|}~-]+(?:\.[a-z0-9!#$%&'*+/=?^_`{|}~-]+)*@(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$/;

// Common breached / weak password patterns (stored lowercase for case-insensitive matching)
const COMMON_WEAK_PASSWORDS = new Set([
  'password',
  'password1',
  'password123',
  'password123!',
  'p@ssword1',
  'p@ssw0rd',
  '12345678',
  '123456789',
  '1234567890',
  'qwerty123',
  'qwerty123!',
  'admin123',
  'admin123!',
  'welcome1',
  'welcome1!',
  'letmein1!',
  'rally123!',
  'changeme1!',
]);

/**
 * Returns the UTF-8 byte length of a string (for bcrypt 72-byte limit enforcement).
 */
export function getUtf8ByteLength(value: string): number {
  return new TextEncoder().encode(value).length;
}

/**
 * Sanitizes an email address by trimming whitespace and normalizing to lowercase.
 */
export function sanitizeEmail(raw: string): string {
  return raw.trim().toLowerCase();
}

/**
 * Validates and sanitizes an email address.
 * Supports plus-addressing (e.g., `user+rally@domain.com`), rejects consecutive dots,
 * and enforces the 254-character RFC 5321 maximum.
 */
export const emailSchema = z
  .string({ required_error: 'Email is required.' })
  .transform((val) => sanitizeEmail(val))
  .superRefine((val, ctx) => {
    if (!val) {
      ctx.addIssue({
        code: z.ZodIssueCode.custom,
        message: 'Email is required.',
      });
      return;
    }
    if (val.length > EMAIL_MAX_LENGTH) {
      ctx.addIssue({
        code: z.ZodIssueCode.custom,
        message: `Email must be at most ${EMAIL_MAX_LENGTH} characters.`,
      });
      return;
    }
    if (val.includes('..')) {
      ctx.addIssue({
        code: z.ZodIssueCode.custom,
        message: 'Email cannot contain consecutive dots.',
      });
      return;
    }
    const [localPart] = val.split('@');
    if (localPart && localPart.length > 64) {
      ctx.addIssue({
        code: z.ZodIssueCode.custom,
        message: 'Email local part must be at most 64 characters.',
      });
      return;
    }
    if (!STRICT_EMAIL_REGEX.test(val)) {
      ctx.addIssue({
        code: z.ZodIssueCode.custom,
        message: 'Please enter a valid email address (e.g., name@example.com).',
      });
    }
  });

/**
 * Strict password policy schema for registration and password reset.
 * Allows arbitrary UTF-8 (unicode, emojis, symbols) without truncation,
 * while enforcing complexity, byte bounds, and weak-pattern rejection.
 */
export const passwordPolicySchema = z
  .string({ required_error: 'Password is required.' })
  .superRefine((val, ctx) => {
    if (!val) {
      ctx.addIssue({
        code: z.ZodIssueCode.custom,
        message: 'Password is required.',
      });
      return;
    }
    if (val !== val.trim()) {
      ctx.addIssue({
        code: z.ZodIssueCode.custom,
        message: 'Password cannot start or end with spaces.',
      });
      return;
    }
    if (val.length < PASSWORD_MIN_LENGTH) {
      ctx.addIssue({
        code: z.ZodIssueCode.custom,
        message: `Password must be at least ${PASSWORD_MIN_LENGTH} characters.`,
      });
      return;
    }
    if (getUtf8ByteLength(val) > PASSWORD_MAX_BYTES) {
      ctx.addIssue({
        code: z.ZodIssueCode.custom,
        message: `Password must be at most ${PASSWORD_MAX_BYTES} bytes.`,
      });
      return;
    }
    if (!/[A-Z]/.test(val)) {
      ctx.addIssue({
        code: z.ZodIssueCode.custom,
        message: 'Password must contain at least 1 uppercase letter.',
      });
      return;
    }
    if (!/[a-z]/.test(val)) {
      ctx.addIssue({
        code: z.ZodIssueCode.custom,
        message: 'Password must contain at least 1 lowercase letter.',
      });
      return;
    }
    if (!/[0-9]/.test(val)) {
      ctx.addIssue({
        code: z.ZodIssueCode.custom,
        message: 'Password must contain at least 1 number.',
      });
      return;
    }
    // Any non-alphanumeric, non-whitespace character (covers ASCII symbols & unicode/emojis)
    if (!/[^A-Za-z0-9\s]/.test(val)) {
      ctx.addIssue({
        code: z.ZodIssueCode.custom,
        message: 'Password must contain at least 1 special character.',
      });
      return;
    }
    if (COMMON_WEAK_PASSWORDS.has(val.toLowerCase())) {
      ctx.addIssue({
        code: z.ZodIssueCode.custom,
        message: 'This password is too common. Please choose a stronger password.',
      });
    }
  });

/**
 * Login schema: validates & sanitizes email and enforces non-empty password
 * with leading/trailing space warning, without leaking signup complexity rules.
 */
export const loginSchema = z.object({
  email: emailSchema,
  password: z
    .string({ required_error: 'Password is required.' })
    .min(1, 'Password is required.')
    .refine((val) => val === val.trim(), {
      message: 'Password cannot start or end with spaces. Check for accidental whitespace.',
    })
    .refine((val) => getUtf8ByteLength(val) <= PASSWORD_MAX_BYTES, {
      message: `Password must be at most ${PASSWORD_MAX_BYTES} bytes.`,
    }),
});

/**
 * Registration schema: enforces email sanitization, password policy,
 * email-prefix similarity check, and password === confirmPassword matching.
 */
export const registerSchema = z
  .object({
    firstName: z
      .string()
      .transform((v) => v.trim())
      .refine((v) => v.length >= 1, 'First name is required.')
      .refine((v) => v.length <= 50, 'First name must be at most 50 characters.'),
    lastName: z
      .string()
      .transform((v) => v.trim())
      .refine((v) => v.length >= 1, 'Last name is required.')
      .refine((v) => v.length <= 50, 'Last name must be at most 50 characters.'),
    email: emailSchema,
    password: passwordPolicySchema,
    confirmPassword: z.string({ required_error: 'Please confirm your password.' }),
  })
  .superRefine((data, ctx) => {
    if (data.password !== data.confirmPassword) {
      ctx.addIssue({
        code: z.ZodIssueCode.custom,
        path: ['confirmPassword'],
        message: 'Passwords do not match.',
      });
    }

    // Reject passwords that contain the user's email prefix (when prefix >= 3 chars)
    const emailPrefix = data.email.split('@')[0]?.split('+')[0]?.toLowerCase();
    if (emailPrefix && emailPrefix.length >= 3 && data.password.toLowerCase().includes(emailPrefix)) {
      ctx.addIssue({
        code: z.ZodIssueCode.custom,
        path: ['password'],
        message: 'Password cannot contain your email username.',
      });
    }
  });

export type LoginInput = z.infer<typeof loginSchema>;
export type RegisterInput = z.infer<typeof registerSchema>;

