import { useState } from 'react';
import type { FC } from 'react';
import { FolderGit2, Plus, Search } from 'lucide-react';
import type { Project, ProjectStatus } from '../types/dashboard';
import { ProjectCard } from './ProjectCard';
import { SectionHeader } from './SectionHeader';

interface ProjectsViewProps {
  projects: Project[];
  onOpenNewProject: () => void;
  onSelectProject: (project: Project) => void;
}

const FILTER_OPTIONS: Array<{ label: string; value: 'all' | ProjectStatus }> = [
  { label: 'All', value: 'all' },
  { label: 'Active', value: 'active' },
  { label: 'Building', value: 'building' },
  { label: 'Idle', value: 'idle' },
];

export const ProjectsView: FC<ProjectsViewProps> = ({
  projects,
  onOpenNewProject,
  onSelectProject,
}) => {
  const [query, setQuery] = useState('');
  const [statusFilter, setStatusFilter] = useState<'all' | ProjectStatus>('all');

  const filtered = projects.filter((project) => {
    const matchesStatus =
      statusFilter === 'all' || project.status === statusFilter;
    const normalized = query.trim().toLowerCase();
    const matchesQuery =
      !normalized ||
      project.name.toLowerCase().includes(normalized) ||
      project.description.toLowerCase().includes(normalized) ||
      project.framework.toLowerCase().includes(normalized);
    return matchesStatus && matchesQuery;
  });

  return (
    <div className="ds-dashboard">
      <header className="ds-page-header">
        <div>
          <h1 className="ds-page-title">Projects</h1>
          <p className="ds-page-subtitle">
            Manage indexed repositories, active branches, and attached agents.
          </p>
        </div>
        <button
          type="button"
          className="ds-btn ds-btn-primary"
          onClick={onOpenNewProject}
        >
          <Plus size={16} />
          <span>New Project</span>
        </button>
      </header>

      <div className="ds-toolbar">
        <div className="ds-search-box">
          <Search size={15} className="ds-search-icon" />
          <input
            type="search"
            placeholder="Filter projects by name, stack, or description..."
            value={query}
            onChange={(e) => setQuery(e.target.value)}
            aria-label="Filter projects"
          />
        </div>

        <div className="ds-filter-pills" role="group" aria-label="Status filter">
          {FILTER_OPTIONS.map((option) => (
            <button
              key={option.value}
              type="button"
              className={`ds-filter-pill ${statusFilter === option.value ? 'is-active' : ''}`}
              onClick={() => setStatusFilter(option.value)}
            >
              {option.label}
            </button>
          ))}
        </div>
      </div>

      <section className="ds-section">
        <SectionHeader
          title="Workspaces"
          icon={FolderGit2}
          count={filtered.length}
        />
        {filtered.length === 0 ? (
          <div className="ds-empty-state">
            <p>No projects match your current filter.</p>
          </div>
        ) : (
          <div className="ds-projects-grid">
            {filtered.map((project) => (
              <ProjectCard
                key={project.id}
                project={project}
                onSelect={onSelectProject}
              />
            ))}
          </div>
        )}
      </section>
    </div>
  );
};
