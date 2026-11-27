'use strict';

const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');

const ui = path.join(__dirname, '..', 'ui');
const html = fs.readFileSync(path.join(ui, 'index.html'), 'utf8');
const app = fs.readFileSync(path.join(ui, 'app.js'), 'utf8');

test('Projects is a primary workspace with registration, real status, goals, and history controls', () => {
  assert.match(html, /data-view="projects"/);
  for (const id of [
    'projectRegisterForm', 'projectPath', 'projectList', 'projectStatus',
    'projectGoalForm', 'projectGoalList', 'projectGoalEvents',
    'projectAllEvents', 'projectOlderEvents',
    'projectPickFolder',
    'projectServiceForm', 'projectServiceName', 'projectServiceCommand',
    'projectServicePort', 'projectServiceTimeout', 'projectServiceList', 'projectGoalService', 'projectGoalRecovery',
    'projectGoalCaptureHash', 'projectGoalHashBaseline',
    'projectGoalProcessExpected', 'projectGoalProcessExpectedLabel',
    'projectTaskForm', 'projectTaskName', 'projectTaskCategory', 'projectTaskCommand',
    'projectTaskArguments', 'projectTaskList', 'projectTaskRuns', 'projectWorkflows', 'projectTaskOutput',
    'projectTaskOutputLimit', 'projectTaskService', 'projectTaskCancelEdit',
  ]) assert.match(html, new RegExp(`id="${id}"`));
  assert.match(app, /POST\('\/api\/v1\/projects'/);
  assert.match(app, /bridge\.pickProjectFolder\(\)/);
  assert.match(app, /GET\(`\/api\/v1\/projects\/\$\{encodeURIComponent\(active\.project_id\)\}\/status`\)/);
  assert.match(app, /POST\('\/api\/v1\/goals'/);
  assert.match(html, /value="file_sha256"/);
  assert.match(html, /value="managed_process"/);
  assert.match(app, /files\/hash/);
  assert.match(app, /Create process goal/);
  assert.match(app, /baseline_execution_id/);
  assert.match(app, /\/services`/);
  assert.match(app, /\/recover`/);
  assert.match(app, /\/observe`/);
  assert.match(app, /\/monitor`/);
  assert.match(app, /Disable monitoring/);
  assert.match(app, /\/services\/\$\{encodeURIComponent\(service\.service_id\)\}\/actions/);
  assert.match(app, /Stop managed process/);
  assert.match(app, /timeout_ms: Number\(byId\('projectServiceTimeout'\)\.value\)/);
  assert.match(app, /PATCH\(`\/api\/v1\/goals\/\$\{encodeURIComponent\(state\.editingGoal\)\}`/);
  assert.match(app, /GET\(`\/api\/v1\/goals\/\$\{encodeURIComponent\(goalId\)\}\/events/);
  assert.match(app, /GET\(`\/api\/v1\/events\?project_id=/);
  assert.match(app, /case 'projects': return refreshProjects\(\)/);
  assert.match(app, /async function refreshProjectTasks\(\)/);
  assert.match(app, /\/task-runs/);
  assert.match(app, /\/verify/);
  assert.match(app, /View output/);
  assert.match(app, /Save task revision/);
  assert.match(app, /\/tasks\/\$\{encodeURIComponent\(task\.task_id\)\}\/revisions/);
  assert.match(app, /\/tasks\/\$\{encodeURIComponent\(task\.task_id\)\}\/enabled/);
  assert.match(app, /Request cancellation/);
  assert.match(app, /Execution record/);
  assert.match(app, /service_health/);
  assert.match(app, /Inspect workflow/);
  assert.match(app, /task\.revision/);
  assert.match(html, /Tasks run through ActionMesh policy and per-action approval/);
});

test('ParallelWorld apply is bound to the currently selected project', () => {
  const source = fs.readFileSync(path.join(__dirname, '../ui/app.js'), 'utf8');
  const apply = source.slice(source.indexOf('async function applyParallelPlan'));
  assert.match(apply, /project_id:\s*state\.selectedProject\s*\|\|\s*null/);
});

test('Project and goal records render as text, never executable markup', () => {
  assert.match(app, /name\.textContent = title/);
  assert.match(app, /detail\.textContent = subtitle/);
  assert.match(app, /byId\('projectStatus'\)\.textContent = projectStatusData\.verified/);
  assert.doesNotMatch(app, /project(?:Goal|Workspace)?[\s\S]{0,250}\.innerHTML\s*=/);
});

test('Registered task permission denial explains capability, risk, project, and approval boundary', () => {
  assert.match(app, /function formatProjectTaskRunResult\(result, task, projectId\)/);
  assert.match(app, /missing permission\\\(s\\\):/);
  assert.match(app, /Requested action device\.terminal\.execute · risk CRITICAL · project/);
  assert.match(app, /Shell configuration and the executable allowlist do not grant this permission/);
  assert.match(app, /authorize the required permission through Approvals/);
  assert.match(app, /ActionMesh may still request exact-action approval separately/);
  assert.match(app, /Review system\.shell permission/);
  assert.match(app, /byId\('consentScope'\)\.value = 'system\.shell'/);
  assert.match(app, /review\.addEventListener\('click'/);
});

test('startup hydrates persisted Projects and reports event IDs only after rendering history', () => {
  assert.match(app, /await hydrateProjectsWhenReady\(\);/);
  assert.match(app, /function hydrateProjectsWhenReady\(\)/);
  assert.match(app, /if \(state\.backendReady\) void hydrateProjectsWhenReady\(\)/);
  assert.match(app, /reportUiReadiness\?\.\('projects_loaded'/);
  assert.match(app, /reportUiReadiness\?\.\('goal_history_loaded'/);
  assert.match(app, /event_ids: \(response\.events \|\| \[\]\)\.map\(\(event\) => event\.event_id\)/);
});

test('Voice Commands persist active project and preview registered tasks before submission', () => {
  for (const id of ['voiceProjectSelect', 'voiceProjectContext', 'voiceProjectCommand']) {
    assert.match(html, new RegExp(`id="${id}"`));
  }
  assert.match(html, /Preview project task/);
  assert.ok(app.includes("POST(`/api/v1/projects/${encodeURIComponent(projectId)}/select`)"));
  assert.match(app, /POST\('\/voiceos\/project-command'/);
  assert.match(app, /Confirm &amp; submit to ActionMesh|Confirm & submit to ActionMesh/);
  assert.match(app, /\/voiceos\/project-workflows\/\$\{encodeURIComponent\(workflow\.workflow_id\)\}/);
  assert.match(app, /crypto\.randomUUID\(\)/);
  assert.match(app, /Selection scopes task resolution; it does not grant permissions/);
});
