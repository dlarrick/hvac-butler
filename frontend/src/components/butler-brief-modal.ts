import { LitElement, html, css, nothing } from 'lit';
import { customElement, property, state } from 'lit/decorators.js';
import type {
  BriefCommitResponse,
  BriefingMessage,
  BriefTurnResponse,
  DueAdvisorCheckin,
  HomeAssistant,
  PendingCalendarQuestion
} from '../types';
import { BUTLER_HEAD_DATA_URI } from '../assets/butler-head';
import { modalShellStyles } from '../styles/shared-styles';
import { extractErrorMessage } from '../utils/ha';
import { formatFullTimestamp } from '../utils/timeline';

function greetingForHour(hour: number): string {
  if (hour < 12) return 'Good morning';
  if (hour < 17) return 'Good afternoon';
  return 'Good evening';
}

function formatQuestionWhen(q: PendingCalendarQuestion): string {
  if (q.all_day) {
    return q.start.slice(0, 10);
  }
  const formatted = formatFullTimestamp(q.start);
  return formatted === q.start
    ? q.start.slice(0, 16).replace('T', ' ')
    : formatted;
}

@customElement('butler-brief-modal')
export class ButlerBriefModal extends LitElement {
  @property({ attribute: false }) hass?: HomeAssistant;
  @property({ attribute: false }) pendingQuestions: PendingCalendarQuestion[] = [];
  @property({ attribute: false }) dueAdvisorCheckins: DueAdvisorCheckin[] = [];
  @property({ type: String }) initialFocus: 'general' | 'questions' = 'general';

  @state() private _messages: BriefingMessage[] = [];
  @state() private _pendingActions: Record<string, unknown>[] = [];
  @state() private _pendingNoteActions: Record<string, unknown>[] = [];
  @state() private _pendingAlmanacActions: Record<string, unknown>[] = [];
  @state() private _pendingComfortBoostActions: Record<string, unknown>[] = [];
  @state() private _pendingRoomOverrideActions: Record<string, unknown>[] = [];
  @state() private _pendingQuestionResolutions: Record<string, unknown>[] = [];
  @state() private _readyToCommit = false;
  @state() private _confirmDiscard = false;
  @state() private _draft = '';
  @state() private _sending = false;
  @state() private _committing = false;
  @state() private _error: string | null = null;

  private _sendSeq = 0;
  private _lastSentDraft = '';
  private readonly _sessionId =
    typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function'
      ? crypto.randomUUID()
      : `brief_${Date.now()}_${Math.random().toString(36).slice(2, 8)}`;

