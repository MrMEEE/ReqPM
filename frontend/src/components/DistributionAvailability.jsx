import { useEffect, useRef, useState } from 'react';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { packagesAPI, projectsAPI } from '../lib/api';
import { useToast } from '../contexts/ToastContext';
import { hasCompatibleDistributionCandidate, hasDistributionUpdate } from '../lib/packageFilters';
import ConfirmDialog from './ConfirmDialog';

export function DistributionRefreshButton({ projectId }) {
  const toast = useToast();
  const queryClient = useQueryClient();
  const wasRunning = useRef(false);
  const statusKey = ['distribution-refresh', String(projectId)];
  const status = useQuery({
    queryKey: statusKey,
    queryFn: async () => (await projectsAPI.distributionRefreshStatus(projectId)).data,
    refetchInterval: 3000,
    retry: 1,
  });
  const running = Boolean(status.data?.status && !['IDLE', 'SUCCESS', 'FAILURE', 'REVOKED'].includes(status.data.status));
  const refresh = useMutation({
    mutationFn: () => projectsAPI.refreshDistributionAvailability(projectId),
    onSuccess: (response) => {
      wasRunning.current = true;
      queryClient.setQueryData(statusKey, response.data);
      toast.info('Distribution availability refresh queued.');
    },
    onError: (error) => {
      toast.error(error.response?.data?.detail || error.message);
      queryClient.invalidateQueries({ queryKey: statusKey });
    },
  });
  useEffect(() => {
    if (running) {
      wasRunning.current = true;
    } else if (wasRunning.current && status.data?.status) {
      wasRunning.current = false;
      if (status.data.status === 'SUCCESS') toast.success('Distribution availability refresh completed.');
      else if (status.data.status === 'FAILURE' || status.data.status === 'REVOKED') toast.error('Distribution availability refresh failed. Check project logs.');
      queryClient.invalidateQueries({ queryKey: ['project-packages', String(projectId)] });
      queryClient.invalidateQueries({ queryKey: ['packages'] });
      queryClient.invalidateQueries({ queryKey: ['package'] });
    }
  }, [running, status.data?.status, projectId, queryClient, toast]);
  return (
    <div>
      <button type="button" disabled={refresh.isPending || running || !status.data || status.isError} onClick={() => refresh.mutate()} className="rounded bg-gray-700 px-3 py-1 text-sm text-white hover:bg-gray-600 disabled:opacity-50">
        {refresh.isPending || running ? 'Refreshing distribution availability…' : 'Refresh distribution availability'}
      </button>
      {status.isError && <p role="alert" className="mt-1 text-sm text-red-400">Unable to check refresh status; retrying.</p>}
      {!running && ['FAILURE', 'REVOKED'].includes(status.data?.status) && <p role="status" className="mt-1 text-sm text-red-400">Refresh failed. Check project logs before retrying.</p>}
    </div>
  );
}

