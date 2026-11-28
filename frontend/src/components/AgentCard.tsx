import type { FC } from 'react';
import { Bot, Cpu, Pause, Play } from 'lucide-react';
import type { Agent, AgentStatus } from '../types/dashboard';
import { ProgressBar } from './ProgressBar';
import type { ProgressTone } from './ProgressBar';

interface AgentCardProps {
  agent: Agent;
  onToggleStatus: (agentId: string) => void;
}

const AGENT_STATUS_LABELS: Record<AgentStatus, string> = {
  running: 'Running',
  reviewing: 'Reviewing',
  idle: 'Idle',
  paused: 'Paused',
};

const AGENT_PROGRESS_TONE: Record<AgentStatus, ProgressTone> = {
  running: 'violet',
  reviewing: 'blue',
  idle: 'success',
  paused: 'warning',
};

export const AgentCard: FC<AgentCardProps> = ({ agent, onToggleStatus }) => {
  const isPaused = agent.status === 'paused';
  const isActionable = agent.status === 'running' || agent.status === 'paused';

  return (
    <article className="ds-card ds-agent-card">
      <div className="ds-agent-top">
        <div className="ds-agent-identity">
          <div className={`ds-agent-avatar ds-agent-${agent.status}`}>
            <Bot size={16} />
          </div>
          <div>
            <div className="ds-agent-name-row">
              <h3 className="ds-agent-name">{agent.name}</h3>
              <span className={`ds-badge ds-badge-agent-${agent.status}`}>
                <span className="ds-badge-dot" />
                {AGENT_STATUS_LABELS[agent.status]}
              </span>
            </div>
            <div className="ds-agent-sub">
              <span>{agent.role}</span>
              <span aria-hidden="true">•</span>
              <span className="ds-agent-model">
                <Cpu size={11} />
                {agent.model}
              </span>
            </div>
          </div>
        </div>

        {isActionable && (
          <button
            type="button"
            className="ds-icon-btn ds-agent-toggle"
            onClick={() => onToggleStatus(agent.id)}
            aria-label={isPaused ? `Resume ${agent.name}` : `Pause ${agent.name}`}
            title={isPaused ? 'Resume agent' : 'Pause agent'}
          >
            {isPaused ? <Play size={14} /> : <Pause size={14} />}
          </button>
        )}
      </div>

      <p className="ds-agent-task">{agent.currentTask}</p>

      <ProgressBar
        compact
        value={agent.progress}
        tone={AGENT_PROGRESS_TONE[agent.status]}
        label="Execution"
        metaText={`${agent.progress}%`}
        ariaLabel={`${agent.name} execution progress`}
      />

      <div className="ds-agent-footer">
        <span className="ds-chip ds-chip-mono">{agent.projectName}</span>
        <div className="ds-agent-stats">
          <span>{agent.uptime}</span>
          <span aria-hidden="true">·</span>
          <span>{agent.tokensUsed} tok</span>
        </div>
      </div>
    </article>
  );
};
