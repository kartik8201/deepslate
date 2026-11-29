import { useEffect, useState } from 'react';
import type { FC, FormEvent } from 'react';
import { AlertCircle, Eye, EyeOff, Lock, Mail, UserPlus, X } from 'lucide-react';
import { registerUser, type AuthResponse } from '../../api/client';

interface RegisterModalProps {
  isOpen: boolean;
  onClose: () => void;
  onSuccess: (auth: AuthResponse) => void;
}

const EMAIL_REGEX = /^[^\s@]+@[^\s@]+\.[^\s@]+$/;

export const RegisterModal: FC<RegisterModalProps> = ({
  isOpen,
  onClose,
  onSuccess,
}) => {
  const [email, setEmail] = useState('');
  const [password, setPassword] = useState('');
  const [confirmPassword, setConfirmPassword] = useState('');
  const [showPassword, setShowPassword] = useState(false);
  const [showConfirmPassword, setShowConfirmPassword] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);

  useEffect(() => {
    if (!isOpen) return;
    const handleKeyDown = (event: KeyboardEvent) => {
      if (event.key === 'Escape' && !loading) {
        onClose();
      }
    };
    window.addEventListener('keydown', handleKeyDown);
    return () => window.removeEventListener('keydown', handleKeyDown);
  }, [isOpen, loading, onClose]);

  if (!isOpen) return null;

  const handleClose = () => {
    if (loading) return;
    setError(null);
    onClose();
  };

  const handleSubmit = async (e: FormEvent<HTMLFormElement>) => {
    e.preventDefault();
    const trimmedEmail = email.trim();

    if (!trimmedEmail || !EMAIL_REGEX.test(trimmedEmail)) {
      setError('Please enter a valid email address.');
      return;
    }
    if (password.length < 8) {
      setError('Password must be at least 8 characters long.');
      return;
    }
    if (password !== confirmPassword) {
      setError('Passwords do not match.');
      return;
    }

    setError(null);
    setLoading(true);
    try {
      const auth = await registerUser(trimmedEmail, password);
      setEmail('');
      setPassword('');
      setConfirmPassword('');
      onSuccess(auth);
      onClose();
    } catch (err) {
      setError(
        err instanceof Error ? err.message : 'Registration failed. Please try again.',
      );
    } finally {
      setLoading(false);
    }
  };

  return (
    <div
      className="ds-modal-overlay"
      role="dialog"
      aria-modal="true"
      aria-labelledby="register-modal-title"
      onClick={handleClose}
    >
      <div className="ds-modal" onClick={(e) => e.stopPropagation()}>
        <div className="ds-modal-header">
          <div className="ds-modal-title-wrap">
            <span className="ds-section-icon-wrap">
              <UserPlus size={16} />
            </span>
            <div>
              <h2 id="register-modal-title" className="ds-modal-title">
                Create DEEPSLATE Account
              </h2>
              <p className="ds-modal-subtitle">
                Register to launch autonomous engineering workspaces
              </p>
            </div>
          </div>
          <button
            type="button"
            className="ds-icon-btn"
            onClick={handleClose}
            disabled={loading}
            aria-label="Close registration modal"
          >
            <X size={18} />
          </button>
        </div>

        <form className="ds-modal-form" onSubmit={handleSubmit} noValidate>
          <label className="ds-field" htmlFor="register-email">
            <span>Email address</span>
            <div className="ds-input-wrap">
              <Mail size={16} className="ds-input-icon" aria-hidden="true" />
              <input
                id="register-email"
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

          <label className="ds-field" htmlFor="register-password">
            <span>Password</span>
            <div className="ds-input-wrap">
              <Lock size={16} className="ds-input-icon" aria-hidden="true" />
              <input
                id="register-password"
                type={showPassword ? 'text' : 'password'}
                autoComplete="new-password"
                placeholder="Minimum 8 characters"
                value={password}
                onChange={(e) => setPassword(e.target.value)}
                disabled={loading}
                minLength={8}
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

          <label className="ds-field" htmlFor="register-confirm-password">
            <span>Confirm password</span>
            <div className="ds-input-wrap">
              <Lock size={16} className="ds-input-icon" aria-hidden="true" />
              <input
                id="register-confirm-password"
                type={showConfirmPassword ? 'text' : 'password'}
                autoComplete="new-password"
                placeholder="Re-enter your password"
                value={confirmPassword}
                onChange={(e) => setConfirmPassword(e.target.value)}
                disabled={loading}
                minLength={8}
                required
              />
              <button
                type="button"
                className="ds-input-toggle"
                onClick={() => setShowConfirmPassword((prev) => !prev)}
                aria-label={
                  showConfirmPassword ? 'Hide confirm password' : 'Show confirm password'
                }
                tabIndex={-1}
              >
                {showConfirmPassword ? <EyeOff size={16} /> : <Eye size={16} />}
              </button>
            </div>
          </label>

          {error && (
            <div className="ds-auth-error" role="alert">
              <AlertCircle size={16} className="ds-auth-error-icon" aria-hidden="true" />
              <span>{error}</span>
            </div>
          )}

          <div className="ds-modal-actions">
            <button
              type="button"
              className="ds-btn ds-btn-ghost"
              onClick={handleClose}
              disabled={loading}
            >
              Cancel
            </button>
            <button
              type="submit"
              className="ds-btn ds-btn-primary"
              disabled={loading}
            >
              {loading ? 'Creating Account...' : 'Create Account'}
            </button>
          </div>
        </form>

        <div className="ds-auth-footer ds-auth-footer-modal">
          <span>Already have an account?</span>
          <button
            type="button"
            className="ds-link-btn"
            onClick={handleClose}
            disabled={loading}
          >
            Back to Sign In
          </button>
        </div>
      </div>
    </div>
  );
};