export function DistributionBulkConversion({ projectId, packages }) {
  const [confirmedIds, setConfirmedIds] = useState(null);
  const [restart, setRestart] = useState(null);
  const [result, setResult] = useState(null);
  const queryClient = useQueryClient();
  const candidates = packages.filter(hasCompatibleDistributionCandidate);
  const convert = useMutation({
    mutationFn: ({ packageIds, cancelBuildIds = [] }) => projectsAPI.useDistributionPackages(projectId, packageIds, cancelBuildIds),
    onSuccess: (response, { packageIds }) => {
      setResult((previous) => ({
        converted: [...(previous?.converted || []), ...response.data.converted],
        failed: [...(previous?.failed || []).filter((item) => !packageIds.includes(item.id)), ...response.data.failed],
      }));
      const blocked = response.data.failed.filter((item) => item.code === 'affected_builds_active');
      if (blocked.length) {
        setRestart({
          packageIds: blocked.map((item) => item.id),
          builds: [...new Map(blocked.flatMap((item) => item.affected_builds).map((build) => [build.id, build])).values()],
        });
      }
    },
    onError: (error) => setResult((previous) => ({
      converted: previous?.converted || [],
      failed: [...(previous?.failed || []), {
        id: 'request',
        name: 'Request failed',
        detail: `${error.response?.data?.detail || error.message}. Some packages may already have changed; check the list before retrying.`,
      }],
    })),
    onSettled: () => {
      queryClient.invalidateQueries({ queryKey: ['project-packages', String(projectId)] });
      queryClient.invalidateQueries({ queryKey: ['packages'] });
      queryClient.invalidateQueries({ queryKey: ['package'] });
    },
  });

  return (
    <div>
      <button
        type="button"
        disabled={!candidates.length || convert.isPending}
        onClick={() => { setResult(null); setConfirmedIds(candidates.map((pkg) => pkg.id)); }}
        title={candidates.length ? 'Convert all currently verified compatible packages' : 'Refresh distribution availability to find compatible packages'}
        className="rounded bg-blue-700 px-3 py-1 text-sm text-white hover:bg-blue-600 disabled:opacity-50"
      >
        {convert.isPending ? 'Converting distribution packages…' : `Use all Distro Packages (${candidates.length})`}
      </button>
      {result && (
        <div className="mt-2 text-sm text-gray-300" role="status">
          Converted {result.converted.length} package(s); {result.failed.length} failed.
          {result.failed.length > 0 && (
            <ul className="mt-1 list-inside list-disc text-red-300">
              {result.failed.map((item) => <li key={item.id}>{item.name}: {item.detail}</li>)}
            </ul>
          )}
        </div>
      )}
      <ConfirmDialog
        isOpen={confirmedIds !== null}
        onClose={() => setConfirmedIds(null)}
        onConfirm={() => convert.mutate({ packageIds: confirmedIds })}
        title="Use all Distro Packages"
        message={`Convert ${confirmedIds?.length || 0} currently compatible package(s)? Local and dependent build artifacts will be removed. Invalidated packages are not automatically rebuilt. Incompatible, unverified and stale providers will not be forced.`}
        confirmText="Confirm conversion"
        variant="warning"
      />
      <ConfirmDialog
        isOpen={restart !== null}
        onClose={() => setRestart(null)}
        onConfirm={() => convert.mutate({
          packageIds: restart.packageIds,
          cancelBuildIds: restart.builds.map((build) => build.id),
        })}
        title="Cancel and reschedule affected builds?"
        message={`These builds are active or queued: ${restart?.builds.map((build) => build.name).join(', ') || ''}. Cancel them, change the package sources, and reschedule the affected local packages with the new dependencies? Builds with unresolved dependencies will wait until they are ready.`}
        confirmText="Cancel builds and reschedule"
        cancelText="Keep current builds"
        variant="warning"
      />
    </div>
  );
}

