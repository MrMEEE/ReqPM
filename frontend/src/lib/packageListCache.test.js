import { strict as assert } from 'node:assert';
import { test } from 'node:test';
import { QueryClient } from '@tanstack/react-query';
import { createPackageRefresher, updatePackageList, updatePackageLists } from './packageListCache.js';

test('patches cached rows across filtered pages and project lists without changing membership or counts', () => {
  const client = new QueryClient();
  const pkg = { id: 1, name: 'one', version: '2', build_status: 'pending' };
  const other = { id: 2, name: 'two', build_status: 'building' };
  const page = { results: [pkg, other], count: 8 };
  client.setQueryData(['packages', 1, ''], page);
  client.setQueryData(['packages', 1, 'one'], { results: [pkg], count: 1 });
  client.setQueriesData({ queryKey: ['packages'] }, old => updatePackageList(old, { id: 1, build_status: 'completed' }));
  const result = client.getQueryData(['packages', 1, '']);
  assert.equal(result.results[0].build_status, 'completed');
  assert.equal(result.results[0].version, '2');
  assert.equal(result.count, 8);
  assert.equal(result.results[1], other);
  assert.equal(client.getQueryData(['packages', 1, 'one']).results[0].build_status, 'completed');
  const project = updatePackageList({ packages: [pkg], direct_dependencies: [pkg], transitive_dependencies: [other] }, { id: 1, build_status: 'failed' });
  assert.equal(project.packages[0].build_status, 'failed');
  assert.equal(project.direct_dependencies[0].build_status, 'failed');
  assert.equal(updatePackageList(undefined, pkg), undefined);
  assert.deepEqual(updatePackageList(page, { id: 3, name: 'new' }), page);
  client.clear();
});

test('updates dependency blockers when a build completes, but preserves version conflicts', () => {
  const waiting = {
    id: 2,
    dependency_blockers: [
      { candidates: [{ id: 1, reason: 'Dependency is not built', build_status: 'building' }] },
      { candidates: [{ id: 1, reason: 'Version conflict', build_status: 'building' }] },
    ],
  };
  const result = updatePackageList({ results: [waiting] }, { id: 1, build_status: 'completed' });
  assert.equal(result.results[0].dependency_blockers.length, 1);
  assert.equal(result.results[0].dependency_blockers[0].candidates[0].reason, 'Version conflict');
  assert.equal(result.results[0].dependency_blockers[0].candidates[0].build_status, 'completed');
  const unverified = updatePackageList({ results: [waiting] }, { id: 1, build_status: 'not_required', distribution_usable: false });
  assert.equal(unverified.results[0].dependency_blockers.length, 2);
});

test('invalidates update-filtered pages when a distribution update changes membership', () => {
  const client = new QueryClient();
  const filtered = ['packages', 1, '', true];
  const unfiltered = ['packages', 1, '', false];
  client.setQueryData(filtered, { results: [{ id: 1, distribution_update_available: true }], count: 1 });
  client.setQueryData(unfiltered, { results: [{ id: 1, distribution_update_available: true }], count: 1 });
  updatePackageLists(client, { id: 1, distribution_update_available: false, distribution_selection: { provider: { version: '2' } } });
  assert.equal(client.getQueryState(filtered).isInvalidated, true);
  assert.equal(client.getQueryState(unfiltered).isInvalidated, false);
  assert.equal(client.getQueryData(unfiltered).results[0].distribution_selection.provider.version, '2');
  client.clear();
  client.setQueryData(filtered, { results: [], count: 0 });
  updatePackageLists(client, { id: 2, distribution_update_available: true });
  assert.equal(client.getQueryState(filtered).isInvalidated, true);
  client.clear();
});

test('coalesces a burst of package messages into one refetch of package views', (t) => {
  t.mock.timers.enable({ apis: ['setTimeout'] });
  const client = new QueryClient();
  const keys = [['packages', 1], ['project-packages', '3'], ['package', '7'], ['releases']];
  keys.forEach(key => client.setQueryData(key, {}));
  const invalidate = t.mock.method(client, 'invalidateQueries');
  const refresher = createPackageRefresher(client, 2000);
  refresher.schedule();
  t.mock.timers.tick(1500);
  refresher.schedule();
  t.mock.timers.tick(500);
  assert.equal(invalidate.mock.callCount(), 1);
  assert.deepEqual(keys.map(key => client.getQueryState(key).isInvalidated), [true, true, true, false]);
  refresher.schedule();
  refresher.cancel();
  t.mock.timers.tick(5000);
  assert.equal(invalidate.mock.callCount(), 1);
  client.clear();
});
