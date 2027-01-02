import { useEffect, useState } from 'react';
import { useQuery, useMutation, useQueryClient } from '@tanstack/react-query';
import BuildButton from '../components/BuildButton';
import { Link, useNavigate, useParams } from 'react-router-dom';
import {
  Rocket, Loader, Play, RefreshCw, Trash2, Download, ExternalLink, AlertTriangle, ArrowUpCircle, GitBranch,
  PackageCheck, Copy,
} from 'lucide-react';
import { releasesAPI } from '../lib/api';
import { useToast } from '../contexts/ToastContext';
import { ReleaseStatusBadge } from '../components/ReleaseStatusBadge';
import { apiErrorMessage } from '../lib/apiError';
import ReleaseSpecPackages from '../components/ReleaseSpecPackages';
import ReleaseTestPanel from '../components/ReleaseTestPanel';
import CredentialSelect from '../components/CredentialSelect';
import TemplateFields from '../components/TemplateFields';
import ConfirmDialog from '../components/ConfirmDialog';

const ACTIVE = ['preparing', 'building'];
const API_BASE_URL = import.meta.env.VITE_API_URL || 'http://localhost:8000/api';

function formatDate(value) {
  return value ? new Date(value).toLocaleString() : '—';
}

function InfoRow({ label, children }) {
  return (
    <div>
      <dt className="text-xs uppercase text-gray-500">{label}</dt>
      <dd className="text-sm text-gray-200 break-all">{children || '—'}</dd>
    </div>
  );
}

function DescriptionSettings({ release, onSaved }) {
  const [description, setDescription] = useState(release.description || '');
  const toast = useToast();
  const mutation = useMutation({
    mutationFn: () => releasesAPI.update(release.id, { description: description.trim() }),
    onSuccess: () => { toast.success('Description saved'); onSaved(); },
    onError: (err) => toast.error(apiErrorMessage(err)),
  });
  return (
    <form onSubmit={(event) => { event.preventDefault(); mutation.mutate(); }} className="space-y-1">
      <label htmlFor="release-description" className="text-xs uppercase text-gray-500">Description</label>
      <div className="flex gap-2">
        <input id="release-description" value={description}
          onChange={(event) => setDescription(event.target.value)}
          placeholder="Shown in the release list" disabled={mutation.isPending}
          className="min-w-0 flex-1 bg-gray-900 border border-gray-600 rounded px-2 py-1 text-sm text-gray-200" />
        <button type="submit" disabled={mutation.isPending || description.trim() === (release.description || '')}
          className="bg-gray-700 rounded px-2 py-1 text-sm text-gray-200 disabled:opacity-40">Save</button>
      </div>
    </form>
  );
}

function TemplateSettings({ release, busy, onSaved }) {
  const [form, setForm] = useState({
    spec_template: release.spec_template,
    template_parameters: release.template_parameters || {},
  });
  const [dirty, setDirty] = useState(false);
  const toast = useToast();
  const mutation = useMutation({
    mutationFn: () => releasesAPI.update(release.id, form),
    onSuccess: () => {
      toast.success('Template saved; use "Fresh spec" after changing the template');
      onSaved();
    },
    onError: (err) => toast.error(apiErrorMessage(err)),
  });
  return (
    <form onSubmit={(event) => { event.preventDefault(); mutation.mutate(); }} className="space-y-2">
      <TemplateFields value={form.spec_template} parameters={form.template_parameters}
        disabled={busy || mutation.isPending}
        inputClass="block w-full bg-gray-900 border border-gray-600 rounded px-2 py-1 text-sm text-gray-200"
        source={{
          spec_repo_url: release.spec_repo_url,
          spec_repo_ref: release.spec_repo_ref,
          spec_repo_credential: release.spec_repo_credential,
          release: release.id,
        }}
        onChange={(changes) => { setForm(changes); setDirty(true); }} />
      <button type="submit" disabled={busy || mutation.isPending || !dirty}
        className="bg-gray-700 rounded px-2 py-1 text-sm text-gray-200 disabled:opacity-40">
        Save template
      </button>
    </form>
  );
}

