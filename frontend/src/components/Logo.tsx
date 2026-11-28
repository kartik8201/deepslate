import type { FC } from 'react';

interface LogoProps {
  compact?: boolean;
}

export const Logo: FC<LogoProps> = ({ compact = false }) => {
  return (
    <div className="ds-logo">
      <div className="ds-logo-mark" aria-hidden="true">
        <svg
          width="22"
          height="22"
          viewBox="0 0 24 24"
          fill="none"
          xmlns="http://www.w3.org/2000/svg"
        >
          <path
            d="M12 2.5L21 7.25L12 12L3 7.25L12 2.5Z"
            fill="url(#ds-top)"
          />
          <path
            d="M3 12L12 16.75L21 12"
            stroke="#8B5CF6"
            strokeWidth="2"
            strokeLinecap="round"
            strokeLinejoin="round"
          />
          <path
            d="M3 16.75L12 21.5L21 16.75"
            stroke="#60A5FA"
            strokeWidth="2"
            strokeLinecap="round"
            strokeLinejoin="round"
            strokeOpacity="0.85"
          />
          <defs>
            <linearGradient
              id="ds-top"
              x1="3"
              y1="2.5"
              x2="21"
              y2="12"
              gradientUnits="userSpaceOnUse"
            >
              <stop stopColor="#A78BFA" />
              <stop offset="1" stopColor="#3B82F6" />
            </linearGradient>
          </defs>
        </svg>
      </div>
      {!compact && (
        <div className="ds-logo-text">
          <span className="ds-logo-wordmark">DEEPSLATE</span>
          <span className="ds-logo-tag">DEV OS v0.1</span>
        </div>
      )}
    </div>
  );
};
