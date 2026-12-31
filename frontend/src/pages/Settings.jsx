import { useState, useEffect } from 'react';
import { useAuth } from '../contexts/AuthContext';
import { Settings as SettingsIcon, Save, AlertCircle, CheckCircle, Activity, Bot, Download, Zap, RotateCw } from 'lucide-react';
import { settingsAPI } from '../lib/api';
import BuildMachines from '../components/BuildMachines';

export default function Settings() {
  const { user } = useAuth();
  const [settings, setSettings] = useState(null);
  const [buildStatus, setBuildStatus] = useState(null);
  const [cleanupStatus, setCleanupStatus] = useState(null);
  const [aiStatus, setAiStatus] = useState(null);
  const [cleanupRunning, setCleanupRunning] = useState(false);
  const [workersReloading, setWorkersReloading] = useState(false);
  const [aiTesting, setAiTesting] = useState(false);
  const [aiTestResult, setAiTestResult] = useState(null);
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [message, setMessage] = useState(null);
  const [error, setError] = useState(null);

  const isAdmin = user?.is_staff || user?.is_superuser;

  useEffect(() => {
    loadSettings();
    loadBuildStatus();
    loadCleanupStatus();
    loadAiStatus();
    
    // Refresh build status and cleanup status.
    const buildInterval = setInterval(loadBuildStatus, 5000);
    const cleanupInterval = setInterval(loadCleanupStatus, 15000);
    return () => {
      clearInterval(buildInterval);
      clearInterval(cleanupInterval);
    };
  }, []);

  // Poll AI status more frequently while a download is in progress
  useEffect(() => {
    const downloading = aiStatus?.models?.some(
      (m) => m.download?.state === 'downloading'
    );
    if (!downloading) return;
    const interval = setInterval(loadAiStatus, 2000);
    return () => clearInterval(interval);
  }, [aiStatus]);

  const loadSettings = async () => {
    try {
      const response = await settingsAPI.get();
      setSettings(response.data.results?.[0] || response.data);
      setLoading(false);
    } catch (err) {
      setError('Failed to load settings');
      setLoading(false);
    }
  };

  const loadBuildStatus = async () => {
    try {
      const response = await settingsAPI.buildStatus();
      setBuildStatus(response.data);
    } catch (err) {
      console.error('Failed to load build status:', err);
    }
  };

  const loadAiStatus = async () => {
    try {
      const response = await settingsAPI.aiStatus();
      setAiStatus(response.data);
    } catch (err) {
      console.error('Failed to load AI status:', err);
    }
  };

  const loadCleanupStatus = async () => {
    try {
      const response = await settingsAPI.cleanupStatus();
      setCleanupStatus(response.data);
    } catch (err) {
      console.error('Failed to load cleanup status:', err);
    }
  };

  const formatBytes = (value) => {
    if (value === null || value === undefined || Number.isNaN(value)) {
      return 'N/A';
    }
    const units = ['B', 'KB', 'MB', 'GB', 'TB'];
    let size = Number(value);
    let unit = 0;
    while (size >= 1024 && unit < units.length - 1) {
      size /= 1024;
      unit += 1;
    }
    return `${size.toFixed(size >= 10 || unit === 0 ? 0 : 1)} ${units[unit]}`;
  };

  const handleDownloadModel = async (modelKey) => {
    try {
      await settingsAPI.aiDownloadModel(modelKey);
      await loadAiStatus();
    } catch (err) {
      setError(err.response?.data?.detail || 'Failed to start download');
    }
  };

  const handleAiTest = async () => {
    setAiTesting(true);
    setAiTestResult(null);
    try {
      const response = await settingsAPI.aiTest();
      setAiTestResult(response.data);
    } catch (err) {
      setAiTestResult({ ok: false, detail: err.response?.data?.detail || 'Test failed' });
    } finally {
      setAiTesting(false);
    }
  };

  const handleRunCleanupNow = async () => {
    if (!isAdmin) {
      setError('Only administrators can run cleanup tasks');
      return;
    }

    setCleanupRunning(true);
    setError(null);
    try {
      const response = await settingsAPI.runCleanupNow();
      const retention = response.data?.retention_days;
      setMessage(`Cleanup queued (retention: ${retention} days)`);
      await loadCleanupStatus();
      setTimeout(loadCleanupStatus, 4000);
      setTimeout(loadCleanupStatus, 10000);
      setTimeout(() => setMessage(null), 4000);
    } catch (err) {
      setError(err.response?.data?.detail || 'Failed to queue cleanup tasks');
    } finally {
      setCleanupRunning(false);
    }
  };

  const handleReloadWorkers = async () => {
    if (!isAdmin) {
      setError('Only administrators can reload workers');
      return;
    }

    setWorkersReloading(true);
    setError(null);
    setMessage(null);
    try {
      await settingsAPI.reloadWorkers();
      setMessage('Celery workers reloaded with the current concurrency setting');
      await loadBuildStatus();
      setTimeout(loadBuildStatus, 4000);
      setTimeout(() => setMessage(null), 4000);
    } catch (err) {
      setError(err.response?.data?.detail || 'Failed to reload workers');
    } finally {
      setWorkersReloading(false);
    }
  };

  const handleChange = (field, value) => {
    setSettings({ ...settings, [field]: value });
  };

  const handleSave = async () => {
    if (!isAdmin) {
      setError('Only administrators can modify settings');
      return;
    }

    setSaving(true);
    setError(null);
    setMessage(null);

    try {
      const response = await settingsAPI.update(1, settings);
      setSettings(response.data);
      setMessage('Settings saved successfully');
      setTimeout(() => setMessage(null), 3000);
    } catch (err) {
      setError(err.response?.data?.detail || 'Failed to save settings');
    } finally {
      setSaving(false);
    }
  };

  if (loading) {
    return (
      <div className="flex items-center justify-center h-64">
        <div className="text-gray-400">Loading settings...</div>
      </div>
    );
  }

  if (!settings) {
    return (
      <div className="flex items-center justify-center h-64">
        <div className="text-red-400">Failed to load settings</div>
      </div>
    );
  }

  return (
    <div className="space-y-6">
      {/* Header */}
      <div className="flex items-center justify-between">
        <div className="flex items-center space-x-3">
          <SettingsIcon className="text-blue-500" size={32} />
          <div>
            <h1 className="text-3xl font-bold text-white">System Settings</h1>
            <p className="text-gray-400 mt-1">Configure system-wide options</p>
          </div>
        </div>
      </div>

      {/* Messages */}
      {message && (
        <div className="bg-green-900/50 border border-green-500 rounded-lg p-4 flex items-center space-x-2">
          <CheckCircle className="text-green-500" size={20} />
          <span className="text-green-200">{message}</span>
        </div>
      )}

      {error && (
        <div className="bg-red-900/50 border border-red-500 rounded-lg p-4 flex items-center space-x-2">
          <AlertCircle className="text-red-500" size={20} />
          <span className="text-red-200">{error}</span>
        </div>
      )}

      {!isAdmin && (
        <div className="bg-yellow-900/50 border border-yellow-500 rounded-lg p-4 flex items-center space-x-2">
          <AlertCircle className="text-yellow-500" size={20} />
          <span className="text-yellow-200">You can view settings but only administrators can modify them.</span>
        </div>
      )}

      {/* Build Status Card */}
      {buildStatus && (
        <div className="bg-gray-800 rounded-lg shadow-lg p-6 border border-gray-700">
          <div className="flex items-center justify-between gap-3 mb-4">
            <div className="flex items-center space-x-2">
              <Activity className="text-blue-500" size={24} />
              <h2 className="text-xl font-semibold text-white">Build Activity</h2>
            </div>
            {isAdmin && (
              <button
                onClick={handleReloadWorkers}
                disabled={workersReloading}
                className="flex items-center space-x-2 px-4 py-2 bg-violet-700 hover:bg-violet-600 text-white rounded-lg transition-colors disabled:opacity-50 disabled:cursor-not-allowed"
              >
                <RotateCw size={16} className={workersReloading ? 'animate-spin' : ''} />
                <span>{workersReloading ? 'Reloading...' : 'Reload Workers'}</span>
              </button>
            )}
          </div>
          
          <div className="grid grid-cols-1 md:grid-cols-4 gap-4">
            <div className="bg-gray-900/50 rounded-lg p-4">
              <div className="text-gray-400 text-sm mb-1">Active Builds</div>
              <div className="text-3xl font-bold text-blue-500">{buildStatus.active_count}</div>
            </div>
            <div className="bg-gray-900/50 rounded-lg p-4">
              <div className="text-gray-400 text-sm mb-1">Max Concurrent</div>
              <div className="text-3xl font-bold text-white">{buildStatus.max_concurrent}</div>
            </div>
            <div className="bg-gray-900/50 rounded-lg p-4">
              <div className="text-gray-400 text-sm mb-1">Worker Processes</div>
              <div className="text-3xl font-bold text-violet-400">{buildStatus.worker_concurrency ?? settings.celery_worker_concurrency}</div>
            </div>
            <div className="bg-gray-900/50 rounded-lg p-4">
              <div className="text-gray-400 text-sm mb-1">Available Slots</div>
              <div className="text-3xl font-bold text-green-500">{buildStatus.available_slots}</div>
            </div>
          </div>

          {buildStatus.active_build_ids && buildStatus.active_build_ids.length > 0 && (
            <div className="mt-4">
              <div className="text-sm text-gray-400 mb-2">Currently Building:</div>
              <div className="flex flex-wrap gap-2">
                {buildStatus.active_build_ids.map((buildId) => (
                  <span
                    key={buildId}
                    className="px-3 py-1 bg-blue-900/50 text-blue-300 rounded-full text-sm"
                  >
                    {buildId}
                  </span>
                ))}
              </div>
            </div>
          )}
        </div>
      )}

      {/* Cleanup Status Card */}
      {cleanupStatus && (
        <div className="bg-gray-800 rounded-lg shadow-lg p-6 border border-gray-700">
          <div className="flex items-center justify-between mb-4">
            <div className="flex items-center space-x-2">
              <Activity className="text-emerald-500" size={24} />
              <h2 className="text-xl font-semibold text-white">Cleanup Activity</h2>
            </div>
            {isAdmin && (
              <button
                onClick={handleRunCleanupNow}
                disabled={cleanupRunning}
                className="flex items-center space-x-2 px-4 py-2 bg-emerald-700 hover:bg-emerald-600 text-white rounded-lg transition-colors disabled:opacity-50 disabled:cursor-not-allowed"
              >
                <RotateCw size={16} className={cleanupRunning ? 'animate-spin' : ''} />
                <span>{cleanupRunning ? 'Queuing...' : 'Run Cleanup Now'}</span>
              </button>
            )}
          </div>

          <div className="grid grid-cols-1 md:grid-cols-3 gap-4 mb-4">
            <div className="bg-gray-900/50 rounded-lg p-4">
              <div className="text-gray-400 text-sm mb-1">Mock Root</div>
              <div className="text-2xl font-bold text-emerald-400">
                {formatBytes(cleanupStatus.footprint?.mock_root_bytes)}
              </div>
            </div>
            <div className="bg-gray-900/50 rounded-lg p-4">
              <div className="text-gray-400 text-sm mb-1">Package Builds</div>
              <div className="text-2xl font-bold text-blue-400">
                {formatBytes(cleanupStatus.footprint?.package_builds_bytes)}
              </div>
            </div>
            <div className="bg-gray-900/50 rounded-lg p-4">
              <div className="text-gray-400 text-sm mb-1">Build Artifacts</div>
              <div className="text-2xl font-bold text-white">
                {formatBytes(cleanupStatus.footprint?.build_dir_bytes)}
              </div>
            </div>
          </div>

          <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
            <div className="bg-gray-900/40 rounded-lg p-4 border border-gray-700">
              <div className="text-sm text-gray-300 mb-2">Hourly Mock Janitor</div>
              <div className="text-sm text-gray-400 space-y-1">
                <div>Scrubbed: <span className="text-emerald-300">{cleanupStatus.cleanup?.cleanup_mock_roots_task?.scrubbed_mock_roots ?? 0}</span></div>
                <div>Failed: <span className="text-red-300">{cleanupStatus.cleanup?.cleanup_mock_roots_task?.failed_mock_scrubs ?? 0}</span></div>
                <div>Eligible: <span className="text-blue-300">{cleanupStatus.cleanup?.cleanup_mock_roots_task?.eligible_unique_roots ?? 0}</span></div>
                <div>Last run: <span className="text-gray-200">{cleanupStatus.cleanup?.cleanup_mock_roots_task?.recorded_at ? new Date(cleanupStatus.cleanup.cleanup_mock_roots_task.recorded_at).toLocaleString() : 'N/A'}</span></div>
              </div>
            </div>

            <div className="bg-gray-900/40 rounded-lg p-4 border border-gray-700">
              <div className="text-sm text-gray-300 mb-2">Daily Full Cleanup</div>
              <div className="text-sm text-gray-400 space-y-1">
                <div>Build dirs removed: <span className="text-emerald-300">{cleanupStatus.cleanup?.cleanup_old_builds_task?.deleted_package_build_dirs ?? 0}</span></div>
                <div>Job dirs removed: <span className="text-emerald-300">{cleanupStatus.cleanup?.cleanup_old_builds_task?.deleted_build_job_dirs ?? 0}</span></div>
                <div>Mock scrubbed: <span className="text-blue-300">{cleanupStatus.cleanup?.cleanup_old_builds_task?.scrubbed_mock_roots ?? 0}</span></div>
                <div>Last run: <span className="text-gray-200">{cleanupStatus.cleanup?.cleanup_old_builds_task?.recorded_at ? new Date(cleanupStatus.cleanup.cleanup_old_builds_task.recorded_at).toLocaleString() : 'N/A'}</span></div>
              </div>
            </div>
          </div>
        </div>
      )}

      {/* Build Settings */}
      <div className="bg-gray-800 rounded-lg shadow-lg p-6 border border-gray-700">
        <h2 className="text-xl font-semibold text-white mb-6">Build Settings</h2>
        
        <div className="space-y-6">
          {/* Celery Worker Concurrency */}
          <div>
            <label className="block text-sm font-medium text-gray-300 mb-2">
              Celery Worker Concurrency
            </label>
            <input
              type="number"
              min="1"
              max="20"
              value={settings.celery_worker_concurrency}
              onChange={(e) => handleChange('celery_worker_concurrency', parseInt(e.target.value))}
              disabled={!isAdmin}
              className="w-full px-4 py-2 bg-gray-700 border border-gray-600 rounded-lg text-white placeholder-gray-400 focus:outline-none focus:border-blue-500 disabled:opacity-50 disabled:cursor-not-allowed"
            />
            <p className="text-sm text-gray-400 mt-2">
              Number of Celery build worker processes (RPM builds only). Fetching and spec generation run separately. Use Reload Workers after changing this value.
            </p>
          </div>

          <div>
            <label className="block text-sm font-medium text-gray-300 mb-2">
              AI Fix Worker Concurrency
            </label>
            <input
              type="number"
              min="1"
              max="20"
              value={settings.celery_ai_concurrency}
              onChange={(e) => handleChange('celery_ai_concurrency', parseInt(e.target.value))}
              disabled={!isAdmin}
              className="w-full px-4 py-2 bg-gray-700 border border-gray-600 rounded-lg text-white disabled:opacity-50"
            />
            <p className="text-sm text-gray-400 mt-2">
              Dedicated processes for AI fixes and conversation replies (default 2).
              AI requests do not occupy build slots. The AI Max Concurrent setting still limits model requests.
              Use Reload Workers after changing this value.
            </p>
          </div>

          {/* Max Concurrent Builds */}
          <div>
            <label className="block text-sm font-medium text-gray-300 mb-2">
              Maximum Concurrent Builds
            </label>
            <div className="flex items-center space-x-4">
              <input
                type="range"
                min="1"
                max="20"
                value={settings.max_concurrent_builds}
                onChange={(e) => handleChange('max_concurrent_builds', parseInt(e.target.value))}
                disabled={!isAdmin}
                className="flex-1 h-2 bg-gray-700 rounded-lg appearance-none cursor-pointer accent-blue-500 disabled:opacity-50 disabled:cursor-not-allowed"
              />
              <span className="text-2xl font-bold text-white w-12 text-center">
                {settings.max_concurrent_builds}
              </span>
            </div>
            <p className="text-sm text-gray-400 mt-2">
              Maximum number of package builds that can run simultaneously (1-20)
            </p>
          </div>

          {/* Per-build Memory Limit */}
          <div>
            <label className="block text-sm font-medium text-gray-300 mb-2">
              Per-Build Memory Limit
            </label>
            <input
              type="text"
              value={settings.mock_memory_limit ?? ''}
              onChange={(e) => handleChange('mock_memory_limit', e.target.value)}
              disabled={!isAdmin}
              placeholder="e.g. 8G, 4096M — leave empty to disable"
              className="w-full px-4 py-2 bg-gray-700 border border-gray-600 rounded-lg text-white placeholder-gray-400 focus:outline-none focus:border-blue-500 disabled:opacity-50 disabled:cursor-not-allowed font-mono"
            />
            <p className="text-sm text-gray-400 mt-2">
              Maximum memory each build job may use (on OpenShift, the limit of each build pod).
              Accepts standard memory units: <code className="text-gray-300">8G</code>, <code className="text-gray-300">4096M</code>, <code className="text-gray-300">512K</code>.
              Leave empty for the deployment default (8 GiB per build pod; no limit on local installs).
            </p>
          </div>

          {/* Cleanup Builds After Days */}
          <div>
            <label className="block text-sm font-medium text-gray-300 mb-2">
              Cleanup Builds After (Days)
            </label>
            <input
              type="number"
              min="1"
              max="365"
              value={settings.cleanup_builds_after_days}
              onChange={(e) => handleChange('cleanup_builds_after_days', parseInt(e.target.value))}
              disabled={!isAdmin}
              className="w-full px-4 py-2 bg-gray-700 border border-gray-600 rounded-lg text-white placeholder-gray-400 focus:outline-none focus:border-blue-500 disabled:opacity-50 disabled:cursor-not-allowed"
            />
            <p className="text-sm text-gray-400 mt-2">
              Remove build artifacts older than this many days (1-365)
            </p>
          </div>
        </div>
      </div>

      {/* Build Machines */}
      {user?.is_staff && <BuildMachines />}

      {/* Sync Settings */}
      <div className="bg-gray-800 rounded-lg shadow-lg p-6 border border-gray-700">
        <h2 className="text-xl font-semibold text-white mb-6">Sync Settings</h2>
        
        <div className="space-y-6">
          {/* Auto Sync Projects */}
          <div className="flex items-center justify-between">
            <div className="flex-1">
              <label className="block text-sm font-medium text-gray-300 mb-1">
                Auto Sync Projects
              </label>
              <p className="text-sm text-gray-400">
                Automatically sync projects from git repositories
              </p>
            </div>
            <button
              onClick={() => handleChange('auto_sync_projects', !settings.auto_sync_projects)}
              disabled={!isAdmin}
              className={`relative inline-flex h-6 w-11 items-center rounded-full transition-colors focus:outline-none focus:ring-2 focus:ring-blue-500 focus:ring-offset-2 focus:ring-offset-gray-800 disabled:opacity-50 disabled:cursor-not-allowed ${
                settings.auto_sync_projects ? 'bg-blue-500' : 'bg-gray-600'
              }`}
            >
              <span
                className={`inline-block h-4 w-4 transform rounded-full bg-white transition-transform ${
                  settings.auto_sync_projects ? 'translate-x-6' : 'translate-x-1'
                }`}
              />
            </button>
          </div>

          {/* Sync Interval Hours */}
          <div>
            <label className="block text-sm font-medium text-gray-300 mb-2">
              Project Sync Interval (Hours)
            </label>
            <input
              type="number"
              min="1"
              max="24"
              value={settings.sync_interval_hours}
              onChange={(e) => handleChange('sync_interval_hours', parseInt(e.target.value))}
              disabled={!isAdmin}
              className="w-full px-4 py-2 bg-gray-700 border border-gray-600 rounded-lg text-white placeholder-gray-400 focus:outline-none focus:border-blue-500 disabled:opacity-50 disabled:cursor-not-allowed"
            />
            <p className="text-sm text-gray-400 mt-2">
              Hours between automatic project syncs (1-24)
            </p>
          </div>

          {/* Cleanup Repos After Days */}
          <div>
            <label className="block text-sm font-medium text-gray-300 mb-2">
              Cleanup Git Repos After (Days)
            </label>
            <input
              type="number"
              min="1"
              max="90"
              value={settings.cleanup_repos_after_days}
              onChange={(e) => handleChange('cleanup_repos_after_days', parseInt(e.target.value))}
              disabled={!isAdmin}
              className="w-full px-4 py-2 bg-gray-700 border border-gray-600 rounded-lg text-white placeholder-gray-400 focus:outline-none focus:border-blue-500 disabled:opacity-50 disabled:cursor-not-allowed"
            />
            <p className="text-sm text-gray-400 mt-2">
              Remove old git repository clones after this many days (1-90)
            </p>
          </div>
        </div>
      </div>

      {/* Repository Settings */}
      <div className="bg-gray-800 rounded-lg shadow-lg p-6 border border-gray-700">
        <h2 className="text-xl font-semibold text-white mb-6">Repository Settings</h2>
        
        <div className="space-y-6">
          {/* Repository Sync Interval */}
          <div>
            <label className="block text-sm font-medium text-gray-300 mb-2">
              Repository Sync Interval (Minutes)
            </label>
            <input
              type="number"
              min="5"
              max="1440"
              value={settings.repository_sync_interval_minutes}
              onChange={(e) => handleChange('repository_sync_interval_minutes', parseInt(e.target.value))}
              disabled={!isAdmin}
              className="w-full px-4 py-2 bg-gray-700 border border-gray-600 rounded-lg text-white placeholder-gray-400 focus:outline-none focus:border-blue-500 disabled:opacity-50 disabled:cursor-not-allowed"
            />
            <p className="text-sm text-gray-400 mt-2">
              Minutes between repository metadata syncs (5-1440)
            </p>
          </div>
        </div>
      </div>

      {/* AI Fixer Settings */}
      <div className="bg-gray-800 rounded-lg shadow-lg p-6 border border-gray-700">
        <div className="flex items-center space-x-2 mb-6">
          <Bot className="text-purple-500" size={24} />
          <h2 className="text-xl font-semibold text-white">AI Build Fixer</h2>
        </div>

        <div className="space-y-6">
          {/* Enable toggle */}
          <div className="flex items-center justify-between">
            <div className="flex-1">
              <label className="block text-sm font-medium text-gray-300 mb-1">
                Enable AI Fixer
              </label>
              <p className="text-sm text-gray-400">
                Use a local LLM as a fallback when rule-based build fixers can't resolve an error
              </p>
            </div>
            <button
              onClick={() => handleChange('ai_fixer_enabled', !settings.ai_fixer_enabled)}
              disabled={!isAdmin}
              className={`relative inline-flex h-6 w-11 items-center rounded-full transition-colors focus:outline-none focus:ring-2 focus:ring-purple-500 focus:ring-offset-2 focus:ring-offset-gray-800 disabled:opacity-50 disabled:cursor-not-allowed ${
                settings.ai_fixer_enabled ? 'bg-purple-500' : 'bg-gray-600'
              }`}
            >
              <span
                className={`inline-block h-4 w-4 transform rounded-full bg-white transition-transform ${
                  settings.ai_fixer_enabled ? 'translate-x-6' : 'translate-x-1'
                }`}
              />
            </button>
          </div>

          {/* Backend select */}
          <div>
            <label className="block text-sm font-medium text-gray-300 mb-2">
              Backend
            </label>
            <select
              value={settings.ai_fixer_backend}
              onChange={(e) => handleChange('ai_fixer_backend', e.target.value)}
              disabled={!isAdmin}
              className="w-full px-4 py-2 bg-gray-700 border border-gray-600 rounded-lg text-white focus:outline-none focus:border-purple-500 disabled:opacity-50 disabled:cursor-not-allowed"
            >
              <option value="builtin">Built-in (llama.cpp — no external services)</option>
              <option value="ollama">Ollama</option>
              <option value="openai">OpenAI-compatible API</option>
            </select>
          </div>

          {/* Builtin backend: runtime status + model catalog */}
          {settings.ai_fixer_backend === 'builtin' && (
            <div className="space-y-4">
              {aiStatus?.builtin_runtime_available === false && (
                <div className="bg-yellow-900/50 border border-yellow-500 rounded-lg p-4">
                  <div className="flex items-center space-x-2 mb-1">
                    <AlertCircle className="text-yellow-500" size={18} />
                    <span className="text-yellow-200 font-medium">Runtime not installed</span>
                  </div>
                  <p className="text-sm text-yellow-200/80">
                    Install the inference runtime in the ReqPM virtualenv, then restart:
                  </p>
                  <code className="block mt-2 px-3 py-2 bg-gray-900 rounded text-sm text-yellow-100">
                    pip install llama-cpp-python && ./reqpm.sh restart
                  </code>
                </div>
              )}
              {aiStatus?.builtin_runtime_available === null && (
                <p className="text-sm text-gray-400">
                  Built-in runtime status is unavailable while the AI worker is stopped or starting.
                </p>
              )}

              <label className="block text-sm font-medium text-gray-300">
                Model
              </label>
              <div className="space-y-2">
                {aiStatus?.models?.map((m) => (
                  <div
                    key={m.key}
                    onClick={() => isAdmin && handleChange('ai_fixer_model', m.key)}
                    className={`p-3 rounded-lg border cursor-pointer transition-colors ${
                      settings.ai_fixer_model === m.key
                        ? 'border-purple-500 bg-purple-900/20'
                        : 'border-gray-600 bg-gray-900/30 hover:border-gray-500'
                    }`}
                  >
                    <div className="flex items-center justify-between">
                      <div className="flex items-center space-x-3">
                        <input
                          type="radio"
                          checked={settings.ai_fixer_model === m.key}
                          onChange={() => handleChange('ai_fixer_model', m.key)}
                          disabled={!isAdmin}
                          className="accent-purple-500"
                        />
                        <div>
                          <div className="text-white text-sm">{m.label}</div>
                          {m.downloaded ? (
                            <div className="text-xs text-green-400 flex items-center mt-1">
                              <CheckCircle size={12} className="mr-1" /> Downloaded
                            </div>
                          ) : m.download?.state === 'downloading' ? (
                            <div className="mt-2 w-64">
                              <div className="flex justify-between text-xs text-gray-400 mb-1">
                                <span>Downloading…</span>
                                <span>
                                  {m.download.downloaded_mb} / {m.download.total_mb} MB
                                </span>
                              </div>
                              <div className="h-2 bg-gray-700 rounded-full overflow-hidden">
                                <div
                                  className="h-full bg-purple-500 transition-all"
                                  style={{ width: `${m.download.progress}%` }}
                                />
                              </div>
                            </div>
                          ) : m.download?.state === 'error' ? (
                            <div className="text-xs text-red-400 mt-1">
                              Download failed: {m.download.error}
                            </div>
                          ) : (
                            <div className="text-xs text-gray-500 mt-1">Not downloaded</div>
                          )}
                        </div>
                      </div>
                      {isAdmin && !m.downloaded && m.download?.state !== 'downloading' && (
                        <button
                          onClick={(e) => {
                            e.stopPropagation();
                            handleDownloadModel(m.key);
                          }}
                          className="flex items-center space-x-1 px-3 py-1.5 bg-purple-600 hover:bg-purple-700 text-white text-sm rounded-lg transition-colors"
                        >
                          <Download size={14} />
                          <span>Download</span>
                        </button>
                      )}
                    </div>
                  </div>
                ))}
              </div>
            </div>
          )}

          {/* Ollama / OpenAI backend settings */}
          {settings.ai_fixer_backend !== 'builtin' && (
            <div className="space-y-4">
              <div>
                <label className="block text-sm font-medium text-gray-300 mb-2">
                  Model Name
                </label>
                <input
                  type="text"
                  value={settings.ai_fixer_model}
                  onChange={(e) => handleChange('ai_fixer_model', e.target.value)}
                  disabled={!isAdmin}
                  placeholder={settings.ai_fixer_backend === 'ollama' ? 'qwen2.5-coder:7b' : 'gpt-4o-mini'}
                  className="w-full px-4 py-2 bg-gray-700 border border-gray-600 rounded-lg text-white placeholder-gray-400 focus:outline-none focus:border-purple-500 disabled:opacity-50 disabled:cursor-not-allowed"
                />
              </div>
              <div>
                <label className="block text-sm font-medium text-gray-300 mb-2">
                  Base URL
                </label>
                <input
                  type="text"
                  value={settings.ai_fixer_base_url}
                  onChange={(e) => handleChange('ai_fixer_base_url', e.target.value)}
                  disabled={!isAdmin}
                  placeholder={settings.ai_fixer_backend === 'ollama' ? 'http://localhost:11434' : 'https://api.openai.com'}
                  className="w-full px-4 py-2 bg-gray-700 border border-gray-600 rounded-lg text-white placeholder-gray-400 focus:outline-none focus:border-purple-500 disabled:opacity-50 disabled:cursor-not-allowed"
                />
              </div>
              {settings.ai_fixer_backend === 'openai' && (
                <div>
                  <label className="block text-sm font-medium text-gray-300 mb-2">
                    API Key
                  </label>
                  <input
                    type="password"
                    value={settings.ai_fixer_api_key || ''}
                    onChange={(e) => handleChange('ai_fixer_api_key', e.target.value)}
                    disabled={!isAdmin}
                    placeholder="Leave empty to keep current key"
                    className="w-full px-4 py-2 bg-gray-700 border border-gray-600 rounded-lg text-white placeholder-gray-400 focus:outline-none focus:border-purple-500 disabled:opacity-50 disabled:cursor-not-allowed"
                  />
                </div>
              )}
            </div>
          )}

          {/* Timeout */}
          <div>
            <label className="block text-sm font-medium text-gray-300 mb-2">
              Request Timeout (Seconds)
            </label>
            <input
              type="number"
              min="30"
              max="1800"
              value={settings.ai_fixer_timeout}
              onChange={(e) => handleChange('ai_fixer_timeout', parseInt(e.target.value))}
              disabled={!isAdmin}
              className="w-full px-4 py-2 bg-gray-700 border border-gray-600 rounded-lg text-white placeholder-gray-400 focus:outline-none focus:border-purple-500 disabled:opacity-50 disabled:cursor-not-allowed"
            />
            <p className="text-sm text-gray-400 mt-2">
              CPU inference can be slow — 300s is a good default for 3-7B models (30-1800)
            </p>
          </div>

          {/* Max attempts */}
          <div>
            <label className="block text-sm font-medium text-gray-300 mb-2">
              Max Fix Attempts Per Package
            </label>
            <input
              type="number"
              min="1"
              max="10"
              value={settings.ai_fixer_max_attempts}
              onChange={(e) => handleChange('ai_fixer_max_attempts', parseInt(e.target.value))}
              disabled={!isAdmin}
              className="w-full px-4 py-2 bg-gray-700 border border-gray-600 rounded-lg text-white placeholder-gray-400 focus:outline-none focus:border-purple-500 disabled:opacity-50 disabled:cursor-not-allowed"
            />
            <p className="text-sm text-gray-400 mt-2">
              How many times the AI fixer will retry a single package before giving up (1-10)
            </p>
          </div>

          {/* Max concurrent */}
          <div>
            <label className="block text-sm font-medium text-gray-300 mb-2">
              Max Concurrent AI Fixes
            </label>
            <input
              type="number"
              min="1"
              max="10"
              value={settings.ai_fixer_max_concurrent}
              onChange={(e) => handleChange('ai_fixer_max_concurrent', parseInt(e.target.value))}
              disabled={!isAdmin}
              className="w-full px-4 py-2 bg-gray-700 border border-gray-600 rounded-lg text-white placeholder-gray-400 focus:outline-none focus:border-purple-500 disabled:opacity-50 disabled:cursor-not-allowed"
            />
            <p className="text-sm text-gray-400 mt-2">
              How many packages the AI fixer may work on at the same time. Others will wait until a slot is free (1-10). Keep at 1 on low-RAM machines.
            </p>
          </div>

          {/* Slot wait timeout */}
          <div>
            <label className="block text-sm font-medium text-gray-300 mb-2">
              Slot Wait Timeout (Seconds)
            </label>
            <input
              type="number"
              min="5"
              max="3600"
              value={settings.ai_fixer_slot_wait_timeout}
              onChange={(e) => handleChange('ai_fixer_slot_wait_timeout', parseInt(e.target.value))}
              disabled={!isAdmin}
              className="w-full px-4 py-2 bg-gray-700 border border-gray-600 rounded-lg text-white placeholder-gray-400 focus:outline-none focus:border-purple-500 disabled:opacity-50 disabled:cursor-not-allowed"
            />
            <p className="text-sm text-gray-400 mt-2">
              How long AI fixer should wait for a free concurrency slot before giving up (5-3600).
            </p>
          </div>

          {[
            {
              key: 'ai_fixer_allow_insert_lines',
              label: 'Allow Line Insertion and Source Patches',
              description: 'Lets the AI insert up to 40 arbitrary spec lines or make exact text replacements in extracted source files during %prep. Name, Version, Release and Epoch cannot be added.',
            },
            {
              key: 'ai_fixer_allow_spec_rewrite',
              label: 'Allow Complete Spec Rewrite',
              description: 'Lets the AI replace the whole spec as a last resort. Name, Version, Release and Epoch must stay unchanged, and rpmspec must parse the result.',
            },
          ].map(({ key, label, description }) => (
            <div key={key} className="flex items-center justify-between">
              <div className="flex-1 pr-4">
                <label className="block text-sm font-medium text-gray-300 mb-1">{label}</label>
                <p className="text-sm text-gray-400">
                  {description} The full spec is sent to the AI while either option is enabled; generated commands run in Mock builds.
                </p>
              </div>
              <button
                onClick={() => handleChange(key, !settings[key])}
                disabled={!isAdmin}
                aria-pressed={Boolean(settings[key])}
                aria-label={label}
                className={`relative inline-flex h-6 w-11 shrink-0 items-center rounded-full transition-colors focus:outline-none focus:ring-2 focus:ring-purple-500 focus:ring-offset-2 focus:ring-offset-gray-800 disabled:opacity-50 disabled:cursor-not-allowed ${
                  settings[key] ? 'bg-purple-500' : 'bg-gray-600'
                }`}
              >
                <span
                  className={`inline-block h-4 w-4 transform rounded-full bg-white transition-transform ${
                    settings[key] ? 'translate-x-6' : 'translate-x-1'
                  }`}
                />
              </button>
            </div>
          ))}

          {/* Test button */}
          {isAdmin && (
            <div>
              <button
                onClick={handleAiTest}
                disabled={aiTesting}
                className="flex items-center space-x-2 px-4 py-2 bg-gray-700 hover:bg-gray-600 border border-gray-600 text-white rounded-lg transition-colors disabled:opacity-50 disabled:cursor-not-allowed"
              >
                <Zap size={16} className={aiTesting ? 'animate-pulse text-yellow-400' : 'text-purple-400'} />
                <span>{aiTesting ? 'Testing… (may take a minute on CPU)' : 'Test AI Backend'}</span>
              </button>
              {aiTestResult && (
                <div className={`mt-3 p-3 rounded-lg text-sm ${
                  aiTestResult.ok
                    ? 'bg-green-900/50 border border-green-500 text-green-200'
                    : 'bg-red-900/50 border border-red-500 text-red-200'
                }`}>
                  {aiTestResult.detail}
                </div>
              )}
              <p className="text-sm text-gray-400 mt-2">
                Note: save settings before testing — the test uses the saved configuration
              </p>
            </div>
          )}
        </div>
      </div>

      {/* Save Button */}
      {isAdmin && (
        <div className="flex justify-end">
          <button
            onClick={handleSave}
            disabled={saving}
            className="flex items-center space-x-2 px-6 py-3 bg-blue-600 hover:bg-blue-700 text-white rounded-lg transition-colors disabled:opacity-50 disabled:cursor-not-allowed"
          >
            <Save size={20} />
            <span>{saving ? 'Saving...' : 'Save Settings'}</span>
          </button>
        </div>
      )}

      {/* Timestamps */}
      <div className="text-sm text-gray-500 text-center space-y-1">
        <div>Last updated: {new Date(settings.updated_at).toLocaleString()}</div>
        <div>Created: {new Date(settings.created_at).toLocaleString()}</div>
      </div>
    </div>
  );
}
