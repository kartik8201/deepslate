const API_BASE_URL =
  (import.meta.env.VITE_API_BASE_URL as string | undefined)?.replace(/\/$/, '') ||
  'http://localhost:8000/api/v1';

const TOKEN_KEY = 'deepslate_access_token';

export function getStoredToken(): string | null {
  return localStorage.getItem(TOKEN_KEY);
}

export function setStoredToken(token: string | null): void {
  if (token) {
    localStorage.setItem(TOKEN_KEY, token);
  } else {
    localStorage.removeItem(TOKEN_KEY);
  }
}

interface ApiEnvelope<T> {
  success: boolean;
  data: T;
  message?: string;
  error?: { code: string; message: string };
}

async function request<T>(
  path: string,
  options: RequestInit = {},
): Promise<T> {
  const token = getStoredToken();
  const headers: Record<string, string> = {
    'Content-Type': 'application/json',
    ...(options.headers as Record<string, string> | undefined),
  };
  if (token) {
    headers.Authorization = `Bearer ${token}`;
  }

  const res = await fetch(`${API_BASE_URL}${path}`, {
    ...options,
    headers,
  });

  const body = (await res.json()) as ApiEnvelope<T>;
  if (!res.ok || !body.success) {
    throw new Error(body.error?.message || body.message || `Request failed (${res.status})`);
  }
  return body.data;
}

export interface AuthResponse {
  access_token: string;
  token_type: string;
  user: { id: string; email: string };
}

export interface ApiProject {
  id: string;
  name: string;
  description: string | null;
  workspace_id: string;
  created_at: string;
}

export interface ApiTask {
  id: string;
  task_id?: string;
  project_id: string;
  status: string;
  requirement: string;
  model_preference: string | null;
  retry_count: number;
  debug_cycle_count: number;
  checkpoint_data?: Record<string, unknown> | null;
  error_message: string | null;
  created_at: string;
  updated_at: string;
}

function normalizeTask(raw: ApiTask): ApiTask {
  const normalizedId = raw.id || raw.task_id || '';
  return {
    ...raw,
    id: normalizedId,
    task_id: raw.task_id || normalizedId,
    checkpoint_data: raw.checkpoint_data ?? null,
  };
}

export interface ApiTaskEvent {
  event_id: string;
  task_id: string;
  sequence: number;
  type: string;
  timestamp: string;
  data: Record<string, unknown>;
}

export async function registerUser(email: string, password: string): Promise<AuthResponse> {
  const data = await request<AuthResponse>('/auth/register', {
    method: 'POST',
    body: JSON.stringify({ email, password }),
  });
  setStoredToken(data.access_token);
  return data;
}

export async function loginUser(email: string, password: string): Promise<AuthResponse> {
  const data = await request<AuthResponse>('/auth/login', {
    method: 'POST',
    body: JSON.stringify({ email, password }),
  });
  setStoredToken(data.access_token);
  return data;
}

export async function listProjects(): Promise<ApiProject[]> {
  const data = await request<{ items: ApiProject[] }>('/projects');
  return data.items;
}

export async function createProject(
  name: string,
  description?: string,
): Promise<ApiProject> {
  return request<ApiProject>('/projects', {
    method: 'POST',
    body: JSON.stringify({ name, description: description || null }),
  });
}

export async function listProjectTasks(projectId: string): Promise<ApiTask[]> {
  const data = await request<{ items: ApiTask[] }>(`/projects/${projectId}/tasks`);
  return data.items.map(normalizeTask);
}

export async function createTask(
  projectId: string,
  requirement: string,
  modelPreference?: string,
): Promise<ApiTask> {
  const created = await request<ApiTask>(`/projects/${projectId}/tasks`, {
    method: 'POST',
    body: JSON.stringify({
      requirement,
      model_preference: modelPreference || null,
    }),
  });
  return normalizeTask(created);
}

export async function cancelTask(taskId: string): Promise<void> {
  await request(`/tasks/${taskId}/cancel`, { method: 'POST' });
}

export async function retryTask(taskId: string): Promise<void> {
  await request(`/tasks/${taskId}/retry`, { method: 'POST' });
}

export async function getTaskEvents(
  taskId: string,
  afterSequence = 0,
): Promise<ApiTaskEvent[]> {
  const data = await request<{ events: ApiTaskEvent[] }>(
    `/tasks/${taskId}/events?after_sequence=${afterSequence}`,
  );
  return data.events;
}
