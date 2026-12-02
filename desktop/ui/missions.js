'use strict';
/**
 * Mission Control — the native view over the persistent-mission runtime.
 *
 * Read and control only what the backend already serves; there is no new endpoint and
 * no second journal. Everything here goes through the same `api:request` bridge the
 * rest of the renderer uses, and `/voiceos` is already in the main process's allowlist.
 *
 *   GET  /voiceos/missions                     -> list
 *   GET  /voiceos/missions/{id}                -> mission, attempts, pending actions
 *   GET  /voiceos/missions/{id}/incidents      -> incidents
 *   GET  /voiceos/missions/{id}/receipts       -> receipts, or why one cannot be issued
 *   GET  /voiceos/mission-templates            -> templates and their parameters
 *   POST /voiceos/missions                     -> create, directly or from a template
 *   POST /voiceos/missions/{id}/cancel|pause|resume
 *
 * Invariants this view keeps, mirroring the backend rather than decorating it:
 *  - No fake success. A verdict is shown as the last observation found it, with the
 *    observation's own reason. `unknown` is never rendered as healthy.
 *  - A receipt is shown only when one was issued; an attempt that could not establish
 *    one is listed with the backend's reason, not hidden.
 *  - An incident's conclusion is shown with its confidence. `unknown_cause` is shown as
 *    such — never guessed at from the symptom.
 *  - Everything is built with createElement + textContent. No innerHTML anywhere: no
 *    mission objective, incident detail or receipt field is ever parsed as markup.
 *  - Light theme only; reuses the existing `.card`, `.chip`, `.state`, `.kv` tokens.
 */
