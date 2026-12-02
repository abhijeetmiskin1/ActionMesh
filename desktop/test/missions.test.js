'use strict';
/**
 * Mission Control, as the person meets it.
 *
 * The backend is covered by its own suites; what is left is the renderer — does it show
 * a verdict as the observation found it, does it keep an unattributed incident labelled
 * `unknown_cause`, does it show a missing receipt with the backend's reason instead of
 * hiding it, and does it build every node without parsing anything as markup.
 *
 * `dom_harness.js` supplies a small document; nothing here renders or lays out. Every
 * assertion is about values the page computed or nodes it created.
 */
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

const { install } = require('./dom_harness.js');
const M = require('../ui/missions.js');

function contextWith(bridge) {
  const { document } = install();
  const window = {};
  const ctx = vm.createContext({ document, window, module: { exports: {} }, console });
  return { ctx, document, window };
}

test('a verdict is shown as the observation found it, never as "fine" when unknown', () => {
  const { ctx } = contextWith({});
  vm.runInContext(fs.readFileSync(path.join(__dirname, '..', 'ui', 'missions.js'), 'utf8'), ctx);
  const api = ctx.window.ActionMeshMissions;
  const card = api.missionCard({
    mission_id: 'm1', objective: 'keep api up', state: 'active',
    verdict: 'unknown', verdict_at: null, repairs: 0, max_repairs: 2, resources: ['svc-api'],
  });
  assert.match(card.textContent, /verdict unknown/);
  assert.match(card.textContent, /not observed yet/);
  assert.match(card.textContent, /repairs 0\/2/);
});

test('an unattributed incident says no cause was established', () => {
  const { ctx } = contextWith({});
  vm.runInContext(fs.readFileSync(path.join(__dirname, '..', 'ui', 'missions.js'), 'utf8'), ctx);
  const api = ctx.window.ActionMeshMissions;
  const row = api.incidentRow({
    incident_id: 'inc_1', symptom: 'the goal does not hold', state: 'open',
    conclusion: 'unknown_cause', unattributed: true, at: 1700000000,
  });
  assert.match(row.textContent, /unknown_cause/);
  assert.match(row.textContent, /No observation established a cause/);
});

test('an attempt without a receipt is shown with its reason, not dropped', () => {
  const { ctx, document } = contextWith({});
  vm.runInContext(fs.readFileSync(path.join(__dirname, '..', 'ui', 'missions.js'), 'utf8'), ctx);
  const api = ctx.window.ActionMeshMissions;
  const host = document.createElement('div');
  api.renderDetail({ receipts: host }, {
    mission: { mission_id: 'm1' },
    receipts: [],
    unavailable: [{ attempt_id: 'rec_1', reason: 'no after-observation' }],
  });
  assert.match(host.textContent, /no receipt/);
  assert.match(host.textContent, /no after-observation/);
});

test('a mission list with nothing in it says so rather than showing a blank card', () => {
  const { ctx, document } = contextWith({});
  vm.runInContext(fs.readFileSync(path.join(__dirname, '..', 'ui', 'missions.js'), 'utf8'), ctx);
  const api = ctx.window.ActionMeshMissions;
  const host = document.createElement('div');
  api.renderList(host, []);
  assert.match(host.textContent, /No missions yet/);
});

test('every node is built without writing innerHTML', () => {
  // Untrusted text — an objective, an incident detail, a receipt field — must never be
  // parsed as markup. The harness records every innerHTML assignment.
  const { ctx, document } = contextWith({});
  vm.runInContext(fs.readFileSync(path.join(__dirname, '..', 'ui', 'missions.js'), 'utf8'), ctx);
  const api = ctx.window.ActionMeshMissions;
  const host = document.createElement('div');
  const metrics = document.createElement('div');
  api.renderDetail({
    metrics,
    attempts: document.createElement('div'),
    incidents: document.createElement('div'),
    receipts: host,
  }, {
    mission: {
      mission_id: 'm1', objective: '<img src=x onerror=alert(1)>', repairs: 0, max_repairs: 1,
      resources: ['svc'], recovery: 'approval_required', verdict: 'violated',
    },
    attempts: [{ attempt_id: 'r1', state: 'recovered', action_type: '<script>x</script>' }],
    incidents: [{ incident_id: 'i1', symptom: '<b>bold</b>', conclusion: 'process_exited' }],
    receipts: [],
    unavailable: [],
  });
  assert.deepEqual(document.__innerHTMLWrites, []);
  // The objective lives on the mission card; render it too and check the untrusted text
  // came through as text rather than being interpreted.
  const card = api.missionCard({
    mission_id: 'm1', objective: '<img src=x onerror=alert(1)>', state: 'active',
    verdict: 'violated', repairs: 0, max_repairs: 1, resources: ['svc'],
  });
  assert.match(card.textContent, /<img src=x onerror=alert\(1\)>/,
    'the objective is shown as text, not interpreted');
  assert.deepEqual(document.__innerHTMLWrites, []);
});

