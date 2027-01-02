import axios from 'axios';

const API_BASE_URL = import.meta.env?.VITE_API_URL || 'http://localhost:8000/api';

// Create axios instance
const api = axios.create({
  baseURL: API_BASE_URL,
  headers: {
    'Content-Type': 'application/json',
  },
});

// Request interceptor to add auth token
api.interceptors.request.use(
  (config) => {
    const token = localStorage.getItem('access_token');
    if (token) {
      config.headers.Authorization = `Bearer ${token}`;
    }
    return config;
  },
  (error) => Promise.reject(error)
);

let refreshPromise = null;

const refreshAccessToken = () => {
  if (!refreshPromise) {
    const refresh = localStorage.getItem('refresh_token');
    refreshPromise = (async () => {
      if (!refresh) {
        authAPI.logout();
        window.location.href = '/login';
        throw new Error('No refresh token available');
      }
      try {
        const response = await axios.post(`${API_BASE_URL}/token/refresh/`, { refresh });
        if (localStorage.getItem('refresh_token') !== refresh) {
          throw new Error('Session changed while refreshing');
        }
        const { access, refresh: rotatedRefresh } = response.data;
        localStorage.setItem('access_token', access);
        if (rotatedRefresh) localStorage.setItem('refresh_token', rotatedRefresh);
        return access;
      } catch (error) {
        if (error.response?.status === 401 && localStorage.getItem('refresh_token') === refresh) {
          authAPI.logout();
          window.location.href = '/login';
        }
        throw error;
      }
    })().finally(() => { refreshPromise = null; });
  }
  return refreshPromise;
};

// Response interceptor to handle token refresh
api.interceptors.response.use(
  (response) => response,
  async (error) => {
    const originalRequest = error.config;

    if (error.response?.status === 401 && originalRequest && !originalRequest._retry &&
        !/^\/?(?:token(?:\/refresh)?|register)\/?$/.test(originalRequest.url)) {
      originalRequest._retry = true;

      try {
        const currentToken = localStorage.getItem('access_token');
        const access = currentToken && originalRequest.headers.Authorization !== `Bearer ${currentToken}`
          ? currentToken
          : await refreshAccessToken();
        originalRequest.headers.Authorization = `Bearer ${access}`;
        return api(originalRequest);
      } catch (refreshError) {
        return Promise.reject(refreshError);
      }
    }

    return Promise.reject(error);
  }
);

// Auth API
export const authAPI = {
  login: (username, password) =>
    api.post('/token/', { username, password }),

  register: (data) =>
    api.post('/register/', data),

  getCurrentUser: () =>
    api.get('/users/me/'),

  logout: () => {
    localStorage.removeItem('access_token');
    localStorage.removeItem('refresh_token');
  },
};

// Projects API
export const projectsAPI = {
  list: (params) => api.get('/projects/', { params }),
  get: (id) => api.get(`/projects/${id}/`),
  create: (data) => api.post('/projects/', data),
  update: (id, data) => api.patch(`/projects/${id}/`, data),
  delete: (id) => api.delete(`/projects/${id}/`),
  sync: (id) => api.post(`/projects/${id}/sync/`),
  startSourceReview: (id) => api.post(`/projects/${id}/source-review/`),
  sourceReview: (id, reviewId) => api.get(`/projects/${id}/source-review/${reviewId}/`),
  applySourceReview: (id, reviewId, decisions, providers) =>
    api.post(`/projects/${id}/source-review/${reviewId}/apply/`, { decisions, providers }),
  analyze: (id) => api.post(`/projects/${id}/analyze/`),
  resolveDependencies: (id) => api.post(`/projects/${id}/resolve_dependencies/`),
  generateSpecs: (id) => api.post(`/projects/${id}/generate_specs/`),
  regenerateFailedSpecs: (id) => api.post(`/projects/${id}/regenerate-failed-specs/`),
  checkUpdates: (id) => api.post(`/projects/${id}/check_updates/`),
  branches: (id) => api.get(`/projects/${id}/branches/`),
  collaborators: (id, data) => api.post(`/projects/${id}/collaborators/`, data),
  fetchBranches: (repository_url, credential) => api.post('/projects/fetch_branches/', { repository_url, credential }),
  fetchRequirementsFiles: (repository_url, branch, credential) => api.post('/projects/fetch_requirements_files/', { repository_url, branch, credential }),
  logs: (id, since) => api.get(`/projects/${id}/logs/`, { params: since ? { since } : {} }),
  packages: (id, page = 1, pageSize = 10) => api.get(`/projects/${id}/packages/`, { params: { page, page_size: pageSize } }),
  dependencyCycles: (id) => api.get(`/projects/${id}/dependency-cycles/`),
  unusedDependencies: (id) => api.get(`/projects/${id}/unused-dependencies/`),
  refreshDistributionAvailability: (id) => api.post(`/projects/${id}/refresh-distribution-availability/`),
  distributionRefreshStatus: (id) => api.get(`/projects/${id}/refresh-distribution-availability/`),
  useDistributionPackages: (id, packageIds, cancelBuildIds = []) => api.post(`/projects/${id}/use-distribution-packages/`, {
    package_ids: packageIds, confirm: true, cancel_build_ids: cancelBuildIds,
  }),
  scanUnusedDependencies: (id) => api.post(`/projects/${id}/unused-dependencies/`),
  reviewUnusedDependencies: (id, data) => api.post(`/projects/${id}/review-unused-dependencies/`, data),
  applyDependencyCycleFix: (id, data) => api.post(`/projects/${id}/apply-dependency-cycle-fix/`, data),
  fetchAllSources: (id) => api.post(`/projects/${id}/fetch-all-sources/`),
  buildAllPackages: (id, buildTarget = 'auto') => api.post(`/projects/${id}/build-all-packages/`, { build_target: buildTarget }),
};

