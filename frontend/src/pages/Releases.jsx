import { useState } from 'react';
import { useQuery, useMutation, useQueryClient } from '@tanstack/react-query';
import { Link, useNavigate } from 'react-router-dom';
import { Rocket, Plus, Search, Loader, XCircle, GitBranch } from 'lucide-react';
import { releasesAPI, projectsAPI } from '../lib/api';
import { useToast } from '../contexts/ToastContext';
import { ReleaseStatusBadge } from '../components/ReleaseStatusBadge';
import { apiErrorMessage } from '../lib/apiError';
import CredentialSelect from '../components/CredentialSelect';

const SPEC_TEMPLATES = [
  { value: 'python', label: 'Generic Python application' },
  { value: 'awx', label: 'AWX (awx-core, awx-ui, services, config)' },
];

const EMPTY_FORM = {
  name: '',
  project: '',
  git_url: '',
  git_ref: '',
  version: '',
  spec_template: 'python',
  receptor_ref: '',
  spec_repo_url: '',
  spec_repo_ref: '',
  spec_path: '',
  git_credential: null,
  spec_repo_credential: null,
  description: '',
  enable_network: false,
  public_repo: false,
};

const inputClass =
  'w-full px-3 py-2 bg-gray-900 border border-gray-600 rounded-lg text-gray-200 placeholder-gray-500 focus:ring-2 focus:ring-indigo-500 focus:border-transparent';

function Field({ label, hint, children }) {
  return (
    <label className="block">
      <span className="block text-sm font-medium text-gray-300 mb-1">{label}</span>
      {children}
      {hint && <span className="block text-xs text-gray-500 mt-1">{hint}</span>}
    </label>
  );
}

function CreateReleaseForm({ onClose }) {
  const [form, setForm] = useState(EMPTY_FORM);
  const toast = useToast();
  const navigate = useNavigate();
  const queryClient = useQueryClient();

  const { data: projects } = useQuery({
    queryKey: ['projects-for-releases'],
    queryFn: async () => (await projectsAPI.list({ page_size: 200 })).data,
  });
  const projectList = projects?.results || projects || [];

  const createMutation = useMutation({
    mutationFn: (data) => releasesAPI.create(data),
    onSuccess: (response) => {
      queryClient.invalidateQueries({ queryKey: ['releases'] });
      toast.success(`Release ${response.data.name} created`);
      navigate(`/releases/${response.data.id}`);
    },
    onError: (err) => toast.error(apiErrorMessage(err)),
  });

  const set = (key) => (e) =>
    setForm((prev) => ({ ...prev, [key]: e.target.type === 'checkbox' ? e.target.checked : e.target.value }));

  const submit = (e) => {
    e.preventDefault();
    createMutation.mutate({ ...form, project: Number(form.project) });
  };

  return (
    <form onSubmit={submit} className="bg-gray-800 shadow rounded-lg p-6 border border-gray-700 space-y-4">
      <h2 className="text-lg font-semibold text-white">New release</h2>
      <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
        <Field label="Name" hint="RPM name, e.g. awx">
          <input className={inputClass} value={form.name} onChange={set('name')} required placeholder="awx" />
        </Field>
        <Field label="Dependency project" hint="Packages from this project satisfy BuildRequires/Requires">
          <select className={inputClass} value={form.project} onChange={set('project')} required>
            <option value="">Select a project…</option>
            {projectList.map((p) => (
              <option key={p.id} value={p.id}>
                {p.name}
              </option>
            ))}
          </select>
        </Field>
        <Field label="Git URL">
          <input
            className={inputClass}
            value={form.git_url}
            onChange={set('git_url')}
            required
            placeholder="https://github.com/ansible/awx.git"
          />
        </Field>
        <CredentialSelect label="Source credential" value={form.git_credential}
          onChange={(value) => setForm((prev) => ({ ...prev, git_credential: value }))} />
        <Field label="Git ref" hint="Tag, branch or commit; defaults to the version">
          <input className={inputClass} value={form.git_ref} onChange={set('git_ref')} placeholder="24.6.1" />
        </Field>
        <Field label="Version" hint="RPM version; derived from the git ref when empty">
          <input className={inputClass} value={form.version} onChange={set('version')} placeholder="24.6.1" />
        </Field>
        <Field label="Spec template" hint="Used to generate the spec when no release resources repository is set">
          <select className={inputClass} value={form.spec_template} onChange={set('spec_template')}>
            {SPEC_TEMPLATES.map((t) => (
              <option key={t.value} value={t.value}>
                {t.label}
              </option>
            ))}
          </select>
        </Field>
        {form.spec_template === 'awx' && !form.spec_repo_url && (
          <Field label="Receptor git ref" hint="Optional tag, branch or commit; empty selects the latest stable tag">
            <input className={inputClass} value={form.receptor_ref} onChange={set('receptor_ref')} placeholder="Latest stable" />
          </Field>
        )}
        <Field label="Release resources" hint="Optional Git repository with the spec, logos, configs and build helpers. A spec is generated when empty.">
          <input className={inputClass} value={form.spec_repo_url} onChange={set('spec_repo_url')}
            placeholder="https://github.com/your-org/TAAP.git" />
        </Field>
        <CredentialSelect label="Release resources credential" value={form.spec_repo_credential}
          onChange={(value) => setForm((prev) => ({ ...prev, spec_repo_credential: value }))} />
        <Field label="Release resources ref" hint="Tag, branch or commit">
          <input className={inputClass} value={form.spec_repo_ref} onChange={set('spec_repo_ref')} placeholder="main" />
        </Field>
        <Field label="Spec path" hint="Path of the .spec inside release resources; blank auto-detects">
          <input className={inputClass} value={form.spec_path} onChange={set('spec_path')} placeholder="awx.spec" />
        </Field>
      </div>
      <Field label="Description">
        <textarea className={inputClass} rows={3} value={form.description} onChange={set('description')} />
      </Field>
      <div className="flex flex-wrap gap-6">
        <label className="flex items-center gap-2 text-sm text-gray-300">
          <input type="checkbox" checked={form.enable_network} onChange={set('enable_network')} />
          Allow network access during the build
          {form.spec_template === 'awx' && !form.enable_network && (
            <span className="text-xs text-yellow-400">(required to build the AWX web UI)</span>
          )}
        </label>
        <label className="flex items-center gap-2 text-sm text-gray-300">
          <input type="checkbox" checked={form.public_repo} onChange={set('public_repo')} />
          Serve the repository without authentication
        </label>
      </div>
      <div className="flex justify-end gap-3">
        <button type="button" onClick={onClose} className="px-4 py-2 rounded-lg bg-gray-700 text-gray-200 hover:bg-gray-600">
          Cancel
        </button>
        <button
          type="submit"
          disabled={createMutation.isPending}
          className="px-4 py-2 rounded-lg bg-indigo-600 text-white hover:bg-indigo-500 disabled:opacity-50"
        >
          {createMutation.isPending ? 'Creating…' : 'Create release'}
        </button>
      </div>
    </form>
  );
}

