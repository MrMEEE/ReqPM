import { useState } from 'react';
import { useMutation, useQueryClient } from '@tanstack/react-query';
import { packagesAPI, projectsAPI } from '../lib/api';
import { useToast } from '../contexts/ToastContext';
import ConfirmDialog from './ConfirmDialog';

export function DistributionRefreshButton({ projectId }) {
  const toast = useToast();
  const refresh = useMutation({
    mutationFn: () => projectsAPI.refreshDistributionAvailability(projectId),
    onSuccess: () => toast.info('Distribution availability refresh queued.'),
    onError: (error) => toast.error(error.response?.data?.detail || error.message),
  });
  return (
    <button type="button" disabled={refresh.isPending} onClick={() => refresh.mutate()} className="rounded bg-gray-700 px-3 py-1 text-sm text-white hover:bg-gray-600 disabled:opacity-50">
      Refresh distribution availability
    </button>
  );
}

export default function DistributionAvailability({ pkg, compact = false }) {
  const providers = pkg.distribution_providers || [];
  const selected = pkg.distribution_selection?.provider;
  const provider = providers[0];
  if (compact && selected) {
    return <p className="mt-1 text-xs text-blue-300">Distribution: {selected.name} {selected.version}{pkg.distribution_usable === false ? ' (needs review)' : ''}</p>;
  }
  if (compact && (!provider || pkg.distribution_stale)) return null;
  if (!pkg.distribution_checked_at && !pkg.distribution_error) {
    return compact ? null : <p className="text-sm text-gray-400">Distribution availability has not been checked.</p>;
  }
  if (pkg.distribution_stale) {
    return <p className="text-sm text-amber-400">Distribution check needs refresh{pkg.distribution_error ? `: ${pkg.distribution_error}` : '.'}</p>;
  }
  if (!provider) {
    return <p className="text-sm text-gray-400">No matching Python RPM capability found.</p>;
  }
  const label = provider.compatible === true ? 'Compatible' : provider.compatible === false ? 'Version or extras mismatch' : 'Compatibility unverified';
  return (
    <div className={compact ? 'mt-1 text-xs text-gray-400' : 'text-sm text-gray-300'}>
      <span className={provider.compatible === true ? 'text-green-400' : 'text-amber-400'}>{label}:</span>{' '}
      {provider.name} {provider.version} ({provider.repository})
      {!compact && (
        <p className="mt-1 text-xs text-gray-400">
          Evaluated {new Date(pkg.distribution_checked_at).toLocaleString()}. Results reflect recorded requirements at that time.
        </p>
      )}
    </div>
  );
}

export function DistributionConversion({ pkg }) {
  const providers = pkg.distribution_providers || [];
  const selected = pkg.distribution_selection?.provider;
  const [index, setIndex] = useState(0);
  const [force, setForce] = useState(false);
  const [confirm, setConfirm] = useState(false);
  const toast = useToast();
  const queryClient = useQueryClient();
  const selectedIndex = Math.min(index, Math.max(providers.length - 1, 0));
  const provider = providers[selectedIndex];
  const convert = useMutation({
    mutationFn: (data) => packagesAPI.convertDistribution(pkg.id, data),
    onSuccess: () => {
      setForce(false);
      toast.success('Package source changed.');
      queryClient.invalidateQueries({ queryKey: ['package', String(pkg.id)] });
      queryClient.invalidateQueries({ queryKey: ['packages'] });
      queryClient.invalidateQueries({ queryKey: ['project-packages'] });
      queryClient.invalidateQueries({ queryKey: ['package-specs', String(pkg.id)] });
    },
    onError: (error) => toast.error(error.response?.data?.detail || error.message),
  });
  const eligible = provider && (provider.compatible === true || (provider.can_force_version && force));
  const message = selected
    ? 'Convert back to a local package? Dependent build artifacts will be removed and forced version overrides restored.'
    : `Use ${provider?.name} ${provider?.version} from ${provider?.repository}? Local artifacts and dependent builds will be removed.${force ? ' Version requirements in affected dependent specs will be relaxed.' : ''}`;

  return (
    <div className="mt-4 space-y-3">
      {selected ? (
        <>
          <p className="text-sm text-blue-300">
            Using {selected.name} {selected.version} from {selected.repository}
            {pkg.distribution_selection.forced ? ' (version override)' : ''}.
          </p>
          {pkg.distribution_usable === false && <p className="text-sm text-amber-300">This selection needs review before dependent builds can run. Refresh availability or convert back to a local package.</p>}
          <button type="button" disabled={convert.isPending} onClick={() => setConfirm(true)} className="rounded bg-gray-700 px-3 py-1 text-sm text-white hover:bg-gray-600 disabled:opacity-50">
            Convert to local package
          </button>
        </>
      ) : providers.length > 0 && !pkg.distribution_stale ? (
        <>
          <label htmlFor="distribution-provider" className="block text-sm text-gray-300">Distribution provider</label>
          <select id="distribution-provider" value={selectedIndex} onChange={(event) => { setIndex(Number(event.target.value)); setForce(false); }} className="w-full rounded bg-gray-700 px-2 py-1 text-sm text-white">
            {providers.map((item, i) => <option key={`${item.name}-${item.arch}-${item.evr}-${item.repository}`} value={i}>
              {item.name} {item.version} ({item.repository}) — {item.compatible === true ? 'compatible' : item.can_force_version ? 'version mismatch' : 'unverified or missing extras'}
            </option>)}
          </select>
          {(provider?.compatible === true || provider?.can_force_version) && (
            <label className="flex items-start gap-2 text-sm text-amber-300">
              <input type="checkbox" checked={force} onChange={(event) => setForce(event.target.checked)} className="mt-1" />
              Force version mismatches in dependent requirements
            </label>
          )}
          <button type="button" disabled={!eligible || convert.isPending} onClick={() => setConfirm(true)} className="rounded bg-blue-700 px-3 py-1 text-sm text-white hover:bg-blue-600 disabled:opacity-50">
            Use distribution package
          </button>
        </>
      ) : null}
      <ConfirmDialog
        isOpen={confirm}
        onClose={() => setConfirm(false)}
        onConfirm={() => convert.mutate({
          mode: selected ? 'local' : 'distribution',
          ...(selected ? {} : { provider, force }),
          confirm: true,
        })}
        title={selected ? 'Convert to local package' : 'Use distribution package'}
        message={message}
        confirmText="Confirm conversion"
        variant="warning"
      />
    </div>
  );
}
