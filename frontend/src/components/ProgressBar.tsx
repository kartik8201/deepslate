import type { FC } from 'react';

export type ProgressTone = 'violet' | 'blue' | 'success' | 'warning';

interface ProgressBarProps {
  value: number;
  label?: string;
  metaText?: string;
  tone?: ProgressTone;
  ariaLabel?: string;
  compact?: boolean;
}

export const ProgressBar: FC<ProgressBarProps> = ({
  value,
  label,
  metaText,
  tone = 'violet',
  ariaLabel,
  compact = false,
}) => {
  const clamped = Math.max(0, Math.min(100, Math.round(value)));

  return (
    <div className={`ds-progress ${compact ? 'is-compact' : ''}`}>
      {(label || metaText) && (
        <div className="ds-progress-header">
          {label && <span className="ds-progress-label">{label}</span>}
          <span className="ds-progress-pct">{metaText ?? `${clamped}%`}</span>
        </div>
      )}
      <div
        className="ds-progress-track"
        role="progressbar"
        aria-label={ariaLabel ?? label ?? 'Task progress'}
        aria-valuenow={clamped}
        aria-valuemin={0}
        aria-valuemax={100}
      >
        <div
          className={`ds-progress-fill ds-progress-${tone}`}
          style={{ width: `${clamped}%` }}
        />
      </div>
    </div>
  );
};
