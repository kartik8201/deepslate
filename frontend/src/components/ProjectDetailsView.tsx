import { useState } from 'react';
import type { FC } from 'react';
import {
  ArrowLeft,
  Clock,
  FolderGit2,
  ListChecks,
  Plus,
  RotateCcw,
  XCircle,
} from 'lucide-react';
import type { ApiTask, ApiTaskEvent } from '../api/client';
import type { Project } from '../types/dashboard';
import { SectionHeader } from './SectionHeader';

interface ProjectDetailsViewProps {
  project: Project;
  tasks: ApiTask[];
  eventsByTask: Record<string, ApiTaskEvent[]>;
  onBack: () => void;
  onCreateTask: (
    projectId: string,
    requirement: string,
    modelPreference?: string,
  ) => Promise<void>;
  onCancelTask: (taskId: string) => Promise<void>;
  onRetryTask: (taskId: string) => Promise<void>;
}

const ACTIVE_STATUSES = new Set([
  'QUEUED',
  'PLANNING',
  'ARCHITECTING',
  'DEVELOPING',
  'TESTING',
]);

export const ProjectDetailsView: FC<ProjectDetailsViewProps> = ({
  project,
  tasks,
  eventsByTask,
  onBack,
  onCreateTask,
  onCancelTask,
  onRetryTask,
}) => {
  const [isNewTaskOpen, setIsNewTaskOpen] = useState(false);
  const [requirement, setRequirement] = useState('');
  const [modelPreference, setModelPreference] = useState('');
  const [submitting, setSubmitting] = useState(false);
  const [formError, setFormError] = useState<string | null>(null);
  const [selectedTaskId, setSelectedTaskId] = useState<string | null>(
    tasks[0]?.id ?? null,
  );

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    const trimmed = requirement.trim();
    if (trimmed.length < 10) {
      setFormError('Requirement must be at least 10 characters.');
      return;
    }
    setFormError(null);
    setSubmitting(true);
    try {
      await onCreateTask(
        project.id,
        trimmed,
        modelPreference.trim() || undefined,
      );
      setRequirement('');
      setModelPreference('');
      setIsNewTaskOpen(false);
    } catch (err) {
      setFormError(
        err instanceof Error ? err.message : 'Failed to create task',
      );
    } finally {
      setSubmitting(false);
    }
  };

  const activeTask =
    tasks.find((t) => t.id === selectedTaskId) ?? tasks[0] ?? null;
  const activeEvents = activeTask ? eventsByTask[activeTask.id] ?? [] : [];

  return (
    <div className="ds-dashboard">
      <header className="ds-page-header">
        <div style={{ display: 'flex', flexDirection: 'column', gap: '0.5rem' }}>
          <button
            type="button"
            className="ds-link-btn"
            onClick={onBack}
            style={{ alignSelf: 'flex-start' }}
          >
            <ArrowLeft size={14} />
            <span>Back to Projects</span>
          </button>
          <div style={{ display: 'flex', alignItems: 'center', gap: '0.75rem' }}>
            <span className="ds-project-icon">
              <FolderGit2 size={18} />
            </span>
            <div>
              <h1 className="ds-page-title">{project.name}</h1>
              <p className="ds-page-subtitle">{project.description}</p>
            </div>
          </div>
        </div>

        <button
          type="button"
          className="ds-btn ds-btn-primary"
          onClick={() => setIsNewTaskOpen((v) => !v)}
        >
          <Plus size={16} />
          <span>New Task</span>
        </button>
      </header>

      {isNewTaskOpen && (
        <section className="ds-card" style={{ padding: '1.25rem' }}>
          <h2 style={{ margin: '0 0 0.75rem', fontSize: '1rem' }}>
            Create Engineering Task
          </h2>
          <form
            onSubmit={handleSubmit}
            style={{ display: 'flex', flexDirection: 'column', gap: '0.85rem' }}
          >
            <div>
              <label
                htmlFor="task-requirement"
                style={{ display: 'block', marginBottom: '0.35rem', fontSize: '0.875rem' }}
              >
                Software Requirement
              </label>
              <textarea
                id="task-requirement"
                rows={3}
                required
                minLength={10}
                className="ds-input"
                value={requirement}
                onChange={(e) => setRequirement(e.target.value)}
                placeholder="Describe what DEEPSLATE should plan, architect, implement, and test (min 10 characters)..."
                style={{ width: '100%', resize: 'vertical' }}
              />
            </div>

            <div>
              <label
                htmlFor="task-model-pref"
                style={{ display: 'block', marginBottom: '0.35rem', fontSize: '0.875rem' }}
              >
                Model Preference (optional)
              </label>
              <input
                id="task-model-pref"
                type="text"
                className="ds-input"
                value={modelPreference}
                onChange={(e) => setModelPreference(e.target.value)}
                placeholder="e.g. ollama/qwen2.5-coder:7b"
                style={{ width: '100%' }}
              />
            </div>

            {formError && (
              <p style={{ color: '#f87171', margin: 0, fontSize: '0.875rem' }}>
                {formError}
              </p>
            )}

            <div style={{ display: 'flex', gap: '0.5rem', justifyContent: 'flex-end' }}>
              <button
                type="button"
                className="ds-btn ds-btn-ghost"
                onClick={() => setIsNewTaskOpen(false)}
              >
                Cancel
              </button>
              <button
                type="submit"
                className="ds-btn ds-btn-primary"
                disabled={submitting}
              >
                {submitting ? 'Creating...' : 'Submit Task'}
              </button>
            </div>
          </form>
        </section>
      )}

      <section className="ds-section">
        <SectionHeader
          title="Tasks & History"
          subtitle={`Workspace ${project.repository}`}
          icon={ListChecks}
          count={tasks.length}
        />

        {tasks.length === 0 ? (
          <div className="ds-empty-state">
            <p>No tasks yet for this project. Click &ldquo;New Task&rdquo; to submit a requirement.</p>
          </div>
        ) : (
          <div style={{ display: 'flex', flexDirection: 'column', gap: '0.75rem' }}>
            {tasks.map((task) => {
              const isSelected = activeTask?.id === task.id;
              const isActive = ACTIVE_STATUSES.has(task.status);
              return (
                <div
                  key={task.id}
                  className="ds-card"
                  onClick={() => setSelectedTaskId(task.id)}
                  style={{
                    padding: '1rem 1.25rem',
                    cursor: 'pointer',
                    borderColor: isSelected ? 'rgba(139, 92, 246, 0.7)' : undefined,
                  }}
                >
                  <div
                    style={{
                      display: 'flex',
                      justifyContent: 'space-between',
                      alignItems: 'flex-start',
                      gap: '1rem',
                    }}
                  >
                    <div style={{ flex: 1 }}>
                      <div style={{ display: 'flex', alignItems: 'center', gap: '0.5rem', marginBottom: '0.35rem' }}>
                        <span className="ds-chip">{task.status}</span>
                        <span className="ds-meta-item ds-meta-muted">
                          <Clock size={12} />
                          {new Date(task.created_at).toLocaleString()}
                        </span>
                      </div>
                      <p style={{ margin: 0, fontWeight: 500 }}>{task.requirement}</p>
                      {task.error_message && (
                        <p style={{ margin: '0.4rem 0 0', color: '#f87171', fontSize: '0.85rem' }}>
                          {task.error_message}
                        </p>
                      )}
                    </div>

                    <div
                      style={{ display: 'flex', gap: '0.5rem' }}
                      onClick={(e) => e.stopPropagation()}
                    >
                      {isActive && (
                        <button
                          type="button"
                          className="ds-btn ds-btn-ghost ds-btn-sm"
                          onClick={() => void onCancelTask(task.id)}
                        >
                          <XCircle size={14} />
                          <span>Cancel</span>
                        </button>
                      )}
                      {task.status === 'FAILED' && (
                        <button
                          type="button"
                          className="ds-btn ds-btn-ghost ds-btn-sm"
                          onClick={() => void onRetryTask(task.id)}
                        >
                          <RotateCcw size={14} />
                          <span>Retry</span>
                        </button>
                      )}
                    </div>
                  </div>
                </div>
              );
            })}
          </div>
        )}
      </section>

      {activeTask && (
        <section className="ds-section">
          <SectionHeader
            title="Task Activity Log"
            subtitle={`Events for ${activeTask.id.slice(0, 8)}`}
            icon={Clock}
            count={activeEvents.length}
          />
          {activeEvents.length === 0 ? (
            <div className="ds-empty-state">
              <p>No activity events recorded yet for this task.</p>
            </div>
          ) : (
            <div className="ds-card" style={{ padding: '1rem 1.25rem' }}>
              <ul style={{ listStyle: 'none', margin: 0, padding: 0, display: 'flex', flexDirection: 'column', gap: '0.6rem' }}>
                {activeEvents.map((ev) => (
                  <li
                    key={ev.event_id}
                    style={{
                      display: 'flex',
                      justifyContent: 'space-between',
                      gap: '1rem',
                      fontSize: '0.875rem',
                      borderBottom: '1px solid rgba(255,255,255,0.06)',
                      paddingBottom: '0.45rem',
                    }}
                  >
                    <div>
                      <span className="ds-chip" style={{ marginRight: '0.5rem' }}>
                        {ev.type}
                      </span>
                      <span>
                        {typeof ev.data?.message === 'string'
                          ? ev.data.message
                          : JSON.stringify(ev.data)}
                      </span>
                    </div>
                    <span className="ds-meta-muted" style={{ whiteSpace: 'nowrap' }}>
                      {new Date(ev.timestamp).toLocaleTimeString()}
                    </span>
                  </li>
                ))}
              </ul>
            </div>
          )}
        </section>
      )}
    </div>
  );
};
