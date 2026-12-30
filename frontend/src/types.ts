export interface HomeAssistantConnection {
  subscribeMessage?<T = unknown>(
    callback: (msg: T) => void,
    subscribeMessage: Record<string, unknown>,
    options?: { resubscribe?: boolean }
  ): Promise<() => void | Promise<void>>;
  subscribeEvents?<T = unknown>(
    callback: (ev: T) => void,
    eventType?: string
  ): Promise<() => void | Promise<void>>;
  addEventListener?(event: string, callback: () => void): void;
  removeEventListener?(event: string, callback: () => void): void;
}

export interface HomeAssistant {
  states: Record<string, HassEntity>;
  connection?: HomeAssistantConnection;
  callWS<T = unknown>(msg: Record<string, unknown>): Promise<T>;
  callService(
    domain: string,
    service: string,
    serviceData?: Record<string, unknown>
  ): Promise<unknown>;
}

export interface HassEntity {
  entity_id: string;
  state: string;
  attributes: Record<string, unknown>;
  last_changed: string;
  last_updated: string;
}

export interface ScheduleBlockData {
  hvac_mode?: string;
  heat_to?: number;
  cool_to?: number;
  [key: string]: unknown;
}

export interface ScheduleBlock {
  from: string;
  to: string;
  data?: ScheduleBlockData;
}

export const ButlerStatus = {
  IDLE: 'idle',
  PLANNING: 'planning',
  REVISING: 'revising',
  OK: 'ok',
  FALLBACK: 'fallback',
  ERROR: 'error'
} as const;
export type ButlerStatusValue = (typeof ButlerStatus)[keyof typeof ButlerStatus];

export const JournalEntryKind = {
  PLAN: 'plan',
  INTRADAY: 'intraday'
} as const;
export type JournalEntryKindValue =
  (typeof JournalEntryKind)[keyof typeof JournalEntryKind];

export const JournalTriggerType = {
  SCHEDULED_PLAN: 'scheduled_plan',
  MANUAL_PLAN: 'manual_plan',
  MANUAL_INTRADAY: 'manual_intraday',
  WATCH_TRIGGERED: 'watch_triggered',
  BASELINE_SCHEDULE_CHANGED: 'baseline_schedule_changed',
  PRESENCE_CHANGE: 'presence_change',
  ALARM_CHANGE: 'alarm_change',
  CALENDAR_EVENT: 'calendar_event',
  NOTEBOOK_UPDATED: 'notebook_updated',
  CALL_BUTLER: 'call_butler'
} as const;
export type JournalTriggerTypeValue =
  (typeof JournalTriggerType)[keyof typeof JournalTriggerType];

export const HvacMode = {
  OFF: 'off',
  HEAT: 'heat',
  COOL: 'cool',
  HEAT_COOL: 'heat_cool'
} as const;

export const ComfortBoostFeeling = {
  TOO_COLD: 'too_cold',
  TOO_HOT: 'too_hot'
} as const;
export type ComfortBoostFeelingValue =
  (typeof ComfortBoostFeeling)[keyof typeof ComfortBoostFeeling];

export const RoomOverrideAction = {
  SET: 'set',
  CLEAR: 'clear'
} as const;
export type RoomOverrideActionValue =
  (typeof RoomOverrideAction)[keyof typeof RoomOverrideAction];

export const RoomOccupancyOverride = {
  OCCUPIED: 'occupied',
  UNOCCUPIED: 'unoccupied',
  NEUTRAL: 'neutral'
} as const;
export type RoomOccupancyOverrideValue =
  (typeof RoomOccupancyOverride)[keyof typeof RoomOccupancyOverride];

export interface CustomCardEntry {
  type: string;
  name: string;
  description: string;
  preview?: boolean;
  getEntitySuggestion?: (
    hass: HomeAssistant | undefined,
    entityId: string
  ) => { config: Record<string, unknown> } | null;
}

declare global {
  interface Window {
    customCards?: CustomCardEntry[];
  }
}

export interface ComfortBoostRecord {
  feeling: ComfortBoostFeelingValue | string;
  delta_f: number;
  duration_minutes: number;
  applied?: boolean;
}

export interface RoomOverrideRecord {
  action: RoomOverrideActionValue | string;
  override_id?: string;
  rooms?: string[];
  occupancy?: RoomOccupancyOverrideValue | string;
  weight?: number;
  duration_minutes?: number;
  reason?: string;
  applied?: boolean;
}

