import type { FC, ReactNode } from 'react';
import type { LucideIcon } from 'lucide-react';

interface SectionHeaderProps {
  title: string;
  subtitle?: string;
  icon: LucideIcon;
  count?: number;
  action?: ReactNode;
}

export const SectionHeader: FC<SectionHeaderProps> = ({
  title,
  subtitle,
  icon: Icon,
  count,
  action,
}) => {
  return (
    <div className="ds-section-header">
      <div className="ds-section-title-group">
        <div className="ds-section-icon-wrap">
          <Icon size={16} />
        </div>
        <div>
          <div className="ds-section-title-row">
            <h2 className="ds-section-title">{title}</h2>
            {count !== undefined && (
              <span className="ds-section-count">{count}</span>
            )}
          </div>
          {subtitle && <p className="ds-section-subtitle">{subtitle}</p>}
        </div>
      </div>
      {action && <div className="ds-section-action">{action}</div>}
    </div>
  );
};