  static styles = [
    modalShellStyles,
    css`
    :host {
      padding: 12px;
      background: rgba(0, 0, 0, 0.65);
    }

    .dialog {
      width: min(560px, 100%);
      max-width: 560px;
      max-height: min(82vh, 640px);
      background: var(--card-background-color, #1c1c1c);
      border-color: var(--divider-color, rgba(255, 255, 255, 0.14));
      box-shadow: 0 18px 48px rgba(0, 0, 0, 0.55);
    }

    .header {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 10px;
      padding: 12px 14px;
      border-bottom: 1px solid var(--divider-color, rgba(255, 255, 255, 0.1));
    }

    .header-left {
      display: flex;
      align-items: center;
      gap: 10px;
      min-width: 0;
    }

    .header-avatar {
      width: 30px;
      height: 30px;
      border-radius: 50%;
      flex-shrink: 0;
      border: 1px solid rgba(255, 255, 255, 0.18);
    }

    .header-titles {
      display: flex;
      flex-direction: column;
      min-width: 0;
    }

    .header-title {
      font-size: 0.98rem;
      font-weight: 700;
      line-height: 1.2;
    }

    .header-sub {
      font-size: 0.74rem;
      color: var(--secondary-text-color, #9e9e9e);
      white-space: nowrap;
      overflow: hidden;
      text-overflow: ellipsis;
    }

    .close-btn {
      font-size: 1.3rem;
      padding: 4px 6px;
    }

    .messages {
      flex: 1 1 auto;
      overflow-y: auto;
      padding: 12px 14px;
      display: flex;
      flex-direction: column;
      gap: 10px;
      min-height: 180px;
    }

    .msg-row {
      display: flex;
      align-items: flex-end;
      gap: 8px;
    }

    .msg-row.user {
      justify-content: flex-end;
    }

    .msg-avatar {
      width: 22px;
      height: 22px;
      border-radius: 50%;
      flex-shrink: 0;
      border: 1px solid rgba(255, 255, 255, 0.14);
    }

    .bubble {
      max-width: 84%;
      padding: 8px 11px;
      border-radius: 12px;
      font-size: 0.86rem;
      line-height: 1.42;
      white-space: pre-wrap;
      word-break: break-word;
    }

    .msg-row.assistant .bubble {
      background: var(--secondary-background-color, rgba(255, 255, 255, 0.07));
      border: 1px solid var(--divider-color, rgba(255, 255, 255, 0.09));
      border-bottom-left-radius: 4px;
    }

    .msg-row.user .bubble {
      background: rgba(3, 169, 244, 0.2);
      border: 1px solid rgba(3, 169, 244, 0.35);
      border-bottom-right-radius: 4px;
    }

    .typing {
      color: var(--secondary-text-color, #9e9e9e);
      font-style: italic;
    }

    .error-banner {
      margin: 0 14px 8px;
      padding: 8px 10px;
      border-radius: 8px;
      background: rgba(244, 67, 54, 0.14);
      color: var(--error-color, #ef5350);
      font-size: 0.8rem;
    }

    .pending-banner {
      display: flex;
      align-items: center;
      gap: 8px;
      margin: 0 14px 8px;
      padding: 8px 11px;
      border-radius: 8px;
      background: rgba(76, 175, 80, 0.14);
      border: 1px solid rgba(76, 175, 80, 0.42);
      color: var(--primary-text-color, #e1e1e1);
      font-size: 0.8rem;
      line-height: 1.35;
    }

    .pending-dot {
      width: 8px;
      height: 8px;
      border-radius: 50%;
      background: #4caf50;
      flex-shrink: 0;
    }

    .composer {
      display: flex;
      align-items: flex-end;
      gap: 8px;
      padding: 10px 14px;
      border-top: 1px solid var(--divider-color, rgba(255, 255, 255, 0.1));
    }

    textarea {
      flex: 1 1 auto;
      resize: none;
      background: var(--secondary-background-color, rgba(255, 255, 255, 0.06));
      color: var(--primary-text-color, #e1e1e1);
      border: 1px solid var(--divider-color, rgba(255, 255, 255, 0.18));
      border-radius: 10px;
      padding: 8px 10px;
      font-size: 0.86rem;
      font-family: inherit;
      line-height: 1.35;
      min-height: 38px;
      max-height: 110px;
      box-sizing: border-box;
    }

    textarea:focus {
      outline: none;
      border-color: var(--primary-color, #03a9f4);
    }

    .send-btn {
      background: var(--secondary-background-color, rgba(255, 255, 255, 0.1));
      color: var(--primary-text-color, #e1e1e1);
      border: 1px solid var(--divider-color, rgba(255, 255, 255, 0.22));
      border-radius: 8px;
      padding: 8px 12px;
      font-size: 0.82rem;
      font-weight: 600;
      font-family: inherit;
      cursor: pointer;
      white-space: nowrap;
    }

    .send-btn:hover:not(:disabled) {
      background: rgba(127, 127, 127, 0.22);
    }

    .send-btn:disabled {
      opacity: 0.45;
      cursor: default;
    }

    .footer {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 8px;
      padding: 10px 14px;
      border-top: 1px solid var(--divider-color, rgba(255, 255, 255, 0.1));
      background: rgba(0, 0, 0, 0.14);
    }

    .cancel-btn {
      background: transparent;
      color: var(--secondary-text-color, #bdbdbd);
      border: 1px solid var(--divider-color, rgba(255, 255, 255, 0.2));
      border-radius: 8px;
      padding: 6px 12px;
      font-size: 0.82rem;
      font-weight: 500;
      font-family: inherit;
      cursor: pointer;
    }

    .cancel-btn:hover:not(:disabled) {
      background: rgba(127, 127, 127, 0.16);
      color: var(--primary-text-color, #fff);
    }

    .cancel-btn.danger {
      border-color: rgba(244, 67, 54, 0.6);
      color: var(--error-color, #ef5350);
      background: rgba(244, 67, 54, 0.12);
    }

    .done-btn {
      background: var(--primary-color, #03a9f4);
      color: var(--text-primary-color, #fff);
      border: none;
      border-radius: 8px;
      padding: 6px 16px;
      font-size: 0.84rem;
      font-weight: 600;
      font-family: inherit;
      cursor: pointer;
    }

    .done-btn.ready {
      background: #2e7d32;
      box-shadow: 0 0 0 2px rgba(76, 175, 80, 0.35);
    }

    .done-btn:hover:not(:disabled) {
      opacity: 0.92;
    }

    .done-btn:disabled,
    .cancel-btn:disabled {
      opacity: 0.5;
      cursor: default;
    }
  `
  ];