(function () {
  const api = {};

  const terminal = new Set(['completed', 'cancelled', 'expired']);

  // -- small formatters -----------------------------------------------------
  function when(value) {
    if (!value) return '—';
    const date = typeof value === 'number' ? new Date(value * 1000) : new Date(value);
    if (Number.isNaN(date.getTime())) return '—';
    return date.toLocaleString();
  }

  function verdictClass(verdict) {
    switch (String(verdict || '')) {
      case 'met': return 'ok';
      case 'violated': return 'bad';
      default: return 'warn';
    }
  }

  function stateClass(state) {
    const value = String(state || '');
    if (terminal.has(value)) return 'done';
    if (value === 'escalated' || value === 'blocked') return 'bad';
    if (value === 'waiting_approval' || value === 'paused') return 'warn';
    return 'live';
  }

  function chip(label, cls) {
    const node = document.createElement('span');
    node.className = `chip${cls ? ' ' + cls : ''}`;
    node.textContent = label;
    return node;
  }

  function row(label, value) {
    const wrap = document.createElement('div');
    wrap.className = 'kv';
    const key = document.createElement('span');
    key.className = 'kv-k';
    key.textContent = label;
    const val = document.createElement('span');
    val.className = 'kv-v';
    val.textContent = value === undefined || value === null || value === '' ? '—' : String(value);
    wrap.append(key, val);
    return wrap;
  }

  // Clearing a container without `replaceChildren`, which old Electron predates and the
// test harness does not implement. Same effect: remove every child, then append.
function clearInto(host) {
  if (!host) return host;
  while (host.firstChild) host.removeChild(host.firstChild);
  return host;
}

function note(text) {
    const p = document.createElement('p');
    p.className = 'card-note';
    p.textContent = text;
    return p;
  }

  function empty(text) {
    const div = document.createElement('div');
    div.className = 'empty';
    div.textContent = text;
    return div;
  }

  // -- rendering ------------------------------------------------------------
  function missionCard(mission, { onSelect } = {}) {
    const card = document.createElement('button');
    card.type = 'button';
    card.className = 'row';
    card.dataset.missionId = mission.mission_id;

    const head = document.createElement('div');
    head.style.display = 'flex';
    head.style.alignItems = 'center';
    head.style.gap = '8px';
    head.append(chip(mission.state, stateClass(mission.state)));
    const title = document.createElement('strong');
    title.textContent = mission.objective || mission.mission_id;
    head.append(title);

    const meta = document.createElement('div');
    meta.className = 'card-note';
    // The verdict is the last observation's own answer. `unknown` says so rather than
    // rendering as a neutral "fine".
    meta.textContent = [
      `verdict ${mission.verdict || 'unknown'}`,
      mission.verdict_at ? `observed ${when(mission.verdict_at)}` : 'not observed yet',
      `repairs ${mission.repairs || 0}/${mission.max_repairs || 0}`,
      mission.resources && mission.resources.length ? `resource ${mission.resources[0]}` : '',
    ].filter(Boolean).join(' · ');
    card.append(head, meta);
    if (mission.reason) card.append(note(mission.reason));
    if (onSelect) card.addEventListener('click', () => onSelect(mission.mission_id));
    return card;
  }

  function attemptRow(attempt) {
    const wrap = document.createElement('div');
    wrap.className = 'row';
    const head = document.createElement('div');
    head.append(chip(attempt.state || 'unknown', stateClass(attempt.state)));
    const label = document.createElement('strong');
    label.textContent = attempt.action_type || 'repair';
    head.append(label);
    wrap.append(head);
    wrap.append(row('proposed', when(attempt.created_at)));
    if (attempt.fault) wrap.append(row('fault', attempt.fault));
    if (attempt.execution_id) wrap.append(row('execution', attempt.execution_id));
    if (attempt.detail) wrap.append(note(attempt.detail));
    return wrap;
  }

  function incidentRow(incident) {
    const wrap = document.createElement('div');
    wrap.className = 'row';
    const head = document.createElement('div');
    head.append(chip(incident.state || 'open', stateClass(incident.state)));
    const label = document.createElement('strong');
    label.textContent = incident.symptom || incident.resource || incident.incident_id;
    head.append(label);
    wrap.append(head);
    // The conclusion is stated with its provenance: an unattributed violation is
    // `unknown_cause`, shown as such rather than inferred from the symptom.
    wrap.append(row('conclusion', incident.conclusion || 'unknown_cause'));
    wrap.append(row('opened', when(incident.at)));
    if (incident.resolved_at) wrap.append(row('resolved', when(incident.resolved_at)));
    if (incident.unattributed) {
      wrap.append(note('No observation established a cause, so none is claimed.'));
    }
    // CausalXRay hypotheses: candidate explanations with what is observed for and
    // against each, and — most useful — which check was not run, so the reader knows
    // the next experiment rather than a guess. Confidence is the engine's own level,
    // never a percentage this page invented.
    const hypotheses = Array.isArray(incident.hypotheses) ? incident.hypotheses : [];
    if (hypotheses.length) {
      for (const h of hypotheses) {
        const line = document.createElement('div');
        line.className = 'kv';
        const k = document.createElement('span');
        k.className = 'kv-k';
        k.textContent = `hypothesis (${h.confidence || 'unresolved'})`;
        const v = document.createElement('span');
        v.className = 'kv-v';
        const parts = [h.description || h.fault || h.hypothesis_id || 'candidate'];
        if (Array.isArray(h.supporting) && h.supporting.length) parts.push(`support: ${h.supporting.length}`);
        if (Array.isArray(h.contradicting) && h.contradicting.length) parts.push(`contradict: ${h.contradicting.length}`);
        if (Array.isArray(h.missing) && h.missing.length) parts.push(`missing check: ${h.missing.join(', ')}`);
        if (h.repair_target) parts.push(`would repair: ${h.repair_target}`);
        v.textContent = parts.join(' · ');
        line.append(k, v);
        wrap.append(line);
      }
    }
    return wrap;
  }

  function receiptRow(receipt) {
    const wrap = document.createElement('div');
    wrap.className = 'row';
    const head = document.createElement('div');
    head.append(chip(receipt.outcome || 'unknown', stateClass(receipt.outcome)));
    const label = document.createElement('strong');
    label.textContent = receipt.receipt_id || 'receipt';
    head.append(label);
    wrap.append(head);
    wrap.append(row('action', receipt.action_type));
    wrap.append(row('verdict after repair', receipt.verdict || 'unknown'));
    if (receipt.execution_id) wrap.append(row('execution', receipt.execution_id));
    if (receipt.resource) wrap.append(row('resource', receipt.resource));
    wrap.append(row('issued', when(receipt.issued_at)));
    // Provenance: what this attempt directly repaired vs. what merely came back because
    // a dependency did. A downstream resource must never be shown as having repaired
    // itself when only an upstream was changed, so these are distinct lines.
    const direct = Array.isArray(receipt.directly_repaired) ? receipt.directly_repaired : [];
    const indirect = Array.isArray(receipt.restored_indirectly) ? receipt.restored_indirectly : [];
    const notSeen = Array.isArray(receipt.not_observed) ? receipt.not_observed : [];
    if (direct.length) wrap.append(row('directly repaired', direct.join(', ')));
    if (indirect.length) wrap.append(row('restored indirectly', indirect.join(', ')));
    if (notSeen.length) wrap.append(row('not observed by this attempt', notSeen.join(', ')));
    return wrap;
  }

  function unavailableRow(entry) {
    const wrap = document.createElement('div');
    wrap.className = 'row';
    wrap.append(chip('no receipt', 'warn'));
    wrap.append(note(entry.reason || 'no receipt could be established for this attempt'));
    return wrap;
  }

  function renderList(host, missions, { onSelect } = {}) {
    if (!host) return;
    clearInto(host);
    if (!missions || !missions.length) {
      host.append(empty('No missions yet. Create one, or start from a template.'));
      return;
    }
    for (const mission of missions) host.append(missionCard(mission, { onSelect }));
  }

  function renderDetail(hosts, detail) {
    if (!hosts) return;
    const { metrics, attempts, incidents, receipts } = hosts;
    const mission = detail && detail.mission;
    if (metrics) {
      clearInto(metrics);
      if (mission) {
        metrics.append(
          row('state', mission.state),
          row('verdict', mission.verdict || 'unknown'),
          row('observed', when(mission.verdict_at)),
          row('repairs', `${mission.repairs || 0} of ${mission.max_repairs || 0} (budget reserved)`),
          row('dispatched', `${mission.dispatches ?? 0} effect(s) actually run`),
          row('recovery policy', mission.recovery),
          row('resource', (mission.resources || [])[0] || ''),
        );
      }
    }
    if (attempts) {
      clearInto(attempts);
      const list = (detail && detail.attempts) || [];
      if (!list.length) attempts.append(empty('No recovery attempts yet.'));
      for (const attempt of list) attempts.append(attemptRow(attempt));
    }
    if (incidents) {
      clearInto(incidents);
      const list = (detail && detail.incidents) || [];
      if (!list.length) incidents.append(empty('No incidents recorded.'));
      for (const incident of list) incidents.append(incidentRow(incident));
    }
    if (receipts) {
      clearInto(receipts);
      const issued = (detail && detail.receipts) || [];
      const missing = (detail && detail.unavailable) || [];
      if (!issued.length && !missing.length) receipts.append(empty('No receipts yet.'));
      for (const receipt of issued) receipts.append(receiptRow(receipt));
      for (const entry of missing) receipts.append(unavailableRow(entry));
    }
  }

  // -- wiring ---------------------------------------------------------------
  function install(bridge) {
    const byId = (id) => document.getElementById(id);
    const state = { missions: [], selected: '', templates: [], loading: false };

    async function call(method, path, body) {
      const result = await bridge.request({ method, path, body: body === undefined ? null : body });
      if (!result || !result.ok) {
        const detail = (result && result.body && result.body.detail) || (result && result.error)
          || `request failed (${result ? result.status : 'no answer'})`;
        throw new Error(String(detail));
      }
      return result.body;
    }

    function message(text) {
      const node = byId('missionsMessage');
      if (node) node.textContent = text || '';
    }

    async function refresh() {
      if (state.loading) return;
      state.loading = true;
      message('');
      try {
        const body = await call('GET', '/voiceos/missions?limit=100');
        state.missions = (body && body.missions) || [];
        const count = byId('missionsCount');
        if (count) {
          count.textContent = state.missions.length
            ? `${state.missions.length} mission${state.missions.length === 1 ? '' : 's'}`
            : 'No missions.';
        }
        renderList(byId('missionsList'), state.missions, { onSelect: select });
        if (!state.selected && state.missions.length) await select(state.missions[0].mission_id);
        else if (state.selected) await select(state.selected);
      } catch (error) {
        message(`Could not load missions: ${error.message}`);
      } finally {
        state.loading = false;
      }
    }

    async function select(missionId) {
      state.selected = missionId;
      const detail = byId('missionsDetail');
      if (detail) detail.hidden = false;
      try {
        const body = await call('GET', `/voiceos/missions/${encodeURIComponent(missionId)}`);
        const incidents = await call('GET', `/voiceos/missions/${encodeURIComponent(missionId)}/incidents`)
          .catch(() => ({ incidents: [] }));
        const receipts = await call('GET', `/voiceos/missions/${encodeURIComponent(missionId)}/receipts`)
          .catch(() => ({ receipts: [], unavailable: [] }));
        const mission = body.mission;
        const title = byId('missionsDetailTitle');
        if (title) title.textContent = mission.objective || mission.mission_id;
        const objective = byId('missionsDetailObjective');
        if (objective) objective.textContent = `${mission.mission_id} · ${mission.recovery}`;
        const reason = byId('missionsReason');
        if (reason) reason.textContent = mission.reason || '';
        renderDetail({
          metrics: byId('missionsMetrics'),
          attempts: byId('missionsAttempts'),
          incidents: byId('missionsIncidents'),
          receipts: byId('missionsReceipts'),
        }, {
          mission,
          attempts: body.attempts || [],
          incidents: incidents.incidents || [],
          receipts: receipts.receipts || [],
          unavailable: receipts.unavailable || [],
        });
      } catch (error) {
        message(`Could not read this mission: ${error.message}`);
      }
    }

    async function control(action) {
      if (!state.selected) return;
      try {
        const body = await call('POST', `/voiceos/missions/${encodeURIComponent(state.selected)}/${action}`);
        message(action === 'cancel'
          ? `Cancelled. ${body.closed_actions && body.closed_actions.length
            ? `${body.closed_actions.length} parked approval(s) closed so none can resume.`
            : 'No parked approvals were open.'}`
          : `Mission ${action}d.`);
        await refresh();
      } catch (error) {
        message(`${action} was refused: ${error.message}`);
      }
    }

    async function loadProjects() {
      const selectNode = byId('missionsProject');
      if (!selectNode) return;
      try {
        const body = await call('GET', '/api/v1/projects');
        const projects = Array.isArray(body.projects) ? body.projects : [];
        const current = selectNode.value;
        clearInto(selectNode);
        const none = document.createElement('option');
        none.value = '';
        none.textContent = projects.length ? 'No project (unscoped)' : 'No registered projects';
        selectNode.append(none);
        for (const project of projects) {
          const option = document.createElement('option');
          option.value = project.project_id;
          option.textContent = project.name || project.project_id;
          selectNode.append(option);
        }
        // Keep a still-valid choice the user already made; otherwise default to the
        // active project so the common case is one click.
        const ids = new Set(projects.map((project) => project.project_id));
        const active = body.selected && body.selected.project_id
          ? String(body.selected.project_id) : '';
        selectNode.value = ids.has(current) ? current
          : (active && ids.has(active) ? active : '');
      } catch (error) {
        clearInto(selectNode);
        const none = document.createElement('option');
        none.value = '';
        none.textContent = `Projects unavailable: ${error.message}`;
        selectNode.append(none);
      }
    }

    async function loadTemplates() {
      try {
        const body = await call('GET', '/voiceos/mission-templates');
        state.templates = (body && body.templates) || [];
      } catch (error) {
        message(`Could not load templates: ${error.message}`);
        state.templates = [];
      }
      await loadProjects();
      const selectNode = byId('missionsTemplate');
      if (!selectNode) return;
      clearInto(selectNode);
      for (const item of state.templates) {
        const option = document.createElement('option');
        option.value = item.template;
        option.textContent = item.title;
        selectNode.append(option);
      }
      renderTemplateFields();
    }

    function renderTemplateFields() {
      const selectNode = byId('missionsTemplate');
      const fields = byId('missionsTemplateFields');
      const summary = byId('missionsTemplateSummary');
      if (!selectNode || !fields) return;
      const chosen = state.templates.find((item) => item.template === selectNode.value);
      clearInto(fields);
      if (!chosen) {
        if (summary) summary.textContent = '';
        return;
      }
      if (summary) {
        summary.textContent = `${chosen.summary} (recovery: ${chosen.recovery}, at most ${chosen.max_repairs} repair attempt(s))`;
      }
      for (const parameter of chosen.parameters) {
        const label = document.createElement('label');
        label.textContent = parameter.name;
        const input = document.createElement('input');
        input.className = 'input';
        input.dataset.parameter = parameter.name;
        input.placeholder = parameter.description;
        input.required = Boolean(parameter.required);
        label.append(input);
        fields.append(label);
      }
    }

    async function create() {
      const selectNode = byId('missionsTemplate');
      const fields = byId('missionsTemplateFields');
      const result = byId('missionsCreateMessage');
      if (!selectNode || !fields) return;
      const parameters = {};
      for (const input of fields.querySelectorAll('input[data-parameter]')) {
        const value = input.value.trim();
        if (value) parameters[input.dataset.parameter] = value;
      }
      const chosen = state.templates.find((item) => item.template === selectNode.value);
      const projectSelect = byId('missionsProject');
      const projectId = projectSelect ? projectSelect.value.trim() : '';
      // A service or managed-process mission names a resource the project owns; without
      // a project the backend has nothing to resolve and the mission would observe a
      // resource that never exists. Refuse before sending, and say which field to set,
      // rather than creating a mission that silently cannot work.
      if (chosen && (chosen.contract === 'http_service' || chosen.contract === 'managed_process')
          && !projectId) {
        if (result) result.textContent = 'Choose the project that owns this service first.';
        if (projectSelect) projectSelect.focus();
        return;
      }
      if (result) result.textContent = 'Creating…';
      try {
        const body = await call('POST', '/voiceos/missions', {
          template: selectNode.value,
          parameters,
          // A service mission is scoped to the project that owns the service; without
          // this the resource lookup has no project to search and reports the service
          // as unavailable. An empty value is "unscoped", which is what file/app
          // templates need and is the honest default when no project is registered.
          project_id: projectId || undefined,
        });
        if (result) result.textContent = `Created ${body.mission_id}.`;
        const card = byId('missionsNewCard');
        if (card) card.hidden = true;
        state.selected = body.mission_id;
        await refresh();
      } catch (error) {
        if (result) result.textContent = `Refused: ${error.message}`;
      }
    }

    const byIdOn = (id, type, handler) => {
      const node = byId(id);
      if (node) node.addEventListener(type, handler);
    };
    byIdOn('missionsRefresh', 'click', () => refresh());
    byIdOn('missionsPause', 'click', () => control('pause'));
    byIdOn('missionsResume', 'click', () => control('resume'));
    byIdOn('missionsCancel', 'click', () => control('cancel'));
    byIdOn('missionsNew', 'click', async () => {
      const card = byId('missionsNewCard');
      if (card) card.hidden = false;
      await loadTemplates();
    });
    byIdOn('missionsCancelNew', 'click', () => {
      const card = byId('missionsNewCard');
      if (card) card.hidden = true;
    });
    byIdOn('missionsTemplate', 'change', renderTemplateFields);
    byIdOn('missionsCreate', 'click', create);

    return { refresh, select, control, loadTemplates, create, state };
  }

  Object.assign(api, {
    install,
    missionCard,
    attemptRow,
    incidentRow,
    receiptRow,
    unavailableRow,
    renderList,
    renderDetail,
    stateClass,
    verdictClass,
    when,
  });

  if (typeof module !== 'undefined' && module.exports) module.exports = api;
  if (typeof window !== 'undefined') window.ActionMeshMissions = api;
})();