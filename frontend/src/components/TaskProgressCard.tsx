import type { FC } from 'react';
import {
  Bot,
  CheckCircle2,
  ChevronRight,
  Clock,
  RotateCcw,
} from 'lucide-react';
import type { TaskStatus, WorkspaceTask } from '../types/dashboard';
import { ProgressBar } from './ProgressBar';
import type { ProgressTone } from './ProgressBar';

interface TaskProgressCardProps {
  task: WorkspaceTask;
  onAdvanceTask: (taskId: string) => void;
}

const TASK_STATUS_LABELS: Record<TaskStatus, string> = {
  in_progress: 'In Progress',
  verifying: 'Verifying',
  queued: 'Queued',
  completed: 'Completed',
};

const TASK_TONES: Record<TaskStatus, ProgressTone> = {
  in_progress: 'violet',
  verifying: 'blue',
  queued: 'warning',
  completed: 'success',
};

export const TaskProgressCard: FC<TaskProgressCardProps> = ({
  task,
  onAdvanceTask,
}) => {
  const pct =
    task.totalSteps > 0
      ? Math.round((task.stepsCompleted / task.totalSteps) * 100)
      : 0;
  const isCompleted = task.status === 'completed';

  return (
    <article className="ds-card ds-task-card">
      <div className="ds-task-top">
        <div className="ds-task-title-wrap">
          <h3 className="ds-task-title">{task.title}</h3>
          <div className="ds-task-meta">
            <span className="ds-chip ds-chip-mono">{task.projectName}</span>
            <span className="ds-meta-item">
              <Bot size={12} />
              {task.agentName}
            </span>
          </div>
        </div>

        <span className={`ds-badge ds-badge-task-${task.status}`}>
          {isCompleted ? (
            <CheckCircle2 size={12} />
          ) : (
            <span className="ds-badge-dot" />
          )}
          {TASK_STATUS_LABELS[task.status]}
        </span>
      </div>

      <ProgressBar
        value={pct}
        tone={TASK_TONES[task.status]}
        label={`Step ${task.stepsCompleted} of ${task.totalSteps}`}
        metaText={`${pct}%`}
        ariaLabel={`${task.title} progress`}
      />

      <div className="ds-task-footer">
        <span className="ds-meta-item ds-meta-muted">
          <Clock size={12} />
          {task.eta}
        </span>

        <button
          type="button"
          className="ds-task-action-btn"
          onClick={() => onAdvanceTask(task.id)}
        >
          {isCompleted ? (
            <>
              <RotateCcw size={12} />
              <span>Re-run</span>
            </>
          ) : (
            <>
              <span>Advance step</span>
              <ChevronRight size={13} />
            </>
          )}
        </button>
      </div>
    </article>
  );
};