// Packages API
export const packagesAPI = {
  list: (params) => api.get('/packages/', { params }),
  get: (id) => api.get(`/packages/${id}/`),
  update: (id, data) => api.patch(`/packages/${id}/`, data),
  delete: (id) => api.delete(`/packages/${id}/`),
  generateSpec: (id, data) => api.post(`/packages/${id}/generate_spec/`, data),
  updateMetadata: (id) => api.post(`/packages/${id}/update_metadata/`),
  fetchSource: (id) => api.post(`/packages/${id}/fetch_source/`),
  dependencies: (id) => api.get(`/packages/${id}/dependencies/`),
  builds: (id) => api.get(`/packages/${id}/builds/`),
  specFiles: (id, data) =>
    data ? api.post(`/packages/${id}/spec_files/`, data) : api.get(`/packages/${id}/spec_files/`),
  feedbackSpecRevisionAI: (id, revisionId, feedback, note = '') =>
    api.post(`/packages/${id}/spec_files/${revisionId}/ai_feedback/`, { feedback, note }),
  teachSpecRevisionAI: (id, revisionId, note = '') =>
    api.post(`/packages/${id}/spec_files/${revisionId}/teach_ai/`, { note }),
  latestSpec: (id) => api.get(`/packages/${id}/spec_files/latest/`),
  aiAttempts: (id, params) => api.get(`/packages/${id}/ai_attempts/`, { params }),
  replyToAiAttempt: (id, attemptId, message, rebuild = true) =>
    api.post(`/packages/${id}/ai_attempts/${attemptId}/reply/`, { message, rebuild }),
  logs: (id, params) => api.get(`/packages/${id}/logs/`, { params }),
  extras: (id) => api.get(`/packages/${id}/extras/`),
  syncExtras: (id) => api.post(`/packages/${id}/sync_extras/`),
  updateExtra: (id, extraId, data) => api.patch(`/packages/${id}/extras/${extraId}/`, data),
  getVersions: (id) => api.get(`/packages/${id}/versions/`),
  changeVersion: (id, version) => api.patch(`/packages/${id}/change-version/`, { version }),
  setAutofix: (id, enabled) => api.patch(`/packages/${id}/set-autofix/`, { enabled }),
  changeBuildSystem: (id, buildSystem) => api.patch(`/packages/${id}/change-build-system/`, { build_system: buildSystem }),
  convertDistribution: (id, data) => api.post(`/packages/${id}/convert-distribution/`, data),
  buildPackage: (id, buildTarget = 'auto') => api.post(`/packages/${id}/build_package/`, { build_target: buildTarget }),
  rebuildPackage: (id, buildTarget = 'auto') => api.post(`/packages/${id}/rebuild_package/`, { build_target: buildTarget }),
  fixAndRebuild: (id, buildTarget = 'auto') => api.post(`/packages/${id}/fix_and_rebuild/`, { build_target: buildTarget }),
  ignoreVersionRequirement: (id, dependency) =>
    api.post(`/packages/${id}/ignore-version-requirement/`, { dependency }),
  restoreVersionRequirement: (id, dependency) =>
    api.delete(`/packages/${id}/ignore-version-requirement/`, { data: { dependency } }),
  cancelBuild: (id) => api.post(`/packages/${id}/cancel_build/`),
  buildStatus: (id) => api.get(`/packages/${id}/build_status/`),
  downloadRpm: async (id) => {
    const response = await api.get(`/packages/${id}/download-rpm/`, { responseType: 'blob' });
    return response;
  },
  downloadSrpm: async (id) => {
    const response = await api.get(`/packages/${id}/download-srpm/`, { responseType: 'blob' });
    return response;
  },
};

// Package Builds API (individual builds of packages)
export const packageBuildsAPI = {
  get: (id) => api.get(`/builds/${id}/`),
  downloadRpm: async (id) => {
    const response = await api.get(`/builds/${id}/download-rpm/`, { responseType: 'blob' });
    return response;
  },
  downloadSrpm: async (id) => {
    const response = await api.get(`/builds/${id}/download-srpm/`, { responseType: 'blob' });
    return response;
  },
};