  connectedCallback(): void {
    super.connectedCallback();
    window.addEventListener('keydown', this._handleKeydown);
    if (this._messages.length === 0) {
      const greeting = greetingForHour(new Date().getHours());
      const qCount = this.pendingQuestions.length;
      let opening: string;
      if (this.initialFocus === 'questions' && qCount > 0) {
        const shown = this.pendingQuestions.slice(0, 5);
        const lines = shown.map(
          (q, idx) =>
            `${idx + 1}. ${q.summary} (${formatQuestionWhen(q)}): ${q.question}`
        );
        if (qCount > shown.length) {
          lines.push(`…and ${qCount - shown.length} more upcoming event(s).`);
        }
        opening =
          `${greeting}! I have ${qCount} upcoming calendar event${qCount === 1 ? '' : 's'} ` +
          `that need${qCount === 1 ? 's' : ''} a quick clarification:\n\n` +
          `${lines.join('\n')}\n\n` +
          `Tell me how you'd like me to handle them (or which ones to ignore).`;
      } else {
        const nudges: string[] = [];
        if (qCount > 0) {
          nudges.push(
            `${qCount} upcoming calendar event${qCount === 1 ? '' : 's'} need${qCount === 1 ? 's' : ''} clarification`
          );
        }
        if (this.dueAdvisorCheckins.length > 0) {
          const first = this.dueAdvisorCheckins[0].summary;
          nudges.push(
            `you're due for "${first}" (ask me how to connect an external AI via MCP, or ask to reschedule/skip it)`
          );
        }
        const nudge =
          nudges.length > 0 ? ` (By the way: ${nudges.join('; ')}.)` : '';
        opening =
          `${greeting}! How can I help? Tell me about upcoming plans, schedule changes, ` +
          `or preferences for the house and your spaces. I'll ask any quick questions I need before making a note of it.${nudge}`;
      }
      this._messages = [{ role: 'assistant', content: opening }];
    }
  }

  disconnectedCallback(): void {
    super.disconnectedCallback();
    window.removeEventListener('keydown', this._handleKeydown);
  }

  private _focusComposer(): void {
    void this.updateComplete.then(() => {
      const ta = this.renderRoot.querySelector('textarea');
      if (ta) {
        ta.focus();
      }
    });
  }

  private _handleKeydown = (e: KeyboardEvent): void => {
    if (e.key !== 'Escape' || this._committing) {
      return;
    }
    // If an AI turn is currently in-flight, Escape aborts it and restores the user's
    // last message back into the draft box so they can fix a typo or finish typing.
    if (this._sending) {
      e.preventDefault();
      e.stopPropagation();
      this._sendSeq += 1;
      this._sending = false;
      if (
        this._messages.length > 0 &&
        this._messages[this._messages.length - 1].role === 'user'
      ) {
        this._messages = this._messages.slice(0, -1);
      }
      this._draft = this._lastSentDraft;
      this._focusComposer();
      return;
    }
    // Only close on Escape if the session is completely untouched (no user turns & empty draft).
    const hasUserMessage = this._messages.some((m) => m.role === 'user');
    if (!hasUserMessage && !this._draft.trim()) {
      this._cancel();
    }
  };

  private get _pendingSummaryParts(): string[] {
    const parts: string[] = [];
    if (this._pendingActions.length > 0) {
      parts.push(
        `${this._pendingActions.length} calendar ${this._pendingActions.length === 1 ? 'change' : 'changes'}`
      );
    }
    if (this._pendingNoteActions.length > 0) {
      parts.push(
        `${this._pendingNoteActions.length} notebook ${this._pendingNoteActions.length === 1 ? 'update' : 'updates'}`
      );
    }
    if (this._pendingAlmanacActions.length > 0) {
      parts.push(
        `${this._pendingAlmanacActions.length} almanac ${this._pendingAlmanacActions.length === 1 ? 'update' : 'updates'}`
      );
    }
    if (this._pendingComfortBoostActions.length > 0) {
      parts.push(
        `${this._pendingComfortBoostActions.length} comfort ${this._pendingComfortBoostActions.length === 1 ? 'boost' : 'boosts'}`
      );
    }
    if (this._pendingRoomOverrideActions.length > 0) {
      parts.push(
        `${this._pendingRoomOverrideActions.length} room ${this._pendingRoomOverrideActions.length === 1 ? 'override' : 'overrides'}`
      );
    }
    if (this._pendingQuestionResolutions.length > 0) {
      parts.push(
        `${this._pendingQuestionResolutions.length} ${this._pendingQuestionResolutions.length === 1 ? 'question' : 'questions'} resolved`
      );
    }
    return parts;
  }

