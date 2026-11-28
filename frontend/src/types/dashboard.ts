export type NavSection = 'dashboard' | 'projects' | 'agents' | 'settings';

export type ProjectStatus = 'active' | 'building' | 'idle' | 'archived';

export interface Project {
  id: string;
  name: string;
  description: string;
  repository: string;
  branch: string;
  framework: string;
  status: ProjectStatus;
  activeAgents: number;
  lastUpdated: string;
  accent: 'violet' | 'blue';
  commitsToday: number;
  tasksCompleted: number;
  tasksTotal: number;
}

export type AgentStatus = 'running' | 'reviewing' | 'idle' | 'paused';

export interface Agent {
  id: string;
  name: string;
  role: string;
  model: string;
  status: AgentStatus;
  currentTask: string;
  projectName: string;
  progress: number;
  uptime: string;
  tokensUsed: string;
}

export type TaskStatus = 'in_progress' | 'verifying' | 'queued' | 'completed';

export interface WorkspaceTask {
  id: string;
  title: string;
  projectName: string;
  agentName: string;
  status: TaskStatus;
  stepsCompleted: number;
  totalSteps: number;
  eta: string;
}

export type ActivityType = 'deploy' | 'agent' | 'commit' | 'security' | 'build';

export interface ActivityEvent {
  id: string;
  type: ActivityType;
  title: string;
  description: string;
  actor: string;
  projectName: string;
  timestamp: string;
  status: 'success' | 'info' | 'warning';
}

export interface WorkspaceSettings {
  developerName: string;
  roleTitle: string;
  defaultBranch: string;
  autoAssignAgents: boolean;
  sandboxIsolation: boolean;
  telemetryAlerts: boolean;
  preferredModel: string;
}
