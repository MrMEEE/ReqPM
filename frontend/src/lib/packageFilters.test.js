import { strict as assert } from 'node:assert';
import { test } from 'node:test';
import { hasVersionConflict, matchesPackageFilters } from './packageFilters.js';

const statuses = {
  failed: ['failed'],
  waiting_for_deps: ['waiting_for_deps', 'dep_build_pending'],
};
const conflict = {
  build_status: 'waiting_for_deps',
  dependency_blockers: [
    { package_id: 2, candidates: [{ reason: 'Version conflict' }] },
  ],
};

test('detects direct or transitive version conflict blockers', () => {
  assert.equal(hasVersionConflict(conflict), true);
  assert.equal(hasVersionConflict({ dependency_blockers: [{ candidates: [{ reason: 'Dependency is not built' }] }] }), false);
  assert.equal(hasVersionConflict({ dependency_blockers: [{ candidates: [] }] }), false);
  assert.equal(hasVersionConflict({}), false);
});

test('combines the version conflict filter with build status filters', () => {
  const failed = { build_status: 'failed' };
  const waiting = { build_status: 'dep_build_pending' };
  assert.equal(matchesPackageFilters(waiting, [], statuses), true);
  assert.equal(matchesPackageFilters(conflict, ['version_conflict'], statuses), true);
  assert.equal(matchesPackageFilters(waiting, ['version_conflict'], statuses), false);
  assert.equal(matchesPackageFilters(failed, ['version_conflict', 'failed'], statuses), true);
  assert.equal(matchesPackageFilters(waiting, ['waiting_for_deps'], statuses), true);
});
