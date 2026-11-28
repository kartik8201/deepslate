import type { FC } from 'react';
import {
  Activity,
  ArrowUpRight,
  Bot,
  FolderGit2,
  GitCommitHorizontal,
  ListChecks,
  Plus,
  ShieldCheck,
  Terminal,
} from 'lucide-react';
import type {
  ActivityEvent,
  Agent,
  NavSection,
  Project,
  WorkspaceTask,
} from '../types/dashboard';
import { ActivityFeed } from './ActivityFeed';
import { AgentCard } from './AgentCard';
import { ProjectCard } from './ProjectCard';
import { SectionHeader } from './SectionHeader';
import { StatCard } from './StatCard';
import { TaskProgressCard } from './TaskProgressCard';

interface DashboardViewProps {
  developerName: string;
  projects: Project[];
  agents: Agent[];
  tasks: WorkspaceTask[];
  activities: ActivityEvent[];
  onOpenNewProject: () => void;
  onNavigate: (section: NavSection) => void;
  onSelectProject: (project: Project) => void;
  onToggleAgent: (agentId: string) => void;
  onAdvanceTask: (taskId: string) => void;
}

export const DashboardView: FC<DashboardViewProps> = ({
  developerName,
  projects,
  agents,
  tasks,
  activities,
  onOpenNewProject,
  onNavigate,
  onSelectProject,
  onToggleAgent,
  onAdvanceTask,
}) => {
  const runningAgentsCount = agents.filter(
    (agent) => agent.status === 'running' || agent.status === 'reviewing',
  ).length;
  const totalCommits = projects.reduce((sum, p) => sum + p.commitsToday, 0);
  const completedTasks = tasks.filter(
    (task) => task.status === 'completed',
  ).length;

  return (
    <div className="ds-dashboard">
      <header className="ds-welcome-banner">
        <div className="ds-welcome-copy">
          <div className="ds-eyebrow">
            <Terminal size={13} />
            <span>DEEPSLATE CONTROL PLANE</span>
            <span className="ds-eyebrow-pill">Mock Workspace</span>
          </div>
          <h1 className="ds-welcome-title">
            Welcome back, <span>{developerName}</span>
          </h1>
          <p className="ds-welcome-subtitle">
            Monitor active repositories, track autonomous agent execution, and
            inspect real-time task progress across your local cluster.
          </p>
        </div>

        <div className="ds-welcome-actions">
          <button
            type="button"
            className="ds-btn ds-btn-primary"
            onClick={onOpenNewProject}
          >
            <Plus size={16} />
            <span>New Project</span>
          </button>
        </div>
      </header>

      <section className="ds-stats-grid" aria-label="Workspace overview">
        <StatCard
          label="Active Projects"
          value={projects.length}
          delta="+1 this week"
          icon={FolderGit2}
          accent="violet"
        />
        <StatCard
          label="Active Agents"
          value={runningAgentsCount}
          delta={`${agents.length} total online`}
          icon={Bot}
          accent="blue"
        />
        <StatCard
          label="Tasks Completed"
          value={`${completedTasks}/${tasks.length}`}
          delta={`${totalCommits} commits today`}
          icon={GitCommitHorizontal}
          accent="violet"
        />
        <StatCard
          label="Sandbox Health"
          value="99.8%"
          delta="0 policy blocks"
          icon={ShieldCheck}
          accent="blue"
        />
      </section>

      <section className="ds-section" aria-label="Recent Projects">
        <SectionHeader
          title="Recent Projects"
          subtitle="Workspaces synced with local DEEPSLATE runtime"
          icon={FolderGit2}
          count={projects.length}
          action={
            <button
              type="button"
              className="ds-link-btn"
              onClick={() => onNavigate('projects')}
            >
              <span>View all</span>
              <ArrowUpRight size={14} />
            </button>
          }
        />
        <div className="ds-projects-grid">
          {projects.slice(0, 4).map((project) => (
            <ProjectCard
              key={project.id}
              project={project}
              onSelect={onSelectProject}
            />
          ))}
        </div>
      </section>

      <section className="ds-section" aria-label="Task Progress">
        <SectionHeader
          title="Task Progress"
          subtitle="Live execution milestones across active agent workflows"
          icon={ListChecks}
          count={tasks.length}
        />
        <div className="ds-tasks-grid">
          {tasks.map((task) => (
            <TaskProgressCard
              key={task.id}
              task={task}
              onAdvanceTask={onAdvanceTask}
            />
          ))}
        </div>
      </section>

      <section className="ds-section" aria-label="Agent Activity">
        <SectionHeader
          title="Agent Activity"
          subtitle="Running agents and real-time workspace event stream"
          icon={Activity}
          count={agents.length}
          action={
            <button
              type="button"
              className="ds-link-btn"
              onClick={() => onNavigate('agents')}
            >
              <span>Manage agents</span>
              <ArrowUpRight size={14} />
            </button>
          }
        />
        <div className="ds-lower-grid">
          <div className="ds-agents-grid">
            {agents.map((agent) => (
              <AgentCard
                key={agent.id}
                agent={agent}
                onToggleStatus={onToggleAgent}
              />
            ))}
          </div>
          <ActivityFeed events={activities} />
        </div>
      </section>
    </div>
  );
};
