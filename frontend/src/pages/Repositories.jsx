import { useQuery } from '@tanstack/react-query';
import { Link } from 'react-router-dom';
import { Copy, Database, ExternalLink, Globe, Loader, Lock, Rocket, XCircle } from 'lucide-react';
import { repositoriesAPI } from '../lib/api';
import { useToast } from '../contexts/ToastContext';
import { apiErrorMessage } from '../lib/apiError';

function formatSize(bytes) {
  const units = ['B', 'KB', 'MB', 'GB', 'TB'];
  const index = Math.min(Math.floor(Math.log(Math.max(bytes, 1)) / Math.log(1024)), units.length - 1);
  return `${(bytes / 1024 ** index).toFixed(index ? 1 : 0)} ${units[index]}`;
}

function Contents({ repository }) {
  return (
    <>
      <td className="px-4 py-2 text-right tabular-nums">{repository.package_count}</td>
      <td className="px-4 py-2 text-right tabular-nums">{repository.rpm_count}</td>
      <td className="px-4 py-2 text-right tabular-nums whitespace-nowrap">{formatSize(repository.size)}</td>
      <td className="px-4 py-2 whitespace-nowrap">{new Date(repository.updated_at).toLocaleString()}</td>
    </>
  );
}

function ContentsHeader() {
  return (
    <>
      <th className="px-4 py-2 text-right font-medium" title="Different package names">Packages</th>
      <th className="px-4 py-2 text-right font-medium" title="RPM files, counting every kept build">RPMs</th>
      <th className="px-4 py-2 text-right font-medium">Size</th>
      <th className="px-4 py-2 text-left font-medium">Updated</th>
    </>
  );
}

function Address({ url, onCopy }) {
  return (
    <span className="inline-flex items-center gap-2">
      <a href={url} target="_blank" rel="noreferrer"
        className="inline-flex items-center gap-1 font-mono text-xs text-indigo-300 hover:text-indigo-200 break-all">
        {url} <ExternalLink className="h-3 w-3 shrink-0" />
      </a>
      <button onClick={() => onCopy(url)} title="Copy the address" className="text-gray-400 hover:text-white">
        <Copy className="h-3.5 w-3.5" />
      </button>
    </span>
  );
}

function Section({ title, hint, children }) {
  return (
    <div>
      <h3 className="text-sm font-semibold text-gray-200">{title}</h3>
      <p className="text-xs text-gray-500 mb-2">{hint}</p>
      {children}
    </div>
  );
}

