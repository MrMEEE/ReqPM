import { strict as assert } from 'node:assert';
import { test } from 'node:test';
import { QueryClient } from '@tanstack/react-query';
import { updatePackageList } from './packageListCache.js';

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
