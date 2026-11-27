'use strict';

const assert = require('node:assert/strict');
const test = require('node:test');
const { UiReadiness, safeIdList } = require('./ui_readiness');

test('UI readiness records actual boot, project and goal-history stages', () => {
  const readiness = new UiReadiness();
  assert.equal(readiness.mark('renderer_loaded'), true);
  assert.equal(readiness.mark('app_initialized'), true);
  assert.equal(readiness.mark('projects_loaded', {
    project_ids: ['a'.repeat(32), '../private'], selected_project_id: 'a'.repeat(32),
    goal_ids: ['b'.repeat(32)],
  }), true);
  assert.equal(readiness.mark('goal_history_loaded', {
    goal_id: 'b'.repeat(32), event_ids: [1, 2, '3', -1],
  }), true);
  assert.equal(readiness.mark('made_up_stage'), false);
  assert.deepEqual(readiness.snapshot().projects_loaded.project_ids, ['a'.repeat(32)]);
  assert.deepEqual(readiness.snapshot().goal_history_loaded.event_ids, [1, 2]);
});

test('readiness identifiers are validated and bounded', () => {
  assert.deepEqual(safeIdList(['c'.repeat(32), '', 'x'.repeat(65), null]), ['c'.repeat(32)]);
  assert.equal(safeIdList(Array.from({ length: 120 }, () => 'd'.repeat(32))).length, 100);
});