export interface SpaceWatchRecord {
  space_id?: string;
  watching_summary: string;
  recheck_at_utc: string;
  trigger_count?: number;
  triggers?: Record<string, unknown>[];
  is_default?: boolean;
  is_safety_ceiling?: boolean;
}

export interface JournalSpaceRecord {
  name: string;
  changed: boolean;
  summary: string;
  fallback?: boolean;
  locked?: boolean;
  comfort_boost?: ComfortBoostRecord | null;
  room_overrides?: RoomOverrideRecord[];
  guardrail_notes?: string[];
  watch?: SpaceWatchRecord | null;
  before_blocks?: Record<string, ScheduleBlock[]>;
  after_blocks?: Record<string, ScheduleBlock[]>;
}

export interface JournalTrigger {
  type: JournalTriggerTypeValue | string;
  label: string;
  manual?: boolean;
  space_id?: string;
  sensor?: string;
  state?: string;
  for_minutes?: number;
  from?: string;
  to?: string;
  phase?: string;
  summary?: string;
  reason?: string;
  matched_trigger?: string | null;
  watching_summary?: string;
  [key: string]: unknown;
}

export interface WeatherSnapshot {
  current?: {
    temperature?: number | null;
    condition?: string | null;
    wind_speed?: number | null;
  };
  tomorrow_daily?: {
    date?: string;
    condition?: string | null;
    temp_high?: number | null;
    temp_low?: number | null;
    wind_speed?: number | null;
    precipitation_probability?: number | null;
  };
  periods?: Record<
    string,
    {
      temp_min?: number | null;
      temp_max?: number | null;
      wind_max?: number | null;
      conditions?: string[];
    }
  >;
}

export interface JournalEntry {
  schema_version: number;
  id: string;
  timestamp: string;
  kind: JournalEntryKindValue;
  status: ButlerStatusValue | string;
  heuristic?: boolean;
  trigger: JournalTrigger;
  target_days?: string[];
  weather_snapshot?: WeatherSnapshot | null;
  headline?: string;
  error?: string | null;
  spaces: Record<string, JournalSpaceRecord>;
  raw_response?: unknown;
}

export interface ButlerSpaceSummary {
  space_id: string;
  name: string;
  climate_entity: string;
  butler_schedule?: string | null;
  default_mode: string;
  active_preset?: string | null;
  supports_butler_preset?: boolean;
  locked?: boolean;
}

export interface PendingCalendarQuestion {
  question_id: string;
  event_key: string;
  calendar: string;
  calendar_entity_id: string;
  summary: string;
  start: string;
  end: string;
  all_day: boolean;
  question: string;
  description?: string;
  location?: string;
}

export interface DueAdvisorCheckin {
  uid: string;
  summary: string;
  description?: string;
  start: string;
  end: string;
  all_day: boolean;
  advisor_topic?: string | null;
  notified_at?: string | null;
}

export interface JournalResponse {
  status: string;
  last_nightly_run: string | null;
  last_intraday_run: string | null;
  last_error: string | null;
  spaces: ButlerSpaceSummary[];
  entries: JournalEntry[];
  latest_plan?: JournalEntry | null;
  pending_questions?: PendingCalendarQuestion[];
  due_advisor_checkins?: DueAdvisorCheckin[];
}

export interface HvacButlerCardConfig {
  type: string;
  entity?: string;
  title?: string;
  space_id?: string;
  days?: number;
  limit?: number;
}

export interface BriefingMessage {
  role: 'user' | 'assistant';
  content: string;
}

export interface BriefTurnResponse {
  reply: string;
  ready_to_commit: boolean;
  calendar_actions: Record<string, unknown>[];
  note_actions?: Record<string, unknown>[];
  almanac_actions?: Record<string, unknown>[];
  comfort_boost_actions?: Record<string, unknown>[];
  room_override_actions?: Record<string, unknown>[];
  question_resolutions?: Record<string, unknown>[];
}

export interface BriefCommitResponse {
  committed: {
    added: number;
    updated: number;
    deleted: number;
  };
  notes_committed?: {
    added: number;
    updated: number;
    deleted: number;
  };
  almanac_committed?: {
    added: number;
    updated: number;
    deleted: number;
  };
  comfort_boosts_committed?: {
    applied: number;
    skipped: number;
  };
  room_overrides_committed?: {
    applied: number;
    skipped: number;
  };
  questions_resolved?: number;
  summary_reply?: string;
  triggered_reeval?: boolean;
}