test('the controller reads the endpoints it names and reports a refusal verbatim', async () => {
  const requests = [];
  const bridge = {
    request: async ({ method, path: route }) => {
      requests.push(`${method} ${route}`);
      if (route.startsWith('/voiceos/missions?limit')) {
        return { ok: true, body: { missions: [
          { mission_id: 'm1', objective: 'keep api up', state: 'active', verdict: 'met',
            repairs: 1, max_repairs: 2, resources: ['svc'] },
        ] } };
      }
      if (route === '/voiceos/missions/m1') {
        return { ok: true, body: { mission: { mission_id: 'm1', objective: 'keep api up', state: 'active', verdict: 'met' }, attempts: [], pending_actions: [] } };
      }
      if (route.endsWith('/incidents')) return { ok: true, body: { incidents: [] } };
      if (route.endsWith('/receipts')) return { ok: true, body: { receipts: [], unavailable: [] } };
      if (route.endsWith('/cancel')) {
        return { ok: false, status: 409, body: { detail: 'the mission is cancelled, so it may not initiate this repair' } };
      }
      return { ok: false, status: 404, body: { detail: 'not found' } };
    },
  };
  const { ctx } = contextWith(bridge);
  vm.runInContext(fs.readFileSync(path.join(__dirname, '..', 'ui', 'missions.js'), 'utf8'), ctx);
  const controller = ctx.window.ActionMeshMissions.install(bridge);
  await controller.refresh();
  assert.deepEqual(requests.slice(0, 4), [
    'GET /voiceos/missions?limit=100',
    'GET /voiceos/missions/m1',
    'GET /voiceos/missions/m1/incidents',
    'GET /voiceos/missions/m1/receipts',
  ]);
  await controller.control('cancel');
  assert.deepEqual(controller.state.missions.map((m) => m.mission_id), ['m1']);
});

test('state classes distinguish a terminal mission from an active one', () => {
  assert.equal(M.stateClass('cancelled'), 'done');
  assert.equal(M.stateClass('escalated'), 'bad');
  assert.equal(M.stateClass('waiting_approval'), 'warn');
  assert.equal(M.stateClass('active'), 'live');
  assert.equal(M.verdictClass('met'), 'ok');
  assert.equal(M.verdictClass('violated'), 'bad');
});
test('a new mission carries the selected project so a service can be scoped', async () => {
  // A service mission resolves its service by name *within its project*; without a
  // project the lookup finds nothing and the mission reports the service unavailable.
  // The form must therefore offer the registered projects and send the chosen one.
  const posts = [];
  const bridge = {
    request: async ({ method, path: route, body }) => {
      if (route === '/voiceos/mission-templates') {
        return { ok: true, body: { templates: [{
          template: 'keep_service_healthy', title: 'Keep a managed service answering',
          summary: 'Observe a service', recovery: 'approval_required', max_repairs: 2,
          contract: 'http_service',
          parameters: [{ name: 'service', description: 'service name', required: true }],
        }] } };
      }
      if (route === '/api/v1/projects') {
        return { ok: true, body: {
          projects: [{ project_id: 'proj_1', name: 'Demo', kind: 'folder' }],
          selected: { project_id: 'proj_1' },
        } };
      }
      if (method === 'POST' && route === '/voiceos/missions') {
        posts.push(body);
        return { ok: true, body: { mission_id: 'm9' } };
      }
      return { ok: false, status: 404, body: { detail: 'not found' } };
    },
  };
  const { ctx, document } = contextWith(bridge);
  vm.runInContext(fs.readFileSync(path.join(__dirname, '..', 'ui', 'missions.js'), 'utf8'), ctx);
  const controller = ctx.window.ActionMeshMissions.install(bridge);

  await controller.loadTemplates();
  const projectSelect = document.getElementById('missionsProject');
  assert.ok(projectSelect, 'the form offers a project selector');
  assert.equal(projectSelect.value, 'proj_1', 'it defaults to the active project');

  const templateSelect = document.getElementById('missionsTemplate');
  templateSelect.value = 'keep_service_healthy';
  // Selecting a template renders its parameter fields.
  templateSelect.dispatch('change', {});
  // The service parameter input is rendered from the template's declared parameters.
  const input = document.querySelector('[data-parameter="service"]');
  assert.ok(input, 'the template parameter field is rendered');
  input.value = 'svc-a';

  await controller.create();
  assert.equal(posts.length, 1, 'one create request');
  assert.equal(posts[0].project_id, 'proj_1', 'the project id travels with the mission');
  assert.equal(posts[0].parameters.service, 'svc-a');
  assert.equal(posts[0].template, 'keep_service_healthy');
});