// Build Jobs API
export const buildsAPI = {
  list: (params) => api.get('/build-jobs/', { params }),
  get: (id) => api.get(`/build-jobs/${id}/`),
  create: (data) => api.post('/build-jobs/', data),
  delete: (id) => api.delete(`/build-jobs/${id}/`),
  cancel: (id) => api.post(`/build-jobs/${id}/cancel/`),
  retry: (id, failedOnly = false) => api.post(`/build-jobs/${id}/retry/${failedOnly ? '?failed_only=true' : ''}`),
  publish: (id, data) => api.post(`/build-jobs/${id}/publish/`, data),
  queue: (id) => api.get(`/build-jobs/${id}/queue/`),
  retryQueueItem: (queueItemId) => api.post(`/build-queue/${queueItemId}/retry/`),
  fetchAllSources: (id) => api.post(`/build-jobs/${id}/fetch_all_sources/`),
  availableTargets: () => api.get('/available-targets/'),
};

// Repositories API
export const repositoriesAPI = {
  overview: () => api.get('/repositories/overview/'),
  list: (params) => api.get('/repositories/', { params }),
  get: (id) => api.get(`/repositories/${id}/`),
  create: (data) => api.post('/repositories/', data),
  update: (id, data) => api.patch(`/repositories/${id}/`, data),
  delete: (id) => api.delete(`/repositories/${id}/`),
  packages: (id) => api.get(`/repositories/${id}/packages/`),
  addPackage: (id, data) => api.post(`/repositories/${id}/add_package/`, data),
  removePackage: (id, data) => api.post(`/repositories/${id}/remove_package/`, data),
  updateMetadata: (id) => api.post(`/repositories/${id}/update_metadata/`),
  sign: (id, data) => api.post(`/repositories/${id}/sign/`, data),
  repoFile: (id) => api.get(`/repositories/${id}/repo_file/`),
};

export const credentialsAPI = {
  list: () => api.get('/credentials/'),
  create: (data) => api.post('/credentials/', data),
  delete: (id) => api.delete(`/credentials/${id}/`),
};

export const releasesAPI = {
  specPackages: (id, changes) => changes
    ? api.post(`/releases/${id}/spec_packages/`, changes)
    : api.get(`/releases/${id}/spec_packages/`),
  list: (params) => api.get('/releases/', { params }),
  templates: (data) => api.post('/releases/templates/', data),
  get: (id) => api.get(`/releases/${id}/`),
  create: (data) => api.post('/releases/', data),
  update: (id, data) => api.patch(`/releases/${id}/`, data),
  delete: (id) => api.delete(`/releases/${id}/`),
  build: (id, data = {}) => api.post(`/releases/${id}/build/`, data),
  updateSpec: (id, data = {}) => api.post(`/releases/${id}/update_spec/`, data),
  newVersion: (id, data) => api.post(`/releases/${id}/new_version/`, data),
  builds: (id) => api.get(`/releases/${id}/builds/`),
  test: (id) => api.post(`/releases/${id}/test/`),
  stopTest: (id) => api.post(`/releases/${id}/stop_test/`),
  repoFile: (id) => api.get(`/releases/${id}/repo_file/`, { responseType: 'text' }),
};

// Tasks API
export const tasksAPI = {
  list: (params) => api.get('/tasks/', { params }),
  get: (id) => api.get(`/tasks/${id}/`),
};

// Settings API
export const settingsAPI = {
  get: () => api.get('/settings/'),
  update: (id, data) => api.patch(`/settings/${id}/`, data),
  buildStatus: () => api.get('/settings/build_status/'),
  cleanupStatus: () => api.get('/settings/cleanup_status/'),
  runCleanupNow: () => api.post('/settings/run_cleanup_now/'),
  reloadWorkers: () => api.post('/settings/reload_workers/'),
  aiStatus: () => api.get('/settings/ai_status/'),
  aiFixerPackages: () => api.get('/settings/ai_fixer_packages/'),
  aiLearningStats: () => api.get('/settings/ai_learning_stats/'),
  aiUnlearnRevision: (revision_id) => api.post('/settings/ai_unlearn_revision/', { revision_id }),
  aiKnowledgeExport: (includeUnverified = false) =>
    api.get('/settings/ai_knowledge_export/', {
      params: includeUnverified ? { include_unverified: 1 } : {},
      responseType: 'blob',
    }),
  aiKnowledgeImport: (file) => {
    const form = new FormData();
    form.append('file', file);
    return api.post('/settings/ai_knowledge_import/', form, {
      headers: { 'Content-Type': 'multipart/form-data' },
    });
  },
  aiDownloadModel: (model) => api.post('/settings/ai_download_model/', { model }),
  aiTest: () => api.post('/settings/ai_test/'),
};

// Builder machines API (administrators only)
export const buildersAPI = {
  connected: () => api.get('/builders/connected/'),
  list: () => api.get('/builders/'),
  info: () => api.get('/builders/info/'),
  create: (name) => api.post('/builders/', { name }),
  update: (id, data) => api.patch(`/builders/${id}/`, data),
  delete: (id) => api.delete(`/builders/${id}/`),
};

export default api;