function ReleaseResourcesSettings({ release, busy, onSaved }) {
  const [form, setForm] = useState({
    spec_repo_url: release.spec_repo_url || '',
    spec_repo_ref: release.spec_repo_ref || '',
    spec_path: release.spec_path || '',
    spec_repo_credential: release.spec_repo_credential,
    git_credential: release.git_credential,
  });
  const toast = useToast();
  const mutation = useMutation({
    mutationFn: () => releasesAPI.update(release.id, Object.fromEntries(Object.entries(form)
      .map(([key, value]) => [key, typeof value === 'string' ? value.trim() : value]))),
    onSuccess: () => {
      toast.success('Release resources saved; use Fresh spec to load the repository spec');
      onSaved();
    },
    onError: (err) => toast.error(apiErrorMessage(err)),
  });
  const fields = [
    ['spec_repo_url', 'Repository', 'Git URL or worker-local Git repository'],
    ['spec_repo_ref', 'Ref', 'Default branch'],
    ['spec_path', 'Spec path', 'Auto-detect .spec'],
  ];
  return (
    <form onSubmit={(event) => { event.preventDefault(); mutation.mutate(); }} className="space-y-2">
      <h3 className="text-xs uppercase text-gray-500">Release resources</h3>
      {fields.map(([name, label, placeholder]) => (
        <label key={name} className="block text-xs text-gray-400">
          {label}
          <input value={form[name]} placeholder={placeholder}
            disabled={busy || mutation.isPending}
            onChange={(event) => setForm((old) => ({ ...old, [name]: event.target.value }))}
            className="block w-full bg-gray-900 border border-gray-600 rounded px-2 py-1 text-sm text-gray-200" />
        </label>
      ))}
      {[['spec_repo_credential', 'Resources credential'], ['git_credential', 'Source credential']]
        .map(([name, label]) => (
          <CredentialSelect key={name} label={label} value={form[name]} disabled={busy || mutation.isPending}
            className="block w-full bg-gray-900 border border-gray-600 rounded px-2 py-1 text-sm text-gray-200"
            onChange={(value) => setForm((old) => ({ ...old, [name]: value }))} />
        ))}
      <p className="text-xs text-gray-500">
        Spec, logos, configs and build helpers. Commit resources before building.
        Fresh spec replaces the current spec and Update spec only its dependency headers;
        builds preserve the spec.
      </p>
      <button type="submit" disabled={busy || mutation.isPending
        || Object.entries(form).every(([key, value]) => (
          (typeof value === 'string' ? value.trim() : value ?? '') === (release[key] ?? '')))}
        className="bg-gray-700 rounded px-2 py-1 text-sm text-gray-200 disabled:opacity-40">
        Save resources
      </button>
    </form>
  );
}

