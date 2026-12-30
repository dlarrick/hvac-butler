import { css } from 'lit';

/**
 * Shared modal backdrop, dialog surface, and close-button styles.
 * Both modals use z-index: 9999 so dialogs layer consistently above HA chrome.
 */
export const modalShellStyles = css`
  :host {
    position: fixed;
    inset: 0;
    z-index: 9999;
    display: flex;
    align-items: center;
    justify-content: center;
    padding: 16px;
    background: rgba(0, 0, 0, 0.55);
    backdrop-filter: blur(2px);
    box-sizing: border-box;
  }

  .dialog {
    background: var(--ha-card-background, var(--card-background-color, #1c1c1c));
    color: var(--primary-text-color, #e1e1e1);
    border: 1px solid var(--divider-color, rgba(255, 255, 255, 0.12));
    border-radius: 14px;
    width: 100%;
    max-width: 600px;
    max-height: 82vh;
    display: flex;
    flex-direction: column;
    box-shadow: 0 12px 40px rgba(0, 0, 0, 0.45);
    overflow: hidden;
  }

  .close-btn {
    background: transparent;
    border: none;
    color: var(--secondary-text-color, #9e9e9e);
    font-size: 1.4rem;
    line-height: 1;
    cursor: pointer;
    padding: 4px 8px;
    border-radius: 6px;
  }

  .close-btn:hover:not(:disabled) {
    background: rgba(127, 127, 127, 0.18);
    color: var(--primary-text-color, #fff);
  }

  .close-btn:disabled {
    opacity: 0.45;
    cursor: default;
  }
`;

/**
 * Shared journal trigger and outcome badge styles used by the timeline and detail modal.
 */
export const badgeStyles = css`
  .badges {
    display: flex;
    align-items: center;
    gap: 6px;
    flex-wrap: wrap;
  }

  .badge {
    font-size: 0.72rem;
    font-weight: 600;
    padding: 2px 8px;
    border-radius: 999px;
    white-space: nowrap;
  }

  .badge-trigger-plan {
    background: rgba(3, 169, 244, 0.18);
    color: var(--primary-color, #29b6f6);
  }

  .badge-trigger-presence {
    background: rgba(156, 39, 176, 0.18);
    color: #ce93d8;
  }

  .badge-trigger-alarm {
    background: rgba(255, 152, 0, 0.18);
    color: #ffb74d;
  }

  .badge-trigger-calendar {
    background: rgba(0, 188, 212, 0.18);
    color: #4dd0e1;
  }

  .badge-adjusted {
    background: rgba(76, 175, 80, 0.18);
    color: #81c784;
  }

  .badge-unchanged {
    background: rgba(127, 127, 127, 0.16);
    color: var(--secondary-text-color, #9e9e9e);
  }

  .badge-boost {
    background: rgba(255, 112, 67, 0.2);
    color: #ff8a65;
  }

  .badge-override {
    background: rgba(0, 188, 212, 0.2);
    color: #4dd0e1;
  }

  .badge-fallback {
    background: rgba(255, 152, 0, 0.22);
    color: #ffb74d;
  }

  .badge-error {
    background: rgba(244, 67, 54, 0.2);
    color: #ef5350;
  }
`;