  private get _hasPendingChanges(): boolean {
    return this._pendingSummaryParts.length > 0;
  }

  private _handleCancelClick(): void {
    if (this._hasPendingChanges && !this._confirmDiscard) {
      this._confirmDiscard = true;
      return;
    }
    this._cancel();
  }

  private _cancel(): void {
    this.dispatchEvent(
      new CustomEvent('close-brief', { bubbles: true, composed: true })
    );
  }

  private _scrollToBottom(): void {
    void this.updateComplete.then(() => {
      const el = this.renderRoot.querySelector('.messages');
      if (el) {
        el.scrollTop = el.scrollHeight;
      }
    });
  }

  private async _send(): Promise<void> {
    const text = this._draft.trim();
    if (!text || !this.hass || this._sending || this._committing) return;

    const seq = ++this._sendSeq;
    this._lastSentDraft = text;
    const nextMessages: BriefingMessage[] = [
      ...this._messages,
      { role: 'user', content: text }
    ];
    this._messages = nextMessages;
    this._draft = '';
    this._error = null;
    this._confirmDiscard = false;
    this._sending = true;
    this._scrollToBottom();

    try {
      const resp = await this.hass.callWS<BriefTurnResponse>({
        type: 'hvac_butler/brief',
        messages: nextMessages,
        session_id: this._sessionId,
        mode: this.initialFocus
      });
      if (seq !== this._sendSeq) {
        // User pressed Escape to cancel this in-flight turn
        return;
      }
      this._messages = [
        ...nextMessages,
        { role: 'assistant', content: resp.reply || 'Noted.' }
      ];
      this._readyToCommit = Boolean(resp.ready_to_commit);
      const mergeActions = (
        incoming: Record<string, unknown>[] | undefined,
        current: Record<string, unknown>[]
      ): Record<string, unknown>[] => {
        if (resp.ready_to_commit) {
          return Array.isArray(incoming) ? incoming : [];
        }
        return Array.isArray(incoming) && incoming.length > 0 ? incoming : current;
      };
      this._pendingActions = mergeActions(
        resp.calendar_actions,
        this._pendingActions
      );
      this._pendingNoteActions = mergeActions(
        resp.note_actions,
        this._pendingNoteActions
      );
      this._pendingAlmanacActions = mergeActions(
        resp.almanac_actions,
        this._pendingAlmanacActions
      );
      this._pendingComfortBoostActions = mergeActions(
        resp.comfort_boost_actions,
        this._pendingComfortBoostActions
      );
      this._pendingRoomOverrideActions = mergeActions(
        resp.room_override_actions,
        this._pendingRoomOverrideActions
      );
      this._pendingQuestionResolutions = mergeActions(
        resp.question_resolutions,
        this._pendingQuestionResolutions
      );
      this._scrollToBottom();
    } catch (err) {
      if (seq !== this._sendSeq) {
        return;
      }
      this._error = extractErrorMessage(err, 'Failed to reach HVAC Butler.');
    } finally {
      if (seq === this._sendSeq) {
        this._sending = false;
        this._focusComposer();
      }
    }
  }