export default function DistributionAvailability({ pkg, compact = false }) {
  const providers = pkg.distribution_providers || [];
  const selected = pkg.distribution_selection?.provider;
  const provider = providers[0];
  if (compact && selected) {
    return (
      <div className="mt-1 text-xs text-blue-300">
        <p>Distribution: {selected.name} {selected.evr || selected.version}{pkg.distribution_usable === false ? ' (needs review)' : ''}</p>
        {hasDistributionUpdate(pkg) && <p className="text-amber-300">Distribution update available</p>}
      </div>
    );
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
  const label = provider.compatible === true ? 'Compatible' : provider.compatible === false ? 'Incompatible' : 'Compatibility unverified';
  return (
    <div className={compact ? 'mt-1 text-xs text-gray-400' : 'text-sm text-gray-300'}>
      <span className={provider.compatible === true ? 'text-green-400' : 'text-amber-400'}>{label}:</span>{' '}
      {provider.name} {provider.version} ({provider.repository})
      {!compact && (
        <>
          {provider.compatibility_reasons?.length > 0 && (
            <ul className="mt-1 list-inside list-disc text-xs text-amber-300">
              {provider.compatibility_reasons.map((reason) => <li key={reason}>{reason}</li>)}
            </ul>
          )}
          {!provider.compatibility_reasons && provider.compatible !== true && (
            <p className="mt-1 text-xs text-amber-300">Refresh distribution availability to see detailed reasons and current force options.</p>
          )}
          <p className="mt-1 text-xs text-gray-400">
            Evaluated {new Date(pkg.distribution_checked_at).toLocaleString()}. Results reflect recorded requirements at that time.
          </p>
        </>
      )}
    </div>
  );
}

export function DistributionConversion({ pkg, onConverted }) {
  const selected = pkg.distribution_selection?.provider;
  const providers = (pkg.distribution_providers || []).filter((item) => !selected || (
    item.newer_than_selected && item.update_from_evr === selected.evr
  ));
  const [index, setIndex] = useState(0);
  const [confirm, setConfirm] = useState(null);
  const [restart, setRestart] = useState(null);
  const toast = useToast();
  const queryClient = useQueryClient();
  const selectedIndex = Math.min(index, Math.max(providers.length - 1, 0));
  const provider = providers[selectedIndex];
  const convert = useMutation({
    mutationFn: (data) => packagesAPI.convertDistribution(pkg.id, data),
    onSuccess: (response) => {
      toast.success(response.data.detail);
      queryClient.invalidateQueries({ queryKey: ['package', String(pkg.id)] });
      queryClient.invalidateQueries({ queryKey: ['packages'] });
      queryClient.invalidateQueries({ queryKey: ['project-packages'] });
      queryClient.invalidateQueries({ queryKey: ['package-specs', String(pkg.id)] });
      onConverted?.();
    },
    onError: (error, data) => {
      const conflict = error.response?.data;
      if (conflict?.code === 'affected_builds_active') {
        setRestart({ data, builds: conflict.affected_builds });
      } else {
        toast.error(conflict?.detail || error.message);
      }
    },
  });
  const upgrade = confirm === 'upgrade' || confirm === 'upgrade-force';
  const force = confirm === 'force' || confirm === 'upgrade-force';
  const message = upgrade
    ? `Update ${selected?.name} from ${selected?.evr} to ${provider?.evr}? All direct and transitive local dependent artifacts will be removed and their builds queued. Distribution RPMs will not be rebuilt.${force ? ` This overrides local version constraints and may cause build or runtime failures. ${provider?.compatibility_reasons?.join(' ') || ''}` : ''}`
    : selected
    ? 'Convert back to a local package? Dependent build artifacts will be removed and forced version overrides restored. Invalidated packages are not automatically rebuilt.'
    : `Use ${provider?.name} ${provider?.version} from ${provider?.repository}? Local and dependent build artifacts will be removed. Invalidated packages are not automatically rebuilt.${force ? ' Compatibility checks are being overridden, including unverified environment markers or missing extras. Required optional dependencies may be absent, and this may cause build or runtime failures. Incompatible version requirements in affected dependent specs will be relaxed.' : ''}${force && provider?.compatibility_reasons?.length ? ` Warnings: ${provider.compatibility_reasons.join(' ')}` : ''}${force && provider?.missing_direct_requirement ? ' The direct project requirement is not recorded, so its version and extras cannot be verified; they may be incompatible.' : ''}`;

  return (
    <div className="mt-4 space-y-3">
      {selected ? (
        <>
          <p className="text-sm text-blue-300">
            Using {selected.name} {selected.evr || selected.version} from {selected.repository}
            {pkg.distribution_selection.forced ? ' (forced override)' : ''}.
          </p>
          {pkg.distribution_usable === false && <p className="text-sm text-amber-300">This selection needs review before dependent builds can run. Refresh availability or convert back to a local package.</p>}
          <button type="button" disabled={convert.isPending} onClick={() => setConfirm('local')} className="rounded bg-gray-700 px-3 py-1 text-sm text-white hover:bg-gray-600 disabled:opacity-50">
            Convert to local package
          </button>
          {hasDistributionUpdate(pkg) && (
            <div className="space-y-2 rounded border border-amber-700 p-3">
              <p className="text-sm text-amber-300">Newer distribution RPM available. Updates are never applied automatically.</p>
              {providers.length > 0 && (
                <p className="text-sm text-gray-300">
                  Last checked newer RPMs: {providers.map((item) => `${item.name} ${item.evr} (${item.repository})`).join(', ')}.
                </p>
              )}
              {pkg.distribution_stale ? (
                <>
                  <p className="text-sm text-amber-300">Refresh availability to recheck these candidates before updating.</p>
                  <DistributionRefreshButton projectId={pkg.project} />
                </>
              ) : (
                <>
                  <label htmlFor={`distribution-update-${pkg.id}`} className="block text-sm text-gray-300">Update to</label>
                  <select id={`distribution-update-${pkg.id}`} value={selectedIndex} onChange={(event) => setIndex(Number(event.target.value))} className="w-full rounded bg-gray-700 px-2 py-1 text-sm text-white">
                    {providers.map((item, i) => <option key={`${item.evr}-${item.repository}`} value={i}>
                      {item.evr} ({item.repository}) - {item.compatible === true ? 'compatible' : 'requires review'}
                    </option>)}
                  </select>
                  {provider?.compatibility_reasons?.map((reason) => <p key={reason} className="text-xs text-amber-300">{reason}</p>)}
                  <button type="button" disabled={provider?.compatible !== true || convert.isPending} onClick={() => setConfirm('upgrade')} className="rounded bg-blue-700 px-3 py-1 text-sm text-white disabled:opacity-50">
                    Update and rebuild affected packages
                  </button>
                  {provider?.compatible !== true && provider?.can_force_version && (
                    <button type="button" disabled={convert.isPending} onClick={() => setConfirm('upgrade-force')} className="rounded bg-amber-700 px-3 py-1 text-sm text-white disabled:opacity-50">
                      Force update and rebuild affected packages
                    </button>
                  )}
                </>
              )}
            </div>
          )}
        </>
      ) : providers.length > 0 && !pkg.distribution_stale ? (
        <>
          <label htmlFor="distribution-provider" className="block text-sm text-gray-300">Distribution provider</label>
          <select id="distribution-provider" value={selectedIndex} onChange={(event) => setIndex(Number(event.target.value))} className="w-full rounded bg-gray-700 px-2 py-1 text-sm text-white">
            {providers.map((item, i) => <option key={`${item.name}-${item.arch}-${item.evr}-${item.repository}`} value={i}>
              {item.name} {item.version} ({item.repository}) — {item.compatible === true ? 'compatible' : item.compatible === false ? 'incompatible' : 'unverified'}
            </option>)}
          </select>
          {selectedIndex !== 0 && provider?.compatibility_reasons?.length > 0 && (
            <ul className="list-inside list-disc text-xs text-amber-300">
              {provider.compatibility_reasons.map((reason) => <li key={reason}>{reason}</li>)}
            </ul>
          )}
          <button type="button" disabled={provider?.compatible !== true || convert.isPending} onClick={() => setConfirm('normal')} className="rounded bg-blue-700 px-3 py-1 text-sm text-white hover:bg-blue-600 disabled:opacity-50">
            Use distribution package
          </button>
          {(provider?.compatible === true || provider?.can_force_version) && (
            <button type="button" disabled={convert.isPending} onClick={() => setConfirm('force')} className="ml-2 rounded bg-amber-700 px-3 py-1 text-sm text-white hover:bg-amber-600 disabled:opacity-50">
              Force use distribution package
            </button>
          )}
        </>
      ) : null}
      <ConfirmDialog
        isOpen={confirm !== null}
        onClose={() => setConfirm(null)}
        onConfirm={() => convert.mutate({
          mode: selected && !upgrade ? 'local' : 'distribution',
          ...(selected && !upgrade ? {} : { provider, force, upgrade }),
          confirm: true,
        })}
        title={upgrade ? 'Update distribution RPM and rebuild' : selected ? 'Convert to local package' : force ? 'Force distribution package' : 'Use distribution package'}
        message={message}
        confirmText={upgrade ? 'Confirm update and rebuild' : 'Confirm conversion'}
        variant="warning"
      />
      <ConfirmDialog
        isOpen={restart !== null}
        onClose={() => setRestart(null)}
        onConfirm={() => convert.mutate({
          ...restart.data,
          cancel_build_ids: restart.builds.map((build) => build.id),
        })}
        title="Cancel and reschedule affected builds?"
        message={`These builds are active or queued: ${restart?.builds.map((build) => build.name).join(', ') || ''}. Cancel them, change the package source, and reschedule the affected local packages with the new dependencies? Builds with unresolved dependencies will wait until they are ready.`}
        confirmText="Cancel builds and reschedule"
        cancelText="Keep current builds"
        variant="warning"
      />
    </div>
  );
}

export function DistributionConversionButton({ pkg }) {
  const [open, setOpen] = useState(false);
  const titleId = `distribution-conversion-${pkg.id}`;

  return (
    <div onClick={(event) => event.stopPropagation()}>
      <button
        type="button"
        onClick={() => setOpen(true)}
        aria-label={`Change package source for ${pkg.name}`}
        className="rounded bg-gray-700 px-3 py-1 text-sm text-white hover:bg-gray-600"
      >
        Change source
      </button>
      {open && (
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/75 p-4">
          <div role="dialog" aria-modal="true" aria-labelledby={titleId} className="w-full max-w-lg rounded-lg border border-gray-700 bg-gray-800 p-6 shadow-xl whitespace-normal">
            <h2 id={titleId} className="text-lg font-semibold text-white">Change package source: {pkg.name}</h2>
            <div className="mt-3"><DistributionAvailability pkg={pkg} /></div>
            <DistributionConversion pkg={pkg} onConverted={() => setOpen(false)} />
            <button type="button" onClick={() => setOpen(false)} className="mt-4 rounded bg-gray-700 px-3 py-1 text-sm text-white hover:bg-gray-600">
              Close
            </button>
          </div>
        </div>
      )}
    </div>
  );
}