export default function ReleaseDetail() {
  const { id } = useParams();
  const toast = useToast();
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const [showNewVersion, setShowNewVersion] = useState(false);
  const [newVersion, setNewVersion] = useState({ version: '', git_ref: '' });
  const [confirmation, setConfirmation] = useState(null);

  const { data: release, isLoading, error } = useQuery({
    queryKey: ['release', id],
    queryFn: async () => (await releasesAPI.get(id)).data,
    refetchInterval: (query) => (ACTIVE.includes(query.state.data?.status)
      || query.state.data?.latest_test?.active ? 4000 : 15000),
  });

  const { data: builds } = useQuery({
    queryKey: ['release-builds', id, release?.status, release?.latest_build?.status],
    queryFn: async () => (await releasesAPI.builds(id)).data,
    enabled: !!release,
  });

  const lastCompletedId = (builds || []).find((b) => b.status === 'completed')?.id;
  const { data: repoConfig } = useQuery({
    queryKey: ['release-repo-file', id, lastCompletedId, release?.public_repo],
    queryFn: async () => (await releasesAPI.repoFile(id)).data,
    enabled: !!lastCompletedId,
  });

  const refresh = () => {
    queryClient.invalidateQueries({ queryKey: ['release', id] });
    queryClient.invalidateQueries({ queryKey: ['release-builds', id] });
  };

  // The spec shown on this page changes when a spec update or a build finishes.
  const status = release?.status;
  useEffect(() => {
    queryClient.invalidateQueries({ queryKey: ['release-spec-packages'] });
  }, [status, queryClient]);

  const buildMutation = useMutation({
    mutationFn: (target) => releasesAPI.build(id, { build_target: target }),
    onSuccess: () => {
      toast.success('Release build queued');
      refresh();
    },
    onError: (err) => toast.error(apiErrorMessage(err)),
  });

  const specMutation = useMutation({
    mutationFn: (fresh) => releasesAPI.updateSpec(id, { fresh }),
    onSuccess: () => {
      toast.success('Spec update queued; nothing is built');
      refresh();
    },
    onError: (err) => toast.error(apiErrorMessage(err)),
  });

  const testMutation = useMutation({
    mutationFn: (stop) => stop ? releasesAPI.stopTest(id) : releasesAPI.test(id),
    onSuccess: () => refresh(),
    onError: (err) => toast.error(apiErrorMessage(err)),
  });

  const newVersionMutation = useMutation({
    mutationFn: (data) => releasesAPI.newVersion(id, data),
    onSuccess: (response) => {
      toast.success(`Building version ${response.data.version}`);
      setShowNewVersion(false);
      setNewVersion({ version: '', git_ref: '' });
      refresh();
    },
    onError: (err) => toast.error(apiErrorMessage(err)),
  });

  const deleteMutation = useMutation({
    mutationFn: () => releasesAPI.delete(id),
    onSuccess: () => {
      toast.success('Release deleted');
      queryClient.invalidateQueries({ queryKey: ['releases'] });
      navigate('/releases');
    },
    onError: (err) => toast.error(apiErrorMessage(err)),
  });

  const downloadRepoFile = async () => {
    try {
      const response = await releasesAPI.repoFile(id);
      const blob = new Blob([response.data], { type: 'text/plain' });
      const url = URL.createObjectURL(blob);
      const a = document.createElement('a');
      a.href = url;
      a.download = `reqpm-release-${release.name}.repo`;
      a.click();
      URL.revokeObjectURL(url);
    } catch (err) {
      toast.error(apiErrorMessage(err));
    }
  };

  if (isLoading) {
    return (
      <div className="flex justify-center py-24">
        <Loader className="h-8 w-8 text-indigo-400 animate-spin" />
      </div>
    );
  }
  if (error || !release) {
    return <div className="text-center py-24 text-gray-400">{apiErrorMessage(error)}</div>;
  }

  const busy = ACTIVE.includes(release.status);
  const testActive = !!release.latest_test?.active;
  const latest = release.latest_build;
  const lastCompleted = (builds || []).find((b) => b.status === 'completed');
  const repoUrl = lastCompleted
    ? `${API_BASE_URL}/releases/${release.id}/repo/latest/el${lastCompleted.rhel_version}/`
    : null;
  const confirmations = {
    updateSpec: {
      title: 'Update spec dependencies',
      message: 'Replace the dependency headers of the current spec with those of a fresh spec? '
        + 'The rest of the spec, including fixes, is kept. Nothing is built.',
      confirmText: 'Update spec',
      variant: 'warning',
      onConfirm: () => specMutation.mutate(false),
    },
    freshSpec: {
      title: 'Replace with a fresh spec',
      message: 'Discard the current spec (including fixes) and replace it with a fresh spec? Nothing is built.',
      confirmText: 'Replace spec',
      onConfirm: () => specMutation.mutate(true),
    },
    deleteRelease: {
      title: 'Delete release',
      message: `Delete release ${release.name} and its repository?`,
      confirmText: 'Delete',
      onConfirm: () => deleteMutation.mutate(),
    },
  };

  return (
    <div className="space-y-6">
      <div className="flex flex-wrap items-start justify-between gap-4">
        <div>
          <Link to="/releases" className="text-sm text-gray-400 hover:text-gray-200">
            ← Releases
          </Link>
          <h1 className="text-2xl font-bold text-white flex items-center gap-3 mt-1">
            <Rocket className="h-7 w-7" />
            {release.description || release.name} <span className="text-gray-400 font-normal">{release.version}</span>
            <ReleaseStatusBadge status={release.status} />
          </h1>
          {release.status_message && <p className="text-sm text-gray-400 mt-1">{release.status_message}</p>}
        </div>
        <div className="flex flex-wrap gap-2">
          <BuildButton
            onBuild={(target) => buildMutation.mutate(target)}
            disabled={busy || testActive || buildMutation.isPending}
            className="flex items-center gap-2 px-3 py-2 rounded-lg bg-indigo-600 text-white hover:bg-indigo-500 disabled:opacity-50"
          >
            <Play className="h-4 w-4" /> Build
          </BuildButton>
          {(testActive || lastCompleted?.has_test) && (
            <button
              onClick={() => testMutation.mutate(testActive)}
              disabled={testMutation.isPending || release.latest_test?.status === 'stopping'
                || (!testActive && busy)}
              title="Start a test machine, install the release and run the template's test"
              className="flex items-center gap-2 px-3 py-2 rounded-lg bg-teal-700 text-white hover:bg-teal-600 disabled:opacity-50"
            >
              {testActive ? <Trash2 className="h-4 w-4" /> : <Play className="h-4 w-4" />}
              {testActive ? 'Stop Test' : 'Test'}
            </button>
          )}
          <button
            onClick={() => setConfirmation('updateSpec')}
            disabled={busy || specMutation.isPending}
            title="Take Requires, BuildRequires and the other dependency headers from a fresh spec, without building"
            className="flex items-center gap-2 px-3 py-2 rounded-lg bg-gray-700 text-gray-200 hover:bg-gray-600 disabled:opacity-50"
          >
            <PackageCheck className="h-4 w-4" /> Update spec
          </button>
          <button
            onClick={() => setConfirmation('freshSpec')}
            disabled={busy || specMutation.isPending}
            title="Regenerate the spec (or re-read it from the spec repository), without building"
            className="flex items-center gap-2 px-3 py-2 rounded-lg bg-gray-700 text-gray-200 hover:bg-gray-600 disabled:opacity-50"
          >
            <RefreshCw className="h-4 w-4" /> Fresh spec
          </button>
          <button
            onClick={() => setShowNewVersion((v) => !v)}
            disabled={busy || testActive}
            className="flex items-center gap-2 px-3 py-2 rounded-lg bg-gray-700 text-gray-200 hover:bg-gray-600 disabled:opacity-50"
          >
            <ArrowUpCircle className="h-4 w-4" /> New version
          </button>
          {release.package && (
            <Link
              to={`/packages/${release.package}`}
              className="flex items-center gap-2 px-3 py-2 rounded-lg bg-gray-700 text-gray-200 hover:bg-gray-600"
            >
              <ExternalLink className="h-4 w-4" /> Spec, logs &amp; fixes
            </Link>
          )}
          <button
            onClick={() => setConfirmation('deleteRelease')}
            aria-label={`Delete release ${release.name}`}
            disabled={busy || testActive}
            className="flex items-center gap-2 px-3 py-2 rounded-lg bg-red-700/80 text-white hover:bg-red-600 disabled:opacity-50"
          >
            <Trash2 className="h-4 w-4" />
          </button>
        </div>
        <ConfirmDialog
          isOpen={!!confirmation}
          onClose={() => setConfirmation(null)}
          {...confirmations[confirmation]}
        />
      </div>

      {showNewVersion && (
        <form
          onSubmit={(e) => {
            e.preventDefault();
            newVersionMutation.mutate({ ...newVersion, build_target: 'auto' });
          }}
          className="bg-gray-800 rounded-lg p-4 border border-gray-700 flex flex-wrap items-end gap-4"
        >
          <label className="block">
            <span className="block text-sm text-gray-300 mb-1">Version</span>
            <input
              value={newVersion.version}
              onChange={(e) => setNewVersion((v) => ({ ...v, version: e.target.value }))}
              placeholder="e.g. 24.6.2"
              className="px-3 py-2 bg-gray-900 border border-gray-600 rounded-lg text-gray-200"
            />
          </label>
          <label className="block">
            <span className="block text-sm text-gray-300 mb-1">Git ref (optional)</span>
            <input
              value={newVersion.git_ref}
              onChange={(e) => setNewVersion((v) => ({ ...v, git_ref: e.target.value }))}
              placeholder="defaults to the version"
              className="px-3 py-2 bg-gray-900 border border-gray-600 rounded-lg text-gray-200"
            />
          </label>
          <BuildButton
            onBuild={(target) => newVersionMutation.mutate({ ...newVersion, build_target: target })}
            disabled={newVersionMutation.isPending}
            className="px-4 py-2 rounded-lg bg-indigo-600 text-white hover:bg-indigo-500 disabled:opacity-50"
          >
            Build new version
          </BuildButton>
          <p className="text-xs text-gray-500 w-full">
            The current spec, including any fixes, is kept; only Version/Release and the changelog are updated.
          </p>
        </form>
      )}

      <div className="grid grid-cols-1 lg:grid-cols-3 gap-6">
        <div className="bg-gray-800 rounded-lg p-5 border border-gray-700 lg:col-span-1">
          <h2 className="text-lg font-semibold text-white mb-4">Configuration</h2>
          <dl className="space-y-3">
            <DescriptionSettings key={release.description} release={release} onSaved={refresh} />
            <InfoRow label="Name">{release.name}</InfoRow>
            <InfoRow label="Dependency project">
              <Link to={`/projects/${release.project}`} className="text-indigo-300 hover:text-indigo-200">
                {release.project_name}
              </Link>
            </InfoRow>
            <InfoRow label="Source">
              <span className="flex items-center gap-1">
                <GitBranch className="h-3 w-3" /> {release.git_url}
              </span>
            </InfoRow>
            <InfoRow label="Git ref">{release.git_ref || `${release.version} (version)`}</InfoRow>
            <InfoRow label="Release resources">
              {release.spec_repo_url
                ? `${release.spec_repo_url}${release.spec_repo_ref ? ` @ ${release.spec_repo_ref}` : ''}${release.spec_path ? ` : ${release.spec_path}` : ''}`
                : 'Generated'}
            </InfoRow>
            <ReleaseResourcesSettings
              key={JSON.stringify([release.spec_repo_url, release.spec_repo_ref, release.spec_path,
                release.spec_repo_credential, release.git_credential])}
              release={release} busy={busy} onSaved={refresh} />
            <TemplateSettings
              key={JSON.stringify([release.spec_repo_url, release.spec_repo_ref, release.spec_repo_credential,
                release.spec_template, release.template_parameters])}
              release={release} busy={busy} onSaved={refresh} />
            <InfoRow label="Network during build">{release.enable_network ? 'Enabled' : 'Disabled'}</InfoRow>
            <InfoRow label="Repository access">{release.public_repo ? 'Public' : 'Authenticated'}</InfoRow>
            <InfoRow label="Package build status">{release.package_build_status?.replace(/_/g, ' ')}</InfoRow>
          </dl>
        </div>

        <div className="bg-gray-800 rounded-lg p-5 border border-gray-700 lg:col-span-2 space-y-4">
          <div className="flex items-center justify-between">
            <h2 className="text-lg font-semibold text-white">Repository</h2>
            {lastCompleted && (
              <button
                onClick={downloadRepoFile}
                className="flex items-center gap-2 px-3 py-1.5 rounded-lg bg-gray-700 text-gray-200 hover:bg-gray-600 text-sm"
              >
                <Download className="h-4 w-4" /> .repo file
              </button>
            )}
          </div>
          {lastCompleted ? (
            <>
              <p className="text-sm text-gray-300">
                Version <strong>{lastCompleted.version}</strong> for EL{lastCompleted.rhel_version} with{' '}
                <strong>{lastCompleted.repo_package_count}</strong> packages (release RPMs plus all completed packages
                of {release.project_name}).
              </p>
              <div className="text-xs text-gray-400 space-y-1">
                <div>
                  Base URL:{' '}
                  <a href={repoUrl} target="_blank" rel="noreferrer"
                    className="inline-flex items-center gap-1 font-mono text-indigo-300 hover:text-indigo-200 break-all">
                    {repoUrl} <ExternalLink className="h-3 w-3 shrink-0" />
                  </a>
                </div>
                <div>
                  On disk: <code className="text-gray-200">{lastCompleted.repo_path}</code>
                </div>
                {!release.public_repo && (
                  <div className="text-yellow-300/80">
                    The repository requires authentication; enable public access on the release (or copy the
                    directory) to use it with dnf.
                  </div>
                )}
              </div>
              {repoConfig && (
                <div>
                  <div className="flex items-center justify-between mb-1">
                    <h3 className="text-sm font-medium text-gray-300">
                      Configuration{' '}
                      <span className="font-normal text-gray-500">
                        (/etc/yum.repos.d/reqpm-release-{release.name}.repo)
                      </span>
                    </h3>
                    <button
                      onClick={() => navigator.clipboard.writeText(repoConfig)
                        .then(() => toast.success('Repository configuration copied'))
                        .catch(() => toast.error('Could not copy the configuration'))}
                      className="flex items-center gap-1 text-xs text-gray-300 hover:text-white"
                    >
                      <Copy className="h-3.5 w-3.5" /> Copy
                    </button>
                  </div>
                  <pre className="text-xs font-mono text-gray-200 bg-gray-900 border border-gray-700 rounded-lg p-3 overflow-x-auto">
                    {repoConfig}
                  </pre>
                </div>
              )}
              {lastCompleted.rpm_names?.length > 0 && (
                <div>
                  <h3 className="text-sm font-medium text-gray-300 mb-1">Release RPMs</h3>
                  <ul className="text-xs text-gray-400 font-mono space-y-0.5">
                    {lastCompleted.rpm_names.map((name) => (
                      <li key={name}>{name}</li>
                    ))}
                  </ul>
                </div>
              )}
              {lastCompleted.unmet_requires?.length > 0 && (
                <div className="bg-yellow-900/30 border border-yellow-700/60 rounded-lg p-3">
                  <div className="flex items-center gap-2 text-yellow-200 text-sm font-medium mb-1">
                    <AlertTriangle className="h-4 w-4" /> Requirements not provided by the repository
                  </div>
                  <p className="text-xs text-yellow-100/70 mb-2">
                    Add these to the dependency project so the release can be installed from this repository alone.
                  </p>
                  <ul className="text-xs font-mono text-yellow-100 flex flex-wrap gap-2">
                    {lastCompleted.unmet_requires.map((req) => (
                      <li key={req} className="bg-yellow-900/40 px-2 py-0.5 rounded">
                        {req}
                      </li>
                    ))}
                  </ul>
                </div>
              )}
            </>
          ) : (
            <p className="text-sm text-gray-400">
              No completed build yet.{' '}
              {latest?.status === 'failed' && release.package && (
                <>
                  The last build failed —{' '}
                  <Link to={`/packages/${release.package}`} className="text-indigo-300 hover:text-indigo-200">
                    inspect the log and fixes
                  </Link>
                  .
                </>
              )}
            </p>
          )}
        </div>
      </div>

      {release.package && <ReleaseSpecPackages release={release} />}
      <ReleaseTestPanel key={release.latest_test?.id} test={release.latest_test} />

      <div className="bg-gray-800 rounded-lg border border-gray-700 overflow-hidden">
        <h2 className="text-lg font-semibold text-white px-5 pt-5 pb-3">Build history</h2>
        <table className="min-w-full divide-y divide-gray-700">
          <thead className="bg-gray-900/50">
            <tr className="text-left text-xs font-medium text-gray-400 uppercase">
              <th className="px-4 py-2">Version</th>
              <th className="px-4 py-2">Ref / commit</th>
              <th className="px-4 py-2">Target</th>
              <th className="px-4 py-2">Status</th>
              <th className="px-4 py-2">Started</th>
              <th className="px-4 py-2">Finished</th>
            </tr>
          </thead>
          <tbody className="divide-y divide-gray-700 text-sm">
            {(builds || []).length === 0 ? (
              <tr>
                <td colSpan={6} className="px-4 py-6 text-center text-gray-500">
                  No builds yet
                </td>
              </tr>
            ) : (
              builds.map((build) => (
                <tr key={build.id}>
                  <td className="px-4 py-2 text-gray-200">{build.version}</td>
                  <td className="px-4 py-2 text-gray-400 font-mono text-xs">
                    {build.git_ref}
                    {build.git_commit && ` (${build.git_commit.slice(0, 10)})`}
                    {build.template_label && <div>{build.template_label}</div>}
                    {Object.entries(build.details || {}).map(([label, value]) => (
                      <div key={label}>{label} {value}</div>
                    ))}
                  </td>
                  <td className="px-4 py-2 text-gray-300">EL{build.rhel_version}</td>
                  <td className="px-4 py-2">
                    <ReleaseStatusBadge status={build.status} />
                    {build.status_message && (
                      <div className="text-xs text-gray-500 mt-1 max-w-md truncate" title={build.status_message}>
                        {build.status_message}
                      </div>
                    )}
                  </td>
                  <td className="px-4 py-2 text-gray-400">{formatDate(build.started_at)}</td>
                  <td className="px-4 py-2 text-gray-400">{formatDate(build.finished_at)}</td>
                </tr>
              ))
            )}
          </tbody>
        </table>
      </div>
    </div>
  );
}
