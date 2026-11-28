import { useEffect, useState } from 'react';
import type { FC, FormEvent } from 'react';
import { FolderPlus, X } from 'lucide-react';
import type { Project } from '../types/dashboard';

interface NewProjectModalProps {
  isOpen: boolean;
  onClose: () => void;
  onCreate: (
    project: Omit<
      Project,
      'id' | 'lastUpdated' | 'commitsToday' | 'tasksCompleted' | 'tasksTotal'
    >,
  ) => void;
}

export const NewProjectModal: FC<NewProjectModalProps> = ({
  isOpen,
  onClose,
  onCreate,
}) => {
  const [name, setName] = useState('');
  const [description, setDescription] = useState('');
  const [framework, setFramework] = useState('React + TypeScript');
  const [branch, setBranch] = useState('main');
  const [accent, setAccent] = useState<'violet' | 'blue'>('violet');

  useEffect(() => {
    if (!isOpen) return;
    const handleKeyDown = (event: KeyboardEvent) => {
      if (event.key === 'Escape') {
        onClose();
      }
    };
    window.addEventListener('keydown', handleKeyDown);
    return () => window.removeEventListener('keydown', handleKeyDown);
  }, [isOpen, onClose]);

  if (!isOpen) return null;

  const handleSubmit = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    const cleanName = name.trim();
    if (!cleanName) return;

    const slug = cleanName.toLowerCase().replace(/[^a-z0-9-]+/g, '-');
    onCreate({
      name: cleanName,
      description:
        description.trim() ||
        'Newly provisioned DEEPSLATE workspace ready for autonomous agents.',
      repository: `deepslate/${slug}`,
      branch: branch.trim() || 'main',
      framework,
      status: 'active',
      activeAgents: 1,
      accent,
    });

    setName('');
    setDescription('');
    setFramework('React + TypeScript');
    setBranch('main');
    setAccent('violet');
    onClose();
  };

  return (
    <div
      className="ds-modal-overlay"
      role="dialog"
      aria-modal="true"
      aria-labelledby="new-project-title"
      onClick={onClose}
    >
      <div className="ds-modal" onClick={(e) => e.stopPropagation()}>
        <div className="ds-modal-header">
          <div className="ds-modal-title-wrap">
            <span className="ds-section-icon-wrap">
              <FolderPlus size={16} />
            </span>
            <div>
              <h2 id="new-project-title" className="ds-modal-title">
                Create New Project
              </h2>
              <p className="ds-modal-subtitle">
                Initialize a local mock workspace in DEEPSLATE
              </p>
            </div>
          </div>
          <button
            type="button"
            className="ds-icon-btn"
            onClick={onClose}
            aria-label="Close modal"
          >
            <X size={18} />
          </button>
        </div>

        <form className="ds-modal-form" onSubmit={handleSubmit}>
          <label className="ds-field">
            <span>Project name</span>
            <input
              type="text"
              placeholder="e.g. deepslate-telemetry"
              value={name}
              onChange={(e) => setName(e.target.value)}
              required
              autoFocus
            />
          </label>

          <label className="ds-field">
            <span>Description</span>
            <textarea
              rows={3}
              placeholder="Describe what this workspace builds or orchestrates..."
              value={description}
              onChange={(e) => setDescription(e.target.value)}
            />
          </label>

          <div className="ds-field-row">
            <label className="ds-field">
              <span>Stack</span>
              <select
                value={framework}
                onChange={(e) => setFramework(e.target.value)}
              >
                <option value="React + TypeScript">React + TypeScript</option>
                <option value="Rust + TypeScript">Rust + TypeScript</option>
                <option value="Python + FastAPI">Python + FastAPI</option>
                <option value="Go + Docker">Go + Docker</option>
              </select>
            </label>

            <label className="ds-field">
              <span>Default branch</span>
              <input
                type="text"
                value={branch}
                onChange={(e) => setBranch(e.target.value)}
              />
            </label>
          </div>

          <div className="ds-field">
            <span>Accent highlight</span>
            <div className="ds-accent-picker">
              <button
                type="button"
                className={`ds-accent-option ${accent === 'violet' ? 'is-selected' : ''}`}
                onClick={() => setAccent('violet')}
              >
                <span className="ds-swatch ds-swatch-violet" />
                Violet
              </button>
              <button
                type="button"
                className={`ds-accent-option ${accent === 'blue' ? 'is-selected' : ''}`}
                onClick={() => setAccent('blue')}
              >
                <span className="ds-swatch ds-swatch-blue" />
                Blue
              </button>
            </div>
          </div>

          <div className="ds-modal-actions">
            <button
              type="button"
              className="ds-btn ds-btn-ghost"
              onClick={onClose}
            >
              Cancel
            </button>
            <button type="submit" className="ds-btn ds-btn-primary">
              Create Project
            </button>
          </div>
        </form>
      </div>
    </div>
  );
};
