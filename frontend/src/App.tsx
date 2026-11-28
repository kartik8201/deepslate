import { useCallback, useEffect, useState } from 'react';
import { LogOut, Menu, Plus } from 'lucide-react';
import {
  cancelTask,
  createProject,
  createTask,
  getStoredToken,
  getTaskEvents,
  listProjects,
  listProjectTasks,
  loginUser,
  registerUser,
  retryTask,
  setStoredToken,
  type ApiProject,
  type ApiTask,
  type ApiTaskEvent,
} from './api/client';
import { AgentsView } from './components/AgentsView';
import { DashboardView } from './components/DashboardView';
import { Logo } from './components/Logo';
import { NewProjectModal } from './components/NewProjectModal';
import { ProjectDetailsView } from './components/ProjectDetailsView';
import { ProjectsView } from './components/ProjectsView';
import { SettingsView } from './components/SettingsView';
import { Sidebar } from './components/Sidebar';
import { INITIAL_AGENTS, INITIAL_SETTINGS } from './data/mockData';
import type {
  ActivityEvent,
  Agent,
  NavSection,
  Project,
  WorkspaceSettings,
  WorkspaceTask,
} from './types/dashboard';
import './App.css';

const ACTIVE_TASK_STATUSES = new Set([
  'QUEUED',
  'PLANNING',
  'ARCHITECTING',
  'DEVELOPING',
  'TESTING',
]);

function mapTaskStatus(status: string): WorkspaceTask['status'] {
  if (status === 'COMPLETED') return 'completed';
  if (status === 'TESTING') return 'verifying';
  if (status === 'QUEUED' || status === 'PENDING') return 'queued';
  return 'in_progress';
}

function mapTaskSteps(status: string): number {
  switch (status) {
    case 'PLANNING':
      return 1;
    case 'ARCHITECTING':
      return 2;
    case 'DEVELOPING':
      return 3;
    case 'TESTING':
      return 4;
    case 'COMPLETED':
      return 4;
    default:
      return 0;
  }
}

function mapApiProject(p: ApiProject, tasks: ApiTask[]): Project {
  const completed = tasks.filter((t) => t.status === 'COMPLETED').length;
  const hasActive = tasks.some((t) => ACTIVE_TASK_STATUSES.has(t.status));
  return {
    id: p.id,
    name: p.name,
    description: p.description || 'Autonomous software engineering workspace',
    framework: 'DEEPSLATE',
    status: hasActive ? 'active' : 'active',
    branch: 'main',
    repository: p.workspace_id,
    activeAgents: hasActive ? 1 : 0,
    lastUpdated: new Date(p.created_at).toLocaleDateString(),
    commitsToday: 0,
    tasksCompleted: completed,
    tasksTotal: tasks.length,
    accent: 'violet',
  };
}

function mapApiTask(t: ApiTask, projectName: string): WorkspaceTask {
  return {
    id: t.id,
    title: t.requirement.slice(0, 72),
    projectName,
    agentName: t.status,
    status: mapTaskStatus(t.status),
    stepsCompleted: mapTaskSteps(t.status),
    totalSteps: 4,
    eta: t.status === 'COMPLETED' ? 'Done' : t.status === 'FAILED' ? 'Failed' : 'Running',
  };
}

function mapApiEvent(ev: ApiTaskEvent, projectName: string): ActivityEvent {
  const msg =
    typeof ev.data?.message === 'string'
      ? ev.data.message
      : ev.type.replace('.', ' ');
  return {
    id: ev.event_id,
    type: ev.type.startsWith('tool') ? 'build' : 'agent',
    title: ev.type,
    description: msg,
    actor:
      typeof ev.data?.agent_name === 'string' ? ev.data.agent_name : 'Orchestrator',
    projectName,
    timestamp: new Date(ev.timestamp).toLocaleTimeString(),
    status: ev.type.includes('failed') ? 'warning' : 'success',
  };
}

