import { useState } from 'react';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { AlertTriangle, X } from 'lucide-react';
import { Link } from 'react-router-dom';
import { projectsAPI } from '../lib/api';
import { useToast } from '../contexts/ToastContext';

export default function DependencyCycles({ projectId }) {
  const [selected, setSelected] = useState(null);
  const queryClient = useQueryClient();
  const toast = useToast();
  const { data, error } = useQuery({
    queryKey: ['dependency-cycles', projectId],
    queryFn: async () => (await projectsAPI.dependencyCycles(projectId)).data,
    refetchInterval: 15000,
  });
  const apply = useMutation({
    mutationFn: async (suggestion) => (
      await projectsAPI.applyDependencyCycleFix(projectId, {
        package_id: suggestion.package_id,
        revision_id: suggestion.revision_id,
        fix_id: suggestion.id,
      })
    ).data,
    onSuccess: (result) => {
      setSelected(null);
      toast.success(result.detail);
      queryClient.invalidateQueries({ queryKey: ['dependency-cycles', projectId] });
      queryClient.invalidateQueries({ queryKey: ['project-packages', projectId] });
    },
    onError: (err) => {
      toast.error(err.response?.data?.detail || `Could not apply cycle fix: ${err.message}`);
      queryClient.invalidateQueries({ queryKey: ['dependency-cycles', projectId] });
    },
  });

  if (error) {
    return <p role="alert" className="mb-4 text-sm text-red-400">Could not load dependency cycles: {error.message}</p>;
  }
  if (!data?.cycles?.length) return null;

  return (
    <section className="mb-6 rounded-lg border border-amber-700/60 bg-amber-950/20 p-4" aria-label="Circular dependencies">
      <h2 className="flex items-center gap-2 text-lg font-semibold text-amber-300">
        <AlertTriangle className="h-5 w-5" /> Circular dependencies ({data.cycles.length})
      </h2>
      <p className="mt-1 text-sm text-gray-300">
        Recorded dependency links form these cycles. Completed packages and runtime links are shown too; a cycle does not always block a build.
      </p>
      <div className="mt-4 space-y-4">
        {data.cycles.map((cycle) => (
          <div key={cycle.packages.map((pkg) => pkg.id).join('-')} className="rounded border border-gray-700 bg-gray-900/60 p-3">
            <div className="flex flex-wrap gap-x-3 gap-y-1">
              {cycle.packages.map((pkg) => (
                <Link key={pkg.id} to={`/packages/${pkg.id}`} className="text-sm text-blue-400 hover:underline">
                  {pkg.name} {pkg.version} <span className="text-gray-400">({pkg.build_status.replaceAll('_', ' ')})</span>
                </Link>
              ))}
            </div>
            <ul className="mt-2 space-y-1 text-sm text-gray-300">
              {cycle.edges.map((edge) => (
                <li key={`${edge.package_id}-${edge.dependency_id}`}>
                  {edge.package_name} → {edge.dependency_name}
                  <span className="text-gray-400"> ({edge.dependency_type}{edge.version_constraint ? `: ${edge.version_constraint}` : ''})</span>
                </li>
              ))}
            </ul>
            {cycle.suggestions.length ? (
              <div className="mt-3 space-y-2">
                {cycle.suggestions.map((suggestion) => (
                  <div key={`${suggestion.id}-${suggestion.package_id}`} className="flex flex-wrap items-center gap-3">
                    <span className="text-sm text-gray-200">{suggestion.title}</span>
                    <button
                      type="button"
                      onClick={() => setSelected(suggestion)}
                      className="rounded bg-amber-700 px-3 py-1 text-sm text-white hover:bg-amber-600"
                    >
                      Review fix
                    </button>
                  </div>
                ))}
              </div>
            ) : (
              <p className="mt-3 text-sm text-gray-400">No verified automatic fix is available for this cycle.</p>
            )}
          </div>
        ))}
      </div>
      {selected && (
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/75 p-4" role="dialog" aria-modal="true" aria-labelledby="cycle-fix-title">
          <div className="w-full max-w-4xl rounded-lg border border-gray-700 bg-gray-800 p-5 shadow-xl">
            <div className="flex items-start justify-between gap-4">
              <h3 id="cycle-fix-title" className="text-lg font-semibold text-white">{selected.title}</h3>
              <button type="button" aria-label="Close" disabled={apply.isPending} onClick={() => setSelected(null)} className="text-gray-400 hover:text-white">
                <X className="h-5 w-5" />
              </button>
            </div>
            <p className="mt-2 text-sm text-gray-300">{selected.description}</p>
            <p className="mt-2 text-sm text-amber-300">
              Applying creates a spec revision, removes this package’s old build artifacts, and queues a rebuild. Sources are preserved.
            </p>
            <pre className="mt-3 max-h-96 overflow-auto rounded bg-gray-950 p-3 text-xs text-gray-200"><code>{selected.diff}</code></pre>
            <div className="mt-4 flex justify-end gap-3">
              <button type="button" disabled={apply.isPending} onClick={() => setSelected(null)} className="rounded bg-gray-700 px-4 py-2 text-sm text-white hover:bg-gray-600">Cancel</button>
              <button type="button" disabled={apply.isPending} onClick={() => apply.mutate(selected)} className="rounded bg-amber-700 px-4 py-2 text-sm text-white hover:bg-amber-600 disabled:opacity-50">
                {apply.isPending ? 'Applying…' : 'Apply and rebuild'}
              </button>
            </div>
          </div>
        </div>
      )}
    </section>
  );
}
