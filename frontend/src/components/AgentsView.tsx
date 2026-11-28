import { useState } from 'react';
import type { FC } from 'react';
import { Bot } from 'lucide-react';
import type { Agent, AgentStatus } from '../types/dashboard';
import { AgentCard } from './AgentCard';
import { SectionHeader } from './SectionHeader';

interface AgentsViewProps {
  agents: Agent[];
  onToggleAgent: (agentId: string) => void;
}

const AGENT_FILTERS: Array<{ label: string; value: 'all' | AgentStatus }> = [
  { label: 'All', value: 'all' },
  { label: 'Running', value: 'running' },
  { label: 'Reviewing', value: 'reviewing' },
  { label: 'Paused', value: 'paused' },
  { label: 'Idle', value: 'idle' },
];

export const AgentsView: FC<AgentsViewProps> = ({ agents, onToggleAgent }) => {
  const [filter, setFilter] = useState<'all' | AgentStatus>('all');

  const filtered = agents.filter(
    (agent) => filter === 'all' || agent.status === filter,
  );

  return (
    <div className="ds-dashboard">
      <header className="ds-page-header">
        <div>
          <h1 className="ds-page-title">Agents</h1>
          <p className="ds-page-subtitle">
            Inspect active agent loops, pause execution, and monitor token usage.
          </p>
        </div>
      </header>

      <div className="ds-toolbar">
        <div className="ds-filter-pills" role="group" aria-label="Agent status">
          {AGENT_FILTERS.map((option) => (
            <button
              key={option.value}
              type="button"
              className={`ds-filter-pill ${filter === option.value ? 'is-active' : ''}`}
              onClick={() => setFilter(option.value)}
            >
              {option.label}
            </button>
          ))}
        </div>
      </div>

      <section className="ds-section">
        <SectionHeader
          title="Agent Fleet"
          icon={Bot}
          count={filtered.length}
        />
        {filtered.length === 0 ? (
          <div className="ds-empty-state">
            <p>No agents in this state.</p>
          </div>
        ) : (
          <div className="ds-agents-grid ds-agents-grid-wide">
            {filtered.map((agent) => (
              <AgentCard
                key={agent.id}
                agent={agent}
                onToggleStatus={onToggleAgent}
              />
            ))}
          </div>
        )}
      </section>
    </div>
  );
};
