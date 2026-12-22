import { useState } from 'react';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { Link } from 'react-router-dom';
import { releasesAPI } from '../lib/api';
import { apiErrorMessage } from '../lib/apiError';

const REPEATABLE = [
  'Requires', 'Recommends', 'Suggests', 'Supplements', 'Enhances', 'Provides',
  'Conflicts', 'Obsoletes', 'BuildRequires', 'BuildConflicts',
];
const SINGLE = ['Summary', 'License', 'URL', 'Group', 'BuildArch', 'Version', 'Release'];

function SpecPackage({ pkg, revisionId, releaseId, busy, onSaved }) {
  const [values, setValues] = useState({});
  const [removed, setRemoved] = useState([]);
  const [added, setAdded] = useState([]);
  const [newTag, setNewTag] = useState('Requires');
  const mutation = useMutation({
    mutationFn: (changes) => releasesAPI.specPackages(releaseId, { revision_id: revisionId, changes }),
    onSuccess: (response) => onSaved(response.data),
  });
  const disabled = busy || mutation.isPending;
  const changes = [
    ...pkg.fields.filter((field) => !removed.includes(field.line)
      && values[field.line] !== undefined && values[field.line] !== field.value)
      .map((field) => ({ line: field.line, value: values[field.line] })),
    ...removed.map((line) => ({ op: 'remove', line })),
    ...added.map(({ tag, value }) => ({ op: 'add', package: pkg.id, tag, value })),
  ];
  const groups = new Map();
  for (const field of pkg.fields) {
    const key = field.tag.toLowerCase();
    if (!groups.has(key)) groups.set(key, { tag: field.tag, fields: [], additions: [] });
    groups.get(key).fields.push(field);
  }
  for (const field of added) {
    const key = field.tag.toLowerCase();
    if (!groups.has(key)) groups.set(key, { tag: field.tag, fields: [], additions: [] });
    groups.get(key).additions.push(field);
  }
  const addField = (tag) => setAdded((old) => [...old, { id: crypto.randomUUID(), tag, value: '' }]);
  const availableTags = [...REPEATABLE, ...SINGLE].filter((tag) => {
    const lower = tag.toLowerCase();
    if (pkg.id !== -1 && ['buildrequires', 'buildconflicts'].includes(lower)) return false;
    if (pkg.id === -1 && ['version', 'release'].includes(lower)) return false;
    return REPEATABLE.includes(tag) || !groups.has(lower);
  });

  return (
    <details className="border border-gray-700 rounded p-3">
      <summary className="cursor-pointer text-gray-100 font-medium">{pkg.name}</summary>
      <div className="mt-3 space-y-4 max-h-96 overflow-auto">
        {[...groups.values()].map((group) => (
          <div key={group.tag.toLowerCase()} className="space-y-2">
            <div className="flex items-center gap-3">
              <span className="text-sm font-medium text-gray-300">{group.tag}</span>
              {REPEATABLE.some((tag) => tag.toLowerCase() === group.tag.toLowerCase())
                && pkg.insert_after !== null && (
                <button type="button" disabled={disabled} onClick={() => addField(group.tag)}
                  className="text-xs text-indigo-300 disabled:opacity-40">+ Add {group.tag}</button>
              )}
            </div>
            {group.fields.map((field) => (
              <div key={field.line} className="flex gap-2">
                <input
                  aria-label={`${field.tag} line ${field.line + 1}`}
                  className="min-w-0 flex-1 bg-gray-900 border border-gray-600 rounded px-2 py-1 text-sm text-gray-200 disabled:text-gray-500"
                  value={values[field.line] ?? field.value}
                  disabled={!field.editable || removed.includes(field.line) || disabled}
                  onChange={(event) => setValues((old) => ({ ...old, [field.line]: event.target.value }))}
                />
                {field.editable && (
                  <button type="button" disabled={disabled}
                    onClick={() => setRemoved((old) => old.includes(field.line)
                      ? old.filter((line) => line !== field.line) : [...old, field.line])}
                    className="text-sm text-red-300 disabled:opacity-40">
                    {removed.includes(field.line) ? 'Undo' : 'Remove'}
                  </button>
                )}
              </div>
            ))}
            {group.additions.map((field) => (
              <div key={field.id} className="flex gap-2">
                <input aria-label={`New ${field.tag}`}
                  className="min-w-0 flex-1 bg-gray-900 border border-gray-600 rounded px-2 py-1 text-sm text-gray-200"
                  value={field.value} disabled={disabled} placeholder="Enter a literal value"
                  onChange={(event) => setAdded((old) => old.map((item) =>
                    item.id === field.id ? { ...item, value: event.target.value } : item))}
                />
                <button type="button" disabled={disabled} className="text-sm text-red-300 disabled:opacity-40"
                  onClick={() => setAdded((old) => old.filter((item) => item.id !== field.id))}>Remove</button>
              </div>
            ))}
          </div>
        ))}
      </div>
      {pkg.insert_after !== null && (
        <div className="mt-3 flex flex-wrap gap-2">
          <select aria-label="Header to add" value={newTag} disabled={disabled}
            className="bg-gray-900 border border-gray-600 rounded px-2 py-1 text-sm text-gray-200"
            onChange={(event) => setNewTag(event.target.value)}>
            {availableTags.map((tag) => <option key={tag} value={tag}>{tag}</option>)}
          </select>
          <button type="button" disabled={disabled || !availableTags.includes(newTag)}
            className="text-sm text-indigo-300 disabled:opacity-40" onClick={() => addField(newTag)}>
            Add header
          </button>
        </div>
      )}
      {mutation.error && <p className="text-red-300 text-sm mt-2">{apiErrorMessage(mutation.error)}</p>}
      <button
        type="button"
        className="mt-3 px-3 py-1 rounded bg-indigo-600 text-white text-sm disabled:opacity-40"
        disabled={!changes.length || disabled || added.some((field) => !field.value.trim())}
        onClick={() => mutation.mutate(changes)}
      >
        Save package fields
      </button>
    </details>
  );
}

export default function ReleaseSpecPackages({ release }) {
  const queryClient = useQueryClient();
  const { data, isLoading, error } = useQuery({
    queryKey: ['release-spec-packages', release.id],
    queryFn: async () => (await releasesAPI.specPackages(release.id)).data,
  });
  const refresh = (data) => {
    queryClient.setQueryData(['release-spec-packages', release.id], data);
    queryClient.invalidateQueries({ queryKey: ['release', String(release.id)] });
  };
  return (
    <section className="bg-gray-800 rounded-lg p-5 border border-gray-700 space-y-3">
      <h2 className="text-lg font-semibold text-white">Packages in the spec</h2>
      <p className="text-sm text-gray-400">
        Add, edit or remove literal header lines; repeated headers are grouped by package. Conditional,
        managed and macro-based fields are read-only here. Change the main version with New version, or use the{' '}
        <Link className="text-indigo-300 underline" to={`/packages/${release.package}`}>raw spec editor</Link>
        {' '}for advanced changes. Saved edits apply on the next build.
      </p>
      {isLoading && <p className="text-gray-400 text-sm">Loading spec…</p>}
      {error && <p className="text-yellow-300 text-sm">{apiErrorMessage(error)}</p>}
      {data?.packages.map((pkg, index) => (
        <SpecPackage
          key={`${data.revision_id}-${index}`}
          pkg={pkg}
          revisionId={data.revision_id}
          releaseId={release.id}
          busy={['preparing', 'building'].includes(release.status)}
          onSaved={refresh}
        />
      ))}
    </section>
  );
}
