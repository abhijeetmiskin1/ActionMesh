'use strict';

const STAGES = new Set(['renderer_loaded', 'app_initialized', 'projects_loaded', 'goal_history_loaded']);

function safeIdList(value, limit = 100) {
  if (!Array.isArray(value)) return [];
  return value.filter((item) => typeof item === 'string' && /^[a-f0-9]{16,64}$/i.test(item))
    .slice(0, limit);
}

class UiReadiness {
  constructor() { this.stages = Object.create(null); }

  mark(stage, detail = {}) {
    if (!STAGES.has(stage)) return false;
    const value = { ready: true, at: new Date().toISOString() };
    if (stage === 'projects_loaded') {
      value.project_ids = safeIdList(detail.project_ids);
      value.selected_project_id = safeIdList([detail.selected_project_id])[0] || '';
      value.goal_ids = safeIdList(detail.goal_ids);
    } else if (stage === 'goal_history_loaded') {
      value.goal_id = safeIdList([detail.goal_id])[0] || '';
      value.event_ids = Array.isArray(detail.event_ids)
        ? detail.event_ids.filter((id) => Number.isSafeInteger(id) && id > 0).slice(0, 100) : [];
    }
    this.stages[stage] = value;
    return true;
  }

  snapshot() { return JSON.parse(JSON.stringify(this.stages)); }
}

module.exports = { UiReadiness, safeIdList };
