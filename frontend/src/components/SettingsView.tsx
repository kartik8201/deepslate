import { useState } from 'react';
import type { FC, FormEvent } from 'react';
import { Check, Settings as SettingsIcon, Shield, User } from 'lucide-react';
import type { WorkspaceSettings } from '../types/dashboard';
import { SectionHeader } from './SectionHeader';

interface SettingsViewProps {
  settings: WorkspaceSettings;
  onUpdateSettings: (next: WorkspaceSettings) => void;
}

export const SettingsView: FC<SettingsViewProps> = ({
  settings,
  onUpdateSettings,
}) => {
  const [draft, setDraft] = useState<WorkspaceSettings>(settings);
  const [saved, setSaved] = useState(false);

  const handleSubmit = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    onUpdateSettings(draft);
    setSaved(true);
    window.setTimeout(() => setSaved(false), 2000);
  };

  return (
    <div className="ds-dashboard">
      <header className="ds-page-header">
        <div>
          <h1 className="ds-page-title">Settings</h1>
          <p className="ds-page-subtitle">
            Configure your local DEEPSLATE profile and agent sandbox defaults.
          </p>
        </div>
      </header>

      <form className="ds-settings-grid" onSubmit={handleSubmit}>
        <section className="ds-card ds-settings-card">
          <SectionHeader title="Developer Profile" icon={User} />
          <div className="ds-settings-fields">
            <label className="ds-field">
              <span>Display name</span>
              <input
                type="text"
                value={draft.developerName}
                onChange={(e) =>
                  setDraft({ ...draft, developerName: e.target.value })
                }
              />
            </label>
            <label className="ds-field">
              <span>Role</span>
              <input
                type="text"
                value={draft.roleTitle}
                onChange={(e) =>
                  setDraft({ ...draft, roleTitle: e.target.value })
                }
              />
            </label>
            <label className="ds-field">
              <span>Default git branch</span>
              <input
                type="text"
                value={draft.defaultBranch}
                onChange={(e) =>
                  setDraft({ ...draft, defaultBranch: e.target.value })
                }
              />
            </label>
            <label className="ds-field">
              <span>Default agent model</span>
              <select
                value={draft.preferredModel}
                onChange={(e) =>
                  setDraft({ ...draft, preferredModel: e.target.value })
                }
              >
                <option value="DeepSlate-Code">DeepSlate-Code</option>
                <option value="DeepSlate-R2">DeepSlate-R2</option>
                <option value="DeepSlate-Guard">DeepSlate-Guard</option>
                <option value="DeepSlate-Fast">DeepSlate-Fast</option>
              </select>
            </label>
          </div>
        </section>

        <section className="ds-card ds-settings-card">
          <SectionHeader title="Runtime &amp; Safety" icon={Shield} />
          <div className="ds-toggle-list">
            <label className="ds-toggle-row">
              <div>
                <span className="ds-toggle-title">Auto-assign agents</span>
                <p className="ds-toggle-desc">
                  Automatically attach a planner agent to newly created workspaces.
                </p>
              </div>
              <input
                type="checkbox"
                checked={draft.autoAssignAgents}
                onChange={(e) =>
                  setDraft({ ...draft, autoAssignAgents: e.target.checked })
                }
              />
            </label>

            <label className="ds-toggle-row">
              <div>
                <span className="ds-toggle-title">Strict sandbox isolation</span>
                <p className="ds-toggle-desc">
                  Isolate agent file writes and test runs inside ephemeral containers.
                </p>
              </div>
              <input
                type="checkbox"
                checked={draft.sandboxIsolation}
                onChange={(e) =>
                  setDraft({ ...draft, sandboxIsolation: e.target.checked })
                }
              />
            </label>

            <label className="ds-toggle-row">
              <div>
                <span className="ds-toggle-title">Telemetry alerts</span>
                <p className="ds-toggle-desc">
                  Surface latency spikes and token threshold warnings in activity feed.
                </p>
              </div>
              <input
                type="checkbox"
                checked={draft.telemetryAlerts}
                onChange={(e) =>
                  setDraft({ ...draft, telemetryAlerts: e.target.checked })
                }
              />
            </label>
          </div>
        </section>

        <div className="ds-settings-actions">
          <button type="submit" className="ds-btn ds-btn-primary">
            {saved ? <Check size={16} /> : <SettingsIcon size={16} />}
            <span>{saved ? 'Preferences Saved' : 'Save Preferences'}</span>
          </button>
        </div>
      </form>
    </div>
  );
};