function Project({ project, onCopy }) {
  const builds = project.builds_against;
  return (
    <div className="bg-gray-800 rounded-lg border border-gray-700 p-5 space-y-5">
      <h2 className="text-lg font-semibold text-white">
        <Link to={`/projects/${project.id}`} className="hover:text-indigo-300">{project.name}</Link>
        <span className="ml-2 text-sm font-normal text-gray-400">EL{project.rhel_version}</span>
      </h2>

      <Section title="Release repositories" hint="Installable with dnf: a release's RPMs together with the project's packages.">
        {project.releases.length === 0 ? (
          <p className="text-sm text-gray-400">This project has no releases.</p>
        ) : project.releases.map((release) => (
          <div key={release.id} className="mb-3 rounded-lg border border-gray-700 overflow-hidden">
            <div className="flex flex-wrap items-center gap-x-3 gap-y-1 px-4 py-2 bg-gray-900/60">
              <Link to={`/releases/${release.id}`}
                className="inline-flex items-center gap-1.5 font-medium text-gray-100 hover:text-indigo-300">
                <Rocket className="h-4 w-4" /> {release.name}
              </Link>
              <span className={`inline-flex items-center gap-1 text-xs ${release.public ? 'text-green-300' : 'text-yellow-300'}`}
                title={release.public ? 'Anyone who can reach ReqPM can use it' : 'Requires a ReqPM login'}>
                {release.public ? <Globe className="h-3.5 w-3.5" /> : <Lock className="h-3.5 w-3.5" />}
                {release.public ? 'Public' : 'Authenticated'}
              </span>
              {release.latest_url && (
                <span className="text-xs text-gray-400">
                  Newest version: <Address url={release.latest_url} onCopy={onCopy} />
                </span>
              )}
            </div>
            {release.repositories.length === 0 ? (
              <p className="px-4 py-3 text-sm text-gray-400">No completed build yet.</p>
            ) : (
              <div className="overflow-x-auto">
                <table className="w-full text-sm text-gray-300">
                  <thead className="text-xs uppercase text-gray-500">
                    <tr>
                      <th className="px-4 py-2 text-left font-medium">Version</th>
                      <th className="px-4 py-2 text-left font-medium">For</th>
                      <ContentsHeader />
                      <th className="px-4 py-2 text-left font-medium">Address</th>
                    </tr>
                  </thead>
                  <tbody className="divide-y divide-gray-700">
                    {release.repositories.map((repository) => (
                      <tr key={repository.path}>
                        <td className="px-4 py-2 font-mono text-xs">
                          {repository.version}
                          {repository.latest && (
                            <span className="ml-2 px-1.5 py-0.5 rounded bg-indigo-900/60 text-indigo-200 font-sans">newest</span>
                          )}
                        </td>
                        <td className="px-4 py-2 uppercase">{repository.target}</td>
                        <Contents repository={repository} />
                        <td className="px-4 py-2"><Address url={repository.url} onCopy={onCopy} /></td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}
          </div>
        ))}
      </Section>

      <Section title="Package repository"
        hint="The project's built packages. Builds install their dependencies from it and release repositories are filled from it; it has no address of its own.">
        {project.package_repositories.length === 0 ? (
          <p className="text-sm text-gray-400">No packages have been built yet.</p>
        ) : (
          <div className="overflow-x-auto rounded-lg border border-gray-700">
            <table className="w-full text-sm text-gray-300">
              <thead className="text-xs uppercase text-gray-500">
                <tr>
                  <th className="px-4 py-2 text-left font-medium">For</th>
                  <ContentsHeader />
                  <th className="px-4 py-2 text-left font-medium">Stored in</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-gray-700">
                {project.package_repositories.map((repository) => (
                  <tr key={repository.path}>
                    <td className="px-4 py-2 uppercase">{repository.target}</td>
                    <Contents repository={repository} />
                    <td className="px-4 py-2 font-mono text-xs break-all">{repository.path}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </Section>

      <Section title="Builds against" hint="Where builds get the packages the project does not build itself.">
        <ul className="text-sm text-gray-300 space-y-1">
          <li>
            Distribution: <code className="text-gray-100">{builds.target}</code>
            {builds.epel && <span className="text-gray-400"> (with EPEL)</span>}
          </li>
          {builds.external.map((repository) => (
            <li key={repository.name}>
              {repository.name}: <Address url={repository.url} onCopy={onCopy} />
            </li>
          ))}
        </ul>
      </Section>
    </div>
  );
}

export default function Repositories() {
  const toast = useToast();
  const { data, isLoading, error } = useQuery({
    queryKey: ['repository-overview'],
    queryFn: async () => (await repositoriesAPI.overview()).data,
    refetchInterval: 60000,
  });
  const copy = (text) => navigator.clipboard.writeText(text)
    .then(() => toast.success('Address copied'))
    .catch(() => toast.error('Could not copy the address'));

  if (error) {
    return (
      <div className="flex items-center justify-center h-96">
        <div className="text-center">
          <XCircle className="h-12 w-12 text-red-400 mx-auto mb-4" />
          <h3 className="text-lg font-medium text-white mb-2">Error loading repositories</h3>
          <p className="text-gray-400">{apiErrorMessage(error)}</p>
        </div>
      </div>
    );
  }

  return (
    <div className="space-y-6">
      <div>
        <h1 className="text-2xl font-bold text-white flex items-center gap-3">
          <Database className="h-7 w-7" />
          RPM Repositories
        </h1>
        <p className="text-gray-400 mt-1">
          The repositories ReqPM maintains for each project, and those its builds use.
        </p>
      </div>
      {isLoading ? (
        <div className="flex items-center justify-center h-64">
          <Loader className="h-8 w-8 text-indigo-400 animate-spin" />
        </div>
      ) : data.projects.length === 0 ? (
        <div className="bg-gray-800 rounded-lg p-12 border border-gray-700 text-center text-gray-400">
          No projects yet.
        </div>
      ) : data.projects.map((project) => <Project key={project.id} project={project} onCopy={copy} />)}
    </div>
  );
}
