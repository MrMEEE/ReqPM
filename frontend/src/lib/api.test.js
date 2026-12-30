import { strict as assert } from 'node:assert';
import { afterEach, beforeEach, test } from 'node:test';
import axios from 'axios';
import api, { authAPI } from './api.js';

const originalAdapter = axios.defaults.adapter;
const originalApiAdapter = api.defaults.adapter;
let storage;

const failure = (status, config) => new axios.AxiosError(
  `HTTP ${status}`, undefined, config, undefined, { status, config },
);

beforeEach(() => {
  storage = new Map([['access_token', 'old-access'], ['refresh_token', 'old-refresh']]);
  globalThis.localStorage = {
    getItem: key => storage.get(key) ?? null,
    setItem: (key, value) => storage.set(key, value),
    removeItem: key => storage.delete(key),
  };
  globalThis.window = { location: { href: '/' } };
});

afterEach(() => {
  axios.defaults.adapter = originalAdapter;
  api.defaults.adapter = originalApiAdapter;
  delete globalThis.localStorage;
  delete globalThis.window;
});

test('a service outage during profile retrieval preserves the session', async () => {
  api.defaults.adapter = config => Promise.reject(failure(503, config));
  await assert.rejects(authAPI.getCurrentUser(), error => error.response.status === 503);
  assert.equal(storage.get('access_token'), 'old-access');
  assert.equal(storage.get('refresh_token'), 'old-refresh');
  assert.equal(window.location.href, '/');
});

test('a temporary refresh failure preserves the session', async () => {
  api.defaults.adapter = config => Promise.reject(failure(401, config));
  axios.defaults.adapter = config => Promise.reject(failure(503, config));
  await assert.rejects(authAPI.getCurrentUser(), error => error.response.status === 503);
  assert.equal(storage.get('access_token'), 'old-access');
  assert.equal(storage.get('refresh_token'), 'old-refresh');
  assert.equal(window.location.href, '/');
});

test('invalid refresh credentials clear the session', async () => {
  api.defaults.adapter = config => Promise.reject(failure(401, config));
  axios.defaults.adapter = config => Promise.reject(failure(401, config));
  await assert.rejects(authAPI.getCurrentUser(), error => error.response.status === 401);
  assert.equal(storage.size, 0);
  assert.equal(window.location.href, '/login');
});

test('concurrent expired requests share a refresh and store the rotated token', async () => {
  let refreshes = 0;
  api.defaults.adapter = config => config.headers.Authorization === 'Bearer new-access'
    ? Promise.resolve({ status: 200, data: 'ok', config })
    : Promise.reject(failure(401, config));
  axios.defaults.adapter = async config => {
    refreshes += 1;
    await new Promise(resolve => setTimeout(resolve, 10));
    return { status: 200, data: { access: 'new-access', refresh: 'new-refresh' }, config };
  };
  const responses = await Promise.all([authAPI.getCurrentUser(), authAPI.getCurrentUser()]);
  assert.deepEqual(responses.map(response => response.data), ['ok', 'ok']);
  assert.equal(refreshes, 1);
  assert.equal(storage.get('access_token'), 'new-access');
  assert.equal(storage.get('refresh_token'), 'new-refresh');
});

test('failed login does not attempt to refresh an existing session', async () => {
  api.defaults.adapter = config => Promise.reject(failure(401, config));
  axios.defaults.adapter = () => { throw new Error('unexpected refresh'); };
  await assert.rejects(authAPI.login('user', 'wrong'), error => error.response.status === 401);
  assert.equal(storage.get('refresh_token'), 'old-refresh');
  assert.equal(window.location.href, '/');
});
