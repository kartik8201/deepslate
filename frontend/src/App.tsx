import { useState } from 'react';
import { Menu, Plus } from 'lucide-react';
import { AgentsView } from './components/AgentsView';
import { DashboardView } from './components/DashboardView';
import { Logo } from './components/Logo';
import { NewProjectModal } from './components/NewProjectModal';
import { ProjectsView } from './components/ProjectsView';
import { SettingsView } from './components/SettingsView';
import { Sidebar } from './components/Sidebar';
import {
  INITIAL_ACTIVITIES,
  INITIAL_AGENTS,
  INITIAL_PROJECTS,
  INITIAL_SETTINGS,
  INITIAL_TASKS,
} from './data/mockData';
import type {
  ActivityEvent,
  Agent,
  NavSection,
  Project,
  WorkspaceSettings,
  WorkspaceTask,
} from './types/dashboard';
import './App.css';

function App() {
  const [activeSection, setActiveSection] = useState<NavSection>('dashboard');
  const [isSidebarOpen, setIsSidebarOpen] = useState(false);
  const [isNewProjectOpen, setIsNewProjectOpen] = useState(false);

  const [projects, setProjects] = useState<Project[]>(INITIAL_PROJECTS);
  const [agents, setAgents] = useState<Agent[]>(INITIAL_AGENTS);
  const [tasks, setTasks] = useState<WorkspaceTask[]>(INITIAL_TASKS);
  const [activities, setActivities] =
    useState<ActivityEvent[]>(INITIAL_ACTIVITIES);
  const [settings, setSettings] = useState<WorkspaceSettings>(INITIAL_SETTINGS);

  const activeAgentCount = agents.filter(
    (agent) => agent.status === 'running' || agent.status === 'reviewing',
  ).length;

  const handleCreateProject = (
    draft: Omit<
      Project,
      'id' | 'lastUpdated' | 'commitsToday' | 'tasksCompleted' | 'tasksTotal'
    >,
  ) => {
    const newProject: Project = {
      ...draft,
      id: `proj-${Date.now()}`,
      lastUpdated: 'Just now',
      commitsToday: 0,
      tasksCompleted: 0,
      tasksTotal: 3,
    };

    const starterTask: WorkspaceTask = {
      id: `task-${Date.now()}`,
      title: `Initialize ${newProject.name} workspace index`,
      projectName: newProject.name,
      agentName: 'Slate-Architect-01',
      status: 'in_progress',
      stepsCompleted: 1,
      totalSteps: 3,
      eta: '~4m left',
    };

    const newActivity: ActivityEvent = {
      id: `act-${Date.now()}`,
      type: 'agent',
      title: `Created workspace ${newProject.name}`,
      description: `Initialized ${newProject.framework} repository on branch ${newProject.branch}.`,
      actor: settings.developerName,
      projectName: newProject.name,
      timestamp: 'Just now',
      status: 'success',
    };

    setProjects((prev) => [newProject, ...prev]);
    setTasks((prev) => [starterTask, ...prev]);
    setActivities((prev) => [newActivity, ...prev]);
  };

  const handleToggleAgent = (agentId: string) => {
    setAgents((prev) =>
      prev.map((agent) => {
        if (agent.id !== agentId) return agent;
        if (agent.status === 'running') {
          return { ...agent, status: 'paused' };
        }
        if (agent.status === 'paused') {
          return { ...agent, status: 'running' };
        }
        return agent;
      }),
    );
  };

  const handleAdvanceTask = (taskId: string) => {
    setTasks((prev) =>
      prev.map((task) => {
        if (task.id !== taskId) return task;
        if (task.status === 'completed') {
          return {
            ...task,
            stepsCompleted: 1,
            status: 'in_progress',
            eta: '~8m left',
          };
        }
        const nextSteps = Math.min(task.totalSteps, task.stepsCompleted + 1);
        const isDone = nextSteps >= task.totalSteps;
        return {
          ...task,
          stepsCompleted: nextSteps,
          status: isDone
            ? 'completed'
            : nextSteps === task.totalSteps - 1
              ? 'verifying'
              : 'in_progress',
          eta: isDone ? 'Done' : '~2m left',
        };
      }),
    );
  };

  return (
    <div className="ds-shell">
      <div className="ds-ambient-glow" aria-hidden="true" />

      <Sidebar
        activeSection={activeSection}
        onSelectSection={setActiveSection}
        isOpen={isSidebarOpen}
        onClose={() => setIsSidebarOpen(false)}
        projectCount={projects.length}
        activeAgentCount={activeAgentCount}
        developerName={settings.developerName}
        roleTitle={settings.roleTitle}
      />

      <div className="ds-main-column">
        <header className="ds-mobile-topbar">
          <div className="ds-mobile-topbar-left">
            <button
              type="button"
              className="ds-icon-btn"
              onClick={() => setIsSidebarOpen(true)}
              aria-label="Open navigation menu"
            >
              <Menu size={20} />
            </button>
            <Logo compact />
            <span className="ds-mobile-brand">DEEPSLATE</span>
          </div>
          <button
            type="button"
            className="ds-btn ds-btn-primary ds-btn-sm"
            onClick={() => setIsNewProjectOpen(true)}
          >
            <Plus size={14} />
            <span>New</span>
          </button>
        </header>

        <main className="ds-main-content">
          {activeSection === 'dashboard' && (
            <DashboardView
              developerName={settings.developerName}
              projects={projects}
              agents={agents}
              tasks={tasks}
              activities={activities}
              onOpenNewProject={() => setIsNewProjectOpen(true)}
              onNavigate={setActiveSection}
              onToggleAgent={handleToggleAgent}
              onAdvanceTask={handleAdvanceTask}
            />
          )}

          {activeSection === 'projects' && (
            <ProjectsView
              projects={projects}
              onOpenNewProject={() => setIsNewProjectOpen(true)}
            />
          )}

          {activeSection === 'agents' && (
            <AgentsView agents={agents} onToggleAgent={handleToggleAgent} />
          )}

          {activeSection === 'settings' && (
            <SettingsView
              settings={settings}
              onUpdateSettings={setSettings}
            />
          )}
        </main>
      </div>

      <NewProjectModal
        isOpen={isNewProjectOpen}
        onClose={() => setIsNewProjectOpen(false)}
        onCreate={handleCreateProject}
      />
    </div>
  );
}

export default App;
