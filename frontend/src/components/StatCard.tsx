import type { FC } from 'react';
import type { LucideIcon } from 'lucide-react';

interface StatCardProps {
  label: string;
  value: string | number;
  delta: string;
  icon: LucideIcon;
  accent: 'violet' | 'blue';
}

export const StatCard: FC<StatCardProps> = ({
  label,
  value,
  delta,
  icon: Icon,
  accent,
}) => {
  return (
    <article className={`ds-stat-card ds-accent-${accent}`}>
      <div className="ds-stat-top">
        <span className="ds-stat-label">{label}</span>
        <span className="ds-stat-icon">
          <Icon size={16} />
        </span>
      </div>
      <div className="ds-stat-bottom">
        <strong className="ds-stat-value">{value}</strong>
        <span className="ds-stat-delta">{delta}</span>
      </div>
    </article>
  );
};