  private async _done(): Promise<void> {
    if (this._committing || this._sending) return;

    const pendingText = this._draft.trim();
    const finalMessages: BriefingMessage[] = pendingText
      ? [...this._messages, { role: 'user', content: pendingText }]
      : [...this._messages];

    const hasUserMessage = finalMessages.some((m) => m.role === 'user');
    if (!hasUserMessage || !this.hass) {
      this._cancel();
      return;
    }

    // If the user typed a new message right before hitting Done, clear stale actions
    // so the backend runs a fresh finalize pass incorporating that last message.
    if (pendingText) {
      this._pendingActions = [];
      this._pendingNoteActions = [];
      this._pendingAlmanacActions = [];
      this._pendingComfortBoostActions = [];
      this._pendingRoomOverrideActions = [];
      this._pendingQuestionResolutions = [];
    }
    const actionsToSend = this._pendingActions;
    const noteActionsToSend = this._pendingNoteActions;
    const almanacActionsToSend = this._pendingAlmanacActions;
    const comfortBoostActionsToSend = this._pendingComfortBoostActions;
    const roomOverrideActionsToSend = this._pendingRoomOverrideActions;
    const resolutionsToSend = this._pendingQuestionResolutions;

    this._messages = finalMessages;
    this._draft = '';
    this._error = null;
    this._committing = true;

    try {
      const resp = await this.hass.callWS<BriefCommitResponse>({
        type: 'hvac_butler/brief_commit',
        messages: finalMessages,
        calendar_actions: actionsToSend,
        note_actions: noteActionsToSend,
        almanac_actions: almanacActionsToSend,
        comfort_boost_actions: comfortBoostActionsToSend,
        room_override_actions: roomOverrideActionsToSend,
        question_resolutions: resolutionsToSend,
        session_id: this._sessionId,
        mode: this.initialFocus
      });
      this.dispatchEvent(
        new CustomEvent('brief-committed', {
          detail: resp,
          bubbles: true,
          composed: true
        })
      );
      this._cancel();
    } catch (err) {
      this._error = extractErrorMessage(err, 'Failed to save calendar notes.');
      this._committing = false;
    }
  }

  render() {
    const busy = this._sending || this._committing;

    return html`
      <div
        class="dialog"
        role="dialog"
        aria-modal="true"
        aria-label="Call Butler"
        @click=${(e: Event) => e.stopPropagation()}
      >
        <div class="header">
          <div class="header-left">
            <img class="header-avatar" src=${BUTLER_HEAD_DATA_URI} alt="" />
            <div class="header-titles">
              <span class="header-title">Call Butler</span>
              <span class="header-sub">
                Upcoming events &amp; standing house or space guidance
              </span>
            </div>
          </div>
          <button
            class="close-btn"
            aria-label="Save and close"
            title="Save and close"
            ?disabled=${busy}
            @click=${() => void this._done()}
          >
            &times;
          </button>
        </div>

        <div class="messages">
          ${this._messages.map(
            (m) => html`
              <div class="msg-row ${m.role}">
                ${m.role === 'assistant'
                  ? html`<img class="msg-avatar" src=${BUTLER_HEAD_DATA_URI} alt="" />`
                  : nothing}
                <div class="bubble">${m.content}</div>
              </div>
            `
          )}
          ${this._sending
            ? html`
                <div class="msg-row assistant">
                  <img class="msg-avatar" src=${BUTLER_HEAD_DATA_URI} alt="" />
                  <div class="bubble typing">Thinking…</div>
                </div>
              `
            : nothing}
        </div>

        ${this._error ? html`<div class="error-banner">${this._error}</div>` : nothing}

        ${this._hasPendingChanges && !this._sending
          ? html`
              <div class="pending-banner" role="status">
                <span class="pending-dot" aria-hidden="true"></span>
                <span>
                  Ready to apply (${this._pendingSummaryParts.join(', ')}) —
                  click <strong>Save &amp; Apply</strong> to commit.
                </span>
              </div>
            `
          : nothing}

        <div class="composer">
          <textarea
            rows="2"
            placeholder="Share upcoming plans or guidance for the house and spaces…"
            .value=${this._draft}
            ?disabled=${busy}
            @input=${(e: Event) => {
              this._draft = (e.target as HTMLTextAreaElement).value;
              this._confirmDiscard = false;
            }}
            @keydown=${(e: KeyboardEvent) => {
              if (e.key === 'Enter' && !e.shiftKey) {
                e.preventDefault();
                void this._send();
              }
            }}
          ></textarea>
          <button
            class="send-btn"
            ?disabled=${busy || !this._draft.trim()}
            @click=${() => void this._send()}
          >
            Send
          </button>
        </div>

        <div class="footer">
          <button
            class="cancel-btn ${this._confirmDiscard ? 'danger' : ''}"
            ?disabled=${this._committing}
            @click=${this._handleCancelClick}
          >
            ${this._confirmDiscard ? 'Discard changes?' : 'Cancel'}
          </button>
          <button
            class="done-btn ${this._hasPendingChanges || this._readyToCommit
              ? 'ready'
              : ''}"
            ?disabled=${busy}
            @click=${() => void this._done()}
          >
            ${this._committing
              ? 'Saving…'
              : this._hasPendingChanges || this._readyToCommit
                ? 'Save & Apply'
                : 'Done'}
          </button>
        </div>
      </div>
    `;
  }
}

declare global {
  interface HTMLElementTagNameMap {
    'butler-brief-modal': ButlerBriefModal;
  }
}
