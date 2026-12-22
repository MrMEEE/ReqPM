import { useState } from 'react';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { Link } from 'react-router-dom';
import { projectsAPI } from '../lib/api';
import { useToast } from '../contexts/ToastContext';
import ConfirmDialog from './ConfirmDialog';

export default function UnusedDependencies({ projectId }) {
  const [confirm, setConfirm] = useState(null);
  const toast = useToast();
  const queryClient = useQueryClient();
  const key = ['unused-dependencies', projectId];
  const { data, error } = useQuery({
    queryKey: key,
    queryFn: async () => (await projectsAPI.unusedDependencies(projectId)).data,
    refetchInterval: 15000,
  });
  const scan = useMutation({
    mutationFn: () => projectsAPI.scanUnusedDependencies(projectId),
    onSuccess: () => toast.info('Unused dependency scan queued.'),
    onError: (err) => toast.error(err.response?.data?.detail || err.message),
  });
  const review = useMutation({
    mutationFn: ({ decision, packageIds }) => projectsAPI.reviewUnusedDependencies(projectId, {
      decision, package_ids: packageIds,
    }),
    onSuccess: (response) => {
      setConfirm(null);
      toast.success(response.data.detail);
      queryClient.invalidateQueries({ queryKey: key });
      queryClient.invalidateQueries({ queryKey: ['project-packages', projectId] });
    },
    onError: (err) => {
      setConfirm(null);
      toast.error(err.response?.data?.detail || err.message);
      queryClient.invalidateQueries({ queryKey: key });
    },
  });
  const packages = data?.packages || [];
  return (
    <section className="mb-6 rounded-lg border border-gray-700 bg-gray-800 p-4" aria-label="Unused dependency review">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <h2 className="text-lg font-semibold text-white">Potentially unused dependencies ({packages.length})</h2>
        <button type="button" disabled={scan.isPending} onClick={() => scan.mutate()} className="rounded bg-gray-700 px-3 py-1 text-sm text-white hover:bg-gray-600 disabled:opacity-50">
          Scan dependencies
        </button>
      </div>
      <p className="mt-1 text-sm text-gray-400">
        Candidates are not reachable from direct, main, extra, or explicitly kept packages using recorded dependency links. Review carefully: undiscovered dependencies may not appear in the graph.
      </p>
      {error && <p role="alert" className="mt-2 text-sm text-red-400">Could not load candidates: {error.message}</p>}
      {packages.length > 0 && (
        <>
          <ul className="mt-3 space-y-2">
            {packages.map((pkg) => (
              <li key={pkg.id} className="flex flex-wrap items-center justify-between gap-2 text-sm">
                <Link to={`/packages/${pkg.id}`} className="text-blue-400 hover:underline">{pkg.name} {pkg.version}</Link>
                <button type="button" disabled={review.isPending} onClick={() => review.mutate({ decision: 'keep', packageIds: [pkg.id] })} className="rounded bg-gray-700 px-3 py-1 text-white hover:bg-gray-600 disabled:opacity-50">Keep</button>
              </li>
            ))}
          </ul>
          <button type="button" disabled={review.isPending} onClick={() => setConfirm(packages.map((pkg) => pkg.id))} className="mt-4 rounded bg-red-800 px-3 py-1 text-sm text-white hover:bg-red-700 disabled:opacity-50">
            Remove remaining candidates
          </button>
        </>
      )}
      <ConfirmDialog
        isOpen={!!confirm}
        onClose={() => setConfirm(null)}
        onConfirm={() => review.mutate({ decision: 'remove', packageIds: confirm })}
        title="Remove unused dependencies"
        message={`Remove ${confirm?.length || 0} candidate package(s), their dependency links, build history and local RPMs? Fetched source archives are preserved. This cannot be undone.`}
      />
    </section>
  );
}