export default function Releases() {
  const [search, setSearch] = useState('');
  const [showForm, setShowForm] = useState(false);

  const { data, isLoading, error } = useQuery({
    queryKey: ['releases', search],
    queryFn: async () => (await releasesAPI.list(search ? { search } : {})).data,
    refetchInterval: 10000,
  });
  const releases = data?.results || data || [];

  return (
    <div className="space-y-6">
      <div className="flex items-center justify-between">
        <div>
          <h1 className="text-2xl font-bold text-white flex items-center gap-3">
            <Rocket className="h-7 w-7" />
            Releases
          </h1>
          <p className="text-gray-400 mt-1">
            Build applications from git into RPMs and publish them with their project dependencies as a repository
          </p>
        </div>
        {!showForm && (
          <button
            onClick={() => setShowForm(true)}
            className="flex items-center gap-2 px-4 py-2 rounded-lg bg-indigo-600 text-white hover:bg-indigo-500"
          >
            <Plus className="h-4 w-4" /> New release
          </button>
        )}
      </div>

      {showForm && <CreateReleaseForm onClose={() => setShowForm(false)} />}

      <div className="relative">
        <Search className="absolute left-3 top-1/2 -translate-y-1/2 h-5 w-5 text-gray-400" />
        <input
          type="text"
          placeholder="Search releases..."
          value={search}
          onChange={(e) => setSearch(e.target.value)}
          className={`${inputClass} pl-10`}
        />
      </div>

      {error ? (
        <div className="text-center py-12">
          <XCircle className="h-12 w-12 text-red-400 mx-auto mb-4" />
          <p className="text-gray-400">{apiErrorMessage(error)}</p>
        </div>
      ) : isLoading ? (
        <div className="flex justify-center py-12">
          <Loader className="h-8 w-8 text-indigo-400 animate-spin" />
        </div>
      ) : releases.length === 0 ? (
        <div className="bg-gray-800 rounded-lg p-12 border border-gray-700 text-center text-gray-400">
          No releases yet. Create one to build an application such as AWX into RPMs.
        </div>
      ) : (
        <div className="bg-gray-800 shadow rounded-lg border border-gray-700 overflow-hidden">
          <table className="min-w-full divide-y divide-gray-700">
            <thead className="bg-gray-900/50">
              <tr className="text-left text-xs font-medium text-gray-400 uppercase">
                <th className="px-4 py-3">Release</th>
                <th className="px-4 py-3">Version</th>
                <th className="px-4 py-3">Project</th>
                <th className="px-4 py-3">Status</th>
                <th className="px-4 py-3">Repository</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-gray-700">
              {releases.map((release) => (
                <tr key={release.id} className="hover:bg-gray-700/40">
                  <td className="px-4 py-3">
                    <Link to={`/releases/${release.id}`} className="text-indigo-300 hover:text-indigo-200 font-medium">
                      {release.name}
                    </Link>
                    <div className="text-xs text-gray-500 flex items-center gap-1 truncate max-w-md">
                      <GitBranch className="h-3 w-3" /> {release.git_url}
                    </div>
                  </td>
                  <td className="px-4 py-3 text-gray-200">{release.version}</td>
                  <td className="px-4 py-3 text-gray-300">{release.project_name}</td>
                  <td className="px-4 py-3">
                    <ReleaseStatusBadge status={release.status} />
                  </td>
                  <td className="px-4 py-3 text-sm text-gray-400">
                    {release.latest_build?.status === 'completed'
                      ? `${release.latest_build.repo_package_count} packages`
                      : '—'}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </div>
  );
}
