import type { FC } from 'react';
import {
  Bot,
  GitCommitHorizontal,
  Hammer,
  Rocket,
  ShieldAlert,
} from 'lucide-react';
import type { ActivityEvent, ActivityType } from '../types/dashboard';

interface ActivityFeedProps {
  events: ActivityEvent[];
}

const ACTIVITY_ICONS: Record<ActivityType, typeof Bot> = {
  agent: Bot,
  build: Hammer,
  commit: GitCommitHorizontal,
  security: ShieldAlert,
  deploy: Rocket,
};

export const ActivityFeed: FC<ActivityFeedProps> = ({ events }) => {
  return (
    <div className="ds-card ds-activity-card">
      <ul className="ds-activity-list">
        {events.map((event) => {
          const Icon = ACTIVITY_ICONS[event.type];
          return (
            <li key={event.id} className="ds-activity-item">
              <div className={`ds-activity-icon ds-activity-${event.status}`}>
                <Icon size={15} />
              </div>
              <div className="ds-activity-body">
                <div className="ds-activity-top">
                  <span className="ds-activity-title">{event.title}</span>
                  <span className="ds-activity-time">{event.timestamp}</span>
                </div>
                <p className="ds-activity-desc">{event.description}</p>
                <div className="ds-activity-meta">
                  <span className="ds-chip ds-chip-mono">{event.projectName}</span>
                  <span className="ds-activity-actor">by {event.actor}</span>
                </div>
              </div>
            </li>
          );
        })}
      </ul>
    </div>
  );
};
