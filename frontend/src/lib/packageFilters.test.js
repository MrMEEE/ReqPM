import { strict as assert } from 'node:assert';
import { test } from 'node:test';
import { hasCompatibleDistributionCandidate, hasDistributionUpdate, hasIncompatibleDistributionCandidate, hasNewerDistribution, hasVersionConflict, matchesPackageFilters } from './packageFilters.js';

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

test('filters packages with a newer distribution version', () => {
  assert.equal(hasNewerDistribution({ distribution_newer: true }), true);
  assert.equal(matchesPackageFilters({ distribution_newer: true }, ['distribution_newer'], statuses), true);
  assert.equal(hasNewerDistribution({ distribution_newer: null }), false);
  assert.equal(matchesPackageFilters({ distribution_newer: false }, ['distribution_newer'], statuses), false);
});

test('distribution update filter requires a selected RPM with an available update', () => {
  const pkg = { distribution_selection: { provider: { evr: '1-1' } }, distribution_update_available: true };
  assert.equal(hasDistributionUpdate(pkg), true);
  assert.equal(matchesPackageFilters(pkg, ['distribution_updated'], statuses), true);
  assert.equal(hasDistributionUpdate({ ...pkg, distribution_update_available: false }), false);
  assert.equal(hasDistributionUpdate({ distribution_update_available: true }), false);
});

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

test('finds fresh compatible providers for local packages only', () => {
  const candidate = {
    build_status: 'completed',
    distribution_stale: false,
    distribution_providers: [{ compatible: false }, { compatible: true }],
  };
  assert.equal(hasCompatibleDistributionCandidate(candidate), true);
  assert.equal(hasCompatibleDistributionCandidate({ ...candidate, distribution_stale: true }), false);
  assert.equal(hasCompatibleDistributionCandidate({ ...candidate, distribution_selection: { provider: {} } }), false);
  assert.equal(hasCompatibleDistributionCandidate({ distribution_providers: [{ compatible: false, can_force_version: true }] }), false);
  assert.equal(hasCompatibleDistributionCandidate({ distribution_providers: [{ compatible: null }] }), false);
  assert.equal(hasCompatibleDistributionCandidate({}), false);
  assert.equal(matchesPackageFilters(candidate, ['distribution_candidate'], statuses), true);
  assert.equal(matchesPackageFilters({ build_status: 'failed' }, ['distribution_candidate', 'failed'], statuses), true);
  assert.equal(matchesPackageFilters({ ...candidate, distribution_stale: true }, ['distribution_candidate'], statuses), false);
});

test('distribution incompatible excludes stale, absent, unknown, selected and compatible providers', () => {
  const pkg = { distribution_stale: false, distribution_providers: [{ compatible: false }] };
  assert.equal(hasIncompatibleDistributionCandidate(pkg), true);
  for (const other of [
    {}, { ...pkg, distribution_stale: true },
    { ...pkg, distribution_providers: [] },
    { ...pkg, distribution_providers: [{ compatible: null }] },
    { ...pkg, distribution_providers: [{ compatible: false }, { compatible: true }] },
    { ...pkg, distribution_selection: { provider: {} } },
  ]) assert.equal(hasIncompatibleDistributionCandidate(other), false);
  assert.equal(matchesPackageFilters(pkg, ['distribution_incompatible'], statuses), true);
  assert.equal(matchesPackageFilters({ build_status: 'failed' }, ['distribution_incompatible', 'failed'], statuses), true);
});
