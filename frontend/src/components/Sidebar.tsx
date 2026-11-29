import type { FC } from 'react';
import {
  Bot,
  FolderKanban,
  LayoutDashboard,
  LogOut,
  Settings,
  Sparkles,
  X,
} from 'lucide-react';
import type { NavSection } from '../types/dashboard';
import { Logo } from './Logo';

interface NavItemConfig {
  id: NavSection;
  label: string;
  icon: typeof LayoutDashboard;
  badge?: string;
}

interface SidebarProps {
  activeSection: NavSection;
  onSelectSection: (section: NavSection) => void;
  isOpen: boolean;
  onClose: () => void;
  projectCount: number;
  activeAgentCount: number;
  developerName: string;
  roleTitle: string;
  onLogout: () => void;
}

export const Sidebar: FC<SidebarProps> = ({
  activeSection,
  onSelectSection,
  isOpen,
  onClose,
  projectCount,
  activeAgentCount,
  developerName,
  roleTitle,
  onLogout,
}) => {
  const navItems: NavItemConfig[] = [
    { id: 'dashboard', label: 'Dashboard', icon: LayoutDashboard },
    {
      id: 'projects',
      label: 'Projects',
      icon: FolderKanban,
      badge: String(projectCount),
    },
    {
      id: 'agents',
      label: 'Agents',
      icon: Bot,
      badge: String(activeAgentCount),
    },
    { id: 'settings', label: 'Settings', icon: Settings },
  ];

  const handleNavClick = (section: NavSection) => {
    onSelectSection(section);
    onClose();
  };

  return (
    <>
      {isOpen && (
        <div
          className="ds-sidebar-backdrop"
          onClick={onClose}
          aria-hidden="true"
        />
      )}

      <aside
        className={`ds-sidebar ${isOpen ? 'is-open' : ''}`}
        aria-label="Primary navigation"
      >
        <div className="ds-sidebar-header">
          <Logo />
          <button
            type="button"
            className="ds-icon-btn ds-mobile-close"
            onClick={onClose}
            aria-label="Close navigation menu"
          >
            <X size={18} />
          </button>
        </div>

        <div className="ds-sidebar-section-label">Workspace</div>

        <nav className="ds-nav-list">
          {navItems.map((item) => {
            const Icon = item.icon;
            const isActive = activeSection === item.id;
            return (
              <button
                key={item.id}
                type="button"
                className={`ds-nav-item ${isActive ? 'is-active' : ''}`}
                onClick={() => handleNavClick(item.id)}
                aria-current={isActive ? 'page' : undefined}
              >
                <span className="ds-nav-item-left">
                  <Icon size={18} className="ds-nav-icon" />
                  <span>{item.label}</span>
                </span>
                {item.badge !== undefined && (
                  <span className="ds-nav-badge">{item.badge}</span>
                )}
              </button>
            );
          })}
        </nav>

        <div className="ds-sidebar-spacer" />

        <div className="ds-sidebar-status-card">
          <div className="ds-status-card-header">
            <Sparkles size={14} className="ds-violet-icon" />
            <span>Runtime Cluster</span>
          </div>
          <p className="ds-status-card-desc">
            Local sandbox &amp; agent mesh connected.
          </p>
          <div className="ds-status-pill">
            <span className="ds-pulse-dot" />
            <span>All systems operational</span>
          </div>
        </div>

        <div className="ds-sidebar-profile">
          <div className="ds-avatar" aria-hidden="true">
            {developerName.slice(0, 2).toUpperCase()}
          </div>
          <div className="ds-profile-meta">
            <span className="ds-profile-name" title={developerName}>
              {developerName}
            </span>
            <span className="ds-profile-role">{roleTitle}</span>
          </div>
          <button
            type="button"
            className="ds-icon-btn ds-sidebar-logout"
            onClick={onLogout}
            aria-label="Sign out"
            title="Sign out"
          >
            <LogOut size={16} />
          </button>
        </div>
      </aside>
    </>
  );
};