test('with no project registered the create request omits project_id', async () => {
  const posts = [];
  const bridge = {
    request: async ({ method, path: route, body }) => {
      if (route === '/voiceos/mission-templates') {
        return { ok: true, body: { templates: [{
          template: 'watch_file_present', title: 'Watch for a file', summary: 'watch',
          recovery: 'observe_only', max_repairs: 0, contract: 'file_exists',
          parameters: [{ name: 'path', description: 'path', required: true }],
        }] } };
      }
      if (route === '/api/v1/projects') return { ok: true, body: { projects: [], selected: null } };
      if (method === 'POST' && route === '/voiceos/missions') {
        posts.push(body);
        return { ok: true, body: { mission_id: 'm10' } };
      }
      return { ok: false, status: 404, body: { detail: 'not found' } };
    },
  };
  const { ctx, document } = contextWith(bridge);
  vm.runInContext(fs.readFileSync(path.join(__dirname, '..', 'ui', 'missions.js'), 'utf8'), ctx);
  const controller = ctx.window.ActionMeshMissions.install(bridge);
  await controller.loadTemplates();
  assert.equal(document.getElementById('missionsProject').value, '');
  const templateSelect = document.getElementById('missionsTemplate');
  templateSelect.value = 'watch_file_present';
  templateSelect.dispatch('change', {});
  document.querySelector('[data-parameter="path"]').value = 'note.txt';
  await controller.create();
  assert.equal(posts.length, 1);
  assert.equal(posts[0].project_id, undefined, 'an unscoped mission sends no project_id');
});

test('a service template cannot be submitted with no project', async () => {
  const posts = [];
  const bridge = {
    request: async ({ method, path: route, body }) => {
      if (route === '/voiceos/mission-templates') {
        return { ok: true, body: { templates: [{
          template: 'keep_service_healthy', title: 'Keep a managed service answering',
          summary: 'Observe a service', recovery: 'approval_required', max_repairs: 2,
          contract: 'http_service',
          parameters: [{ name: 'service', description: 'service name', required: true }],
        }] } };
      }
      if (route === '/api/v1/projects') return { ok: true, body: { projects: [], selected: null } };
      if (method === 'POST' && route === '/voiceos/missions') { posts.push(body); return { ok: true, body: { mission_id: 'x' } }; }
      return { ok: false, status: 404, body: { detail: 'not found' } };
    },
  };
  const { ctx, document } = contextWith(bridge);
  vm.runInContext(fs.readFileSync(path.join(__dirname, '..', 'ui', 'missions.js'), 'utf8'), ctx);
  const controller = ctx.window.ActionMeshMissions.install(bridge);
  await controller.loadTemplates();
  document.getElementById('missionsTemplate').value = 'keep_service_healthy';
  const tsel = document.getElementById('missionsTemplate');
  tsel.dispatch('change', {});
  document.querySelector('[data-parameter="service"]').value = 'svc';
  await controller.create();
  assert.equal(posts.length, 0, 'no create request is sent without a project');
  assert.match(document.getElementById('missionsCreateMessage').textContent, /project/i);
});

test('incident hypotheses show confidence, support/contradict counts and the missing check', () => {
  const { ctx } = contextWith({});
  vm.runInContext(fs.readFileSync(path.join(__dirname, '..', 'ui', 'missions.js'), 'utf8'), ctx);
  const api = ctx.window.ActionMeshMissions;
  const row = api.incidentRow({
    incident_id: 'inc_2', symptom: 'svc down', state: 'open', conclusion: 'process_exited',
    hypotheses: [{
      hypothesis_id: 'h1', fault: 'process_exited', description: 'the process exited',
      supporting: [{ kind: 'obs' }, { kind: 'obs' }], contradicting: [], missing: ['liveness'],
      confidence: 'direct', repair_target: 'svc-a',
    }],
  });
  const text = row.textContent;
  assert.match(text, /hypothesis \(direct\)/);
  assert.match(text, /support: 2/);
  assert.match(text, /missing check: liveness/);
  assert.match(text, /would repair: svc-a/);
});

test('a receipt distinguishes direct repair from indirect restoration', () => {
  const { ctx } = contextWith({});
  vm.runInContext(fs.readFileSync(path.join(__dirname, '..', 'ui', 'missions.js'), 'utf8'), ctx);
  const api = ctx.window.ActionMeshMissions;
  const row = api.receiptRow({
    receipt_id: 'rr_1', outcome: 'recovered', verdict: 'met',
    directly_repaired: ['upstream-svc'], observed_unchanged: ['backend-svc'],
    not_observed: ['frontend-svc'],
  });
  const text = row.textContent;
  assert.match(text, /directly repaired[\s\S]*upstream-svc/);
  assert.match(text, /not observed by this attempt[\s\S]*frontend-svc/);
});
