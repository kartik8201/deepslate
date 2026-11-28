import type { FC } from 'react';
import {
  Bot,
  Clock,
  FolderGit2,
  GitBranch,
  GitCommitHorizontal,
} from 'lucide-react';
import type { Project, ProjectStatus } from '../types/dashboard';
import { ProgressBar } from './ProgressBar';

interface ProjectCardProps {
  project: Project;
  onSelect?: (project: Project) => void;
}

const STATUS_LABELS: Record<ProjectStatus, string> = {
  active: 'Active',
  building: 'Building',
  idle: 'Idle',
  archived: 'Archived',
};

export const ProjectCard: FC<ProjectCardProps> = ({ project, onSelect }) => {
  const completionPct =
    project.tasksTotal > 0
      ? Math.round((project.tasksCompleted / project.tasksTotal) * 100)
      : 0;

  return (
    <article
      className={`ds-card ds-project-card ds-accent-${project.accent}`}
      onClick={onSelect ? () => onSelect(project) : undefined}
      onKeyDown={
        onSelect
          ? (e) => {
              if (e.key === 'Enter' || e.key === ' ') {
                e.preventDefault();
                onSelect(project);
              }
            }
          : undefined
      }
      role={onSelect ? 'button' : undefined}
      tabIndex={onSelect ? 0 : undefined}
      style={onSelect ? { cursor: 'pointer' } : undefined}
    >
      <div className="ds-project-card-header">
        <div className="ds-project-title-wrap">
          <span className="ds-project-icon">
            <FolderGit2 size={16} />
          </span>
          <div>
            <h3 className="ds-project-name">{project.name}</h3>
            <span className="ds-project-repo">{project.repository}</span>
          </div>
        </div>
        <span className={`ds-badge ds-badge-${project.status}`}>
          <span className="ds-badge-dot" />
          {STATUS_LABELS[project.status]}
        </span>
      </div>

      <p className="ds-project-desc">{project.description}</p>

      <div className="ds-project-tags">
        <span className="ds-chip">{project.framework}</span>
        <span className="ds-chip ds-chip-mono">
          <GitBranch size={12} />
          {project.branch}
        </span>
      </div>

      <ProgressBar
        compact
        value={completionPct}
        tone={completionPct === 100 ? 'success' : project.accent}
        label="Task progress"
        metaText={`${project.tasksCompleted}/${project.tasksTotal} tasks`}
        ariaLabel={`${project.name} task progress`}
      />

      <div className="ds-project-footer">
        <div className="ds-project-metrics">
          <span className="ds-meta-item">
            <Bot size={13} />
            {project.activeAgents}{' '}
            {project.activeAgents === 1 ? 'agent' : 'agents'}
          </span>
          <span className="ds-meta-item">
            <GitCommitHorizontal size={13} />
            {project.commitsToday} today
          </span>
        </div>
        <span className="ds-meta-item ds-meta-muted">
          <Clock size={12} />
          {project.lastUpdated}
        </span>
      </div>
    </article>
  );
};
