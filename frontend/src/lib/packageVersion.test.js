import { strict as assert } from 'node:assert';
import { test } from 'node:test';
import { getPackageDisplayVersion, sortPackages } from './packageVersion.js';

test('shows selected distribution version without changing the saved local version', () => {
  const pkg = {
    version: '24.1.0',
    distribution_selection: { provider: { version: '25.1' } },
  };
  assert.equal(getPackageDisplayVersion(pkg), '25.1');
  assert.equal(pkg.version, '24.1.0');
  assert.equal(getPackageDisplayVersion({ ...pkg, distribution_selection: {} }), '24.1.0');
  assert.equal(getPackageDisplayVersion({ ...pkg, distribution_selection: { provider: {} } }), null);
});

test('preserves local and Git version display', () => {
  assert.equal(getPackageDisplayVersion({ version: '1.2' }), '1.2');
  assert.equal(getPackageDisplayVersion({ version: '1.2', git_requirement: 'git+url', git_python_version: '2.0' }), '2.0');
  assert.equal(getPackageDisplayVersion({ version: '1.2', git_requirement: 'git+url' }), '1.2');
  assert.equal(getPackageDisplayVersion({}), null);
});

test('sorts by the displayed version for local, Git and distribution packages', () => {
  const packages = [
    { id: 1, version: '1.0', distribution_selection: { provider: { version: '3.0' } } },
    { id: 2, version: '2.0' },
    { id: 3, version: '4.0', git_requirement: 'git+url', git_python_version: '1.0' },
    { id: 4, version: '0.1', distribution_selection: { provider: {} } },
  ];
  assert.deepEqual(sortPackages(packages, { key: 'version', dir: 'asc' }).map((pkg) => pkg.id), [3, 2, 1, 4]);
  assert.deepEqual(sortPackages(packages, { key: 'version', dir: 'desc' }).map((pkg) => pkg.id), [1, 2, 3, 4]);
  assert.deepEqual(packages.map((pkg) => pkg.id), [1, 2, 3, 4]);
});