function App() {
  const [token, setToken] = useState<string | null>(() => getStoredToken());
  const [authMode, setAuthMode] = useState<'login' | 'register'>('login');
  const [email, setEmail] = useState('');
  const [password, setPassword] = useState('');
  const [authError, setAuthError] = useState<string | null>(null);
  const [authLoading, setAuthLoading] = useState(false);

  const [activeSection, setActiveSection] = useState<NavSection>('dashboard');
  const [isSidebarOpen, setIsSidebarOpen] = useState(false);
  const [isNewProjectOpen, setIsNewProjectOpen] = useState(false);

  const [projects, setProjects] = useState<Project[]>([]);
  const [agents, setAgents] = useState<Agent[]>(INITIAL_AGENTS);
  const [tasks, setTasks] = useState<WorkspaceTask[]>([]);
  const [activities, setActivities] = useState<ActivityEvent[]>([]);
  const [rawTasks, setRawTasks] = useState<ApiTask[]>([]);
  const [eventsByTask, setEventsByTask] = useState<Record<string, ApiTaskEvent[]>>({});
  const [selectedProjectId, setSelectedProjectId] = useState<string | null>(null);
  const [settings, setSettings] = useState<WorkspaceSettings>(INITIAL_SETTINGS);
  const [apiError, setApiError] = useState<string | null>(null);

  const refreshWorkspace = useCallback(async () => {
    if (!token) return;
    try {
      const apiProjects = await listProjects();
      const allTasks: ApiTask[] = [];
      const mappedProjects: Project[] = [];
      const mappedTasks: WorkspaceTask[] = [];
      const mappedEvents: ActivityEvent[] = [];
      const nextEventsByTask: Record<string, ApiTaskEvent[]> = {};

      for (const p of apiProjects) {
        const pTasks = await listProjectTasks(p.id);
        allTasks.push(...pTasks);
        mappedProjects.push(mapApiProject(p, pTasks));
        for (const t of pTasks) {
          mappedTasks.push(mapApiTask(t, p.name));
          const evs = await getTaskEvents(t.id);
          nextEventsByTask[t.id] = evs;
          for (const ev of evs.slice(-5).reverse()) {
            mappedEvents.push(mapApiEvent(ev, p.name));
          }
        }
      }

      setProjects(mappedProjects);
      setRawTasks(allTasks);
      setTasks(mappedTasks);
      setEventsByTask(nextEventsByTask);
      setActivities(mappedEvents);
      setApiError(null);
    } catch (err) {
      setApiError(err instanceof Error ? err.message : 'Failed to load workspace');
    }
  }, [token]);

  useEffect(() => {
    const id = window.setTimeout(() => {
      void refreshWorkspace();
    }, 0);
    return () => window.clearTimeout(id);
  }, [refreshWorkspace]);

  useEffect(() => {
    const hasActive = rawTasks.some((t) => ACTIVE_TASK_STATUSES.has(t.status));
    if (!token || !hasActive) return undefined;
    const timer = window.setInterval(() => {
      void refreshWorkspace();
    }, 3000);
    return () => window.clearInterval(timer);
  }, [token, rawTasks, refreshWorkspace]);

  const activeAgentCount = agents.filter(
    (agent) => agent.status === 'running' || agent.status === 'reviewing',
  ).length;

  const handleAuthSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    setAuthError(null);
    setAuthLoading(true);
    try {
      const res =
        authMode === 'login'
          ? await loginUser(email, password)
          : await registerUser(email, password);
      setToken(res.access_token);
      setSettings((prev) => ({ ...prev, developerName: res.user.email }));
    } catch (err) {
      setAuthError(err instanceof Error ? err.message : 'Authentication failed');
    } finally {
      setAuthLoading(false);
    }
  };

  const handleLogout = () => {
    setStoredToken(null);
    setToken(null);
    setProjects([]);
    setTasks([]);
    setActivities([]);
    setRawTasks([]);
  };

  const handleCreateProject = async (
    draft: Omit<
      Project,
      'id' | 'lastUpdated' | 'commitsToday' | 'tasksCompleted' | 'tasksTotal'
    >,
  ) => {
    try {
      const created = await createProject(draft.name, draft.description);
      if (draft.description && draft.description.trim().length >= 10) {
        await createTask(created.id, draft.description.trim());
      }
      await refreshWorkspace();
    } catch (err) {
      setApiError(err instanceof Error ? err.message : 'Failed to create project');
    }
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

  const handleAdvanceTask = () => {
    void refreshWorkspace();
  };

  const handleSelectProject = (project: Project) => {
    setSelectedProjectId(project.id);
    setActiveSection('projects');
  };

  const handleCreateTask = async (
    projectId: string,
    requirement: string,
    modelPreference?: string,
  ) => {
    await createTask(projectId, requirement, modelPreference);
    await refreshWorkspace();
  };

  const handleCancelTask = async (taskId: string) => {
    await cancelTask(taskId);
    await refreshWorkspace();
  };

  const handleRetryTask = async (taskId: string) => {
    await retryTask(taskId);
    await refreshWorkspace();
  };

  const selectedProject = selectedProjectId
    ? projects.find((p) => p.id === selectedProjectId) ?? null
    : null;

  if (!token) {
    return (
      <div className="ds-shell" style={{ justifyContent: 'center', alignItems: 'center', padding: '2rem' }}>
        <div className="ds-ambient-glow" aria-hidden="true" />
        <div className="ds-card" style={{ maxWidth: '420px', width: '100%', padding: '2rem' }}>
          <div style={{ display: 'flex', alignItems: 'center', gap: '0.75rem', marginBottom: '1.5rem' }}>
            <Logo />
            <div>
              <h1 style={{ margin: 0, fontSize: '1.25rem' }}>DEEPSLATE</h1>
              <p style={{ margin: 0, opacity: 0.7, fontSize: '0.875rem' }}>
                Autonomous AI Software Engineering
              </p>
            </div>
          </div>

          <form onSubmit={handleAuthSubmit} style={{ display: 'flex', flexDirection: 'column', gap: '1rem' }}>
            <div>
              <label htmlFor="auth-email" style={{ display: 'block', marginBottom: '0.35rem', fontSize: '0.875rem' }}>
                Email
              </label>
              <input
                id="auth-email"
                type="email"
                required
                className="ds-input"
                value={email}
                onChange={(e) => setEmail(e.target.value)}
                placeholder="you@deepslate.dev"
                style={{ width: '100%' }}
              />
            </div>

            <div>
              <label htmlFor="auth-password" style={{ display: 'block', marginBottom: '0.35rem', fontSize: '0.875rem' }}>
                Password
              </label>
              <input
                id="auth-password"
                type="password"
                required
                minLength={8}
                className="ds-input"
                value={password}
                onChange={(e) => setPassword(e.target.value)}
                placeholder="Minimum 8 characters"
                style={{ width: '100%' }}
              />
            </div>

            {authError && (
              <p style={{ color: '#f87171', margin: 0, fontSize: '0.875rem' }}>{authError}</p>
            )}

            <button type="submit" className="ds-btn ds-btn-primary" disabled={authLoading}>
              {authLoading ? 'Please wait...' : authMode === 'login' ? 'Sign In' : 'Create Account'}
            </button>
          </form>

          <button
            type="button"
            className="ds-btn ds-btn-ghost"
            onClick={() => {
              setAuthMode((m) => (m === 'login' ? 'register' : 'login'));
              setAuthError(null);
            }}
            style={{ width: '100%', marginTop: '0.75rem' }}
          >
            {authMode === 'login' ? 'Need an account? Register' : 'Already have an account? Sign In'}
          </button>
        </div>
      </div>
    );
  }

  return (
    <div className="ds-shell">
      <div className="ds-ambient-glow" aria-hidden="true" />

      <Sidebar
        activeSection={activeSection}
        onSelectSection={(section) => {
          setSelectedProjectId(null);
          setActiveSection(section);
        }}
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
          <div style={{ display: 'flex', gap: '0.5rem' }}>
            <button
              type="button"
              className="ds-btn ds-btn-primary ds-btn-sm"
              onClick={() => setIsNewProjectOpen(true)}
            >
              <Plus size={14} />
              <span>New</span>
            </button>
            <button
              type="button"
              className="ds-icon-btn"
              onClick={handleLogout}
              aria-label="Sign out"
            >
              <LogOut size={16} />
            </button>
          </div>
        </header>

        <main className="ds-main-content">
          {apiError && (
            <div className="ds-card" style={{ marginBottom: '1rem', padding: '0.75rem 1rem', borderColor: '#f87171' }}>
              <span style={{ color: '#f87171', fontSize: '0.875rem' }}>{apiError}</span>
            </div>
          )}

          {selectedProject ? (
            <ProjectDetailsView
              project={selectedProject}
              tasks={rawTasks.filter((t) => t.project_id === selectedProject.id)}
              eventsByTask={eventsByTask}
              onBack={() => setSelectedProjectId(null)}
              onCreateTask={handleCreateTask}
              onCancelTask={handleCancelTask}
              onRetryTask={handleRetryTask}
            />
          ) : (
            <>
              {activeSection === 'dashboard' && (
                <DashboardView
                  developerName={settings.developerName}
                  projects={projects}
                  agents={agents}
                  tasks={tasks}
                  activities={activities}
                  onOpenNewProject={() => setIsNewProjectOpen(true)}
                  onNavigate={setActiveSection}
                  onSelectProject={handleSelectProject}
                  onToggleAgent={handleToggleAgent}
                  onAdvanceTask={handleAdvanceTask}
                />
              )}

              {activeSection === 'projects' && (
                <ProjectsView
                  projects={projects}
                  onOpenNewProject={() => setIsNewProjectOpen(true)}
                  onSelectProject={handleSelectProject}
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
            </>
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
