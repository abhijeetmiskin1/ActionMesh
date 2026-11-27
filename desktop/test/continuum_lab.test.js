'use strict';

const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');

const ui = path.join(__dirname, '..', 'ui');
const html = fs.readFileSync(path.join(ui, 'index.html'), 'utf8');
const app = fs.readFileSync(path.join(ui, 'app.js'), 'utf8');
const main = fs.readFileSync(path.join(__dirname, '..', 'app', 'main.js'), 'utf8');

test('Continuum Lab exposes the four live workspaces and retains GoalGuard', () => {
  for (const tab of ['mission', 'chaos', 'proof', 'intent', 'goalguard']) {
    assert.match(html, new RegExp(`data-lab-tab="${tab}"`));
    assert.match(html, new RegExp(`data-lab-panel="${tab}"`));
  }
  assert.match(html, /id="continuumForm"/);
  assert.match(html, /id="continuumStop"/);
});

test('Mission Control uses live ActionMesh records and cancellation route', () => {
  assert.match(app, /GET\('\/ready'\).*GET\('\/continuum'\).*GET\('\/approvals'\)/s);
  assert.match(app, /GET\('\/executions\?limit=30'\)/);
  assert.match(app, /POST\(`\/executions\/\$\{encodeURIComponent\(item\.execution_id\)\}\/cancel`\)/);
  assert.match(html, /Emergency Stop requests cancellation/);
});

test('ChaosStage and IntentCanvas remain on the existing Continuum action path', () => {
  assert.match(app, /labPost\('\/continuum\/stop-demo'\)/);
  assert.match(app, /labPost\('\/continuum\/check'\)/);
  assert.match(app, /POST\('\/continuum', \{ description:/);
  assert.match(app, /fixed local Continuum service/);
});

test('ProofLens selects real project task runs and displays persisted evidence provenance', () => {
  assert.match(html, /id="proofProject"/);
  assert.match(html, /id="proofRun"/);
  assert.match(html, /id="proofGoal"/);
  assert.match(html, /id="proofGoalEvidence"/);
  assert.match(html, /Verify selected run/);
  assert.match(app, /task-runs\?limit=100&offset=0/);
  assert.match(app, /task-runs\/\$\{encodeURIComponent\(runId\)\}\/evidence/);
  assert.match(app, /proof\.provenance\?\.sources/);
  assert.match(app, /api\/v1\/goals\?project_id=/);
  assert.match(html, /Load older observations/);
  assert.match(app, /historical \/ stale/);
  assert.doesNotMatch(app, /fixed demo fixture claim/);
});

test('packaged Settings reports Electron and authenticated backend profile identities', () => {
  assert.match(main, /profile_id: activeProfile\.id/);
  assert.match(main, /profile_path: activeProfile\.path/);
  assert.match(main, /authenticated_backend_profile_id/);
  assert.match(main, /authenticated_backend_profile_path/);
  assert.match(app, /Electron profile ID/);
  assert.match(app, /Backend profile ID/);
  assert.match(app, /Authenticated backend identity/);
});
