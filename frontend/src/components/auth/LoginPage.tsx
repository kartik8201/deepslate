import { useState } from 'react';
import type { FC, FormEvent } from 'react';
import { AlertCircle, Eye, EyeOff, Lock, Mail, Sparkles } from 'lucide-react';
import { loginUser, type AuthResponse } from '../../api/client';
import { Logo } from '../Logo';

interface LoginPageProps {
  onSuccess: (auth: AuthResponse) => void;
  onOpenRegister: () => void;
}

const EMAIL_REGEX = /^[^\s@]+@[^\s@]+\.[^\s@]+$/;

export const LoginPage: FC<LoginPageProps> = ({
  onSuccess,
  onOpenRegister,
}) => {
  const [email, setEmail] = useState('');
  const [password, setPassword] = useState('');
  const [showPassword, setShowPassword] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);

  const handleSubmit = async (e: FormEvent<HTMLFormElement>) => {
    e.preventDefault();
    const trimmedEmail = email.trim();

    if (!trimmedEmail || !EMAIL_REGEX.test(trimmedEmail)) {
      setError('Please enter a valid email address.');
      return;
    }
    if (!password) {
      setError('Please enter your password.');
      return;
    }

    setError(null);
    setLoading(true);
    try {
      const auth = await loginUser(trimmedEmail, password);
      onSuccess(auth);
    } catch (err) {
      setError(
        err instanceof Error ? err.message : 'Unable to sign in. Please try again.',
      );
    } finally {
      setLoading(false);
    }
  };

  return (
    <div className="ds-auth-shell">
      <div className="ds-ambient-glow" aria-hidden="true" />

      <div className="ds-auth-card">
        <div className="ds-auth-brand">
          <Logo />
        </div>

        <div className="ds-auth-heading-wrap">
          <div className="ds-eyebrow">
            <Sparkles size={13} />
            <span>AUTONOMOUS ENGINEERING WORKSPACE</span>
          </div>
          <h1 className="ds-auth-title">Welcome back</h1>
          <p className="ds-auth-subtitle">
            Sign in to orchestrate projects, inspect agent pipelines, and manage your workspaces.
          </p>
        </div>

        <form className="ds-auth-form" onSubmit={handleSubmit} noValidate>
          <label className="ds-field" htmlFor="login-email">
            <span>Email address</span>
            <div className="ds-input-wrap">
              <Mail size={16} className="ds-input-icon" aria-hidden="true" />
              <input
                id="login-email"
                type="email"
                autoComplete="email"
                placeholder="you@deepslate.dev"
                value={email}
                onChange={(e) => setEmail(e.target.value)}
                disabled={loading}
                autoFocus
                required
              />
            </div>
          </label>

          <label className="ds-field" htmlFor="login-password">
            <span>Password</span>
            <div className="ds-input-wrap">
              <Lock size={16} className="ds-input-icon" aria-hidden="true" />
              <input
                id="login-password"
                type={showPassword ? 'text' : 'password'}
                autoComplete="current-password"
                placeholder="Enter your password"
                value={password}
                onChange={(e) => setPassword(e.target.value)}
                disabled={loading}
                required
              />
              <button
                type="button"
                className="ds-input-toggle"
                onClick={() => setShowPassword((prev) => !prev)}
                aria-label={showPassword ? 'Hide password' : 'Show password'}
                tabIndex={-1}
              >
                {showPassword ? <EyeOff size={16} /> : <Eye size={16} />}
              </button>
            </div>
          </label>

          {error && (
            <div className="ds-auth-error" role="alert">
              <AlertCircle size={16} className="ds-auth-error-icon" aria-hidden="true" />
              <span>{error}</span>
            </div>
          )}

          <button
            type="submit"
            className="ds-btn ds-btn-primary ds-auth-submit"
            disabled={loading}
          >
            {loading ? 'Signing in...' : 'Sign In'}
          </button>
        </form>

        <div className="ds-auth-footer">
          <span>Don&apos;t have an account?</span>
          <button
            type="button"
            className="ds-link-btn"
            onClick={onOpenRegister}
            disabled={loading}
          >
            Create an account
          </button>
        </div>
      </div>
    </div>
  );
};
