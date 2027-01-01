import { useEffect, useState } from 'react';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { LoaderCircle, X } from 'lucide-react';
import { projectsAPI } from '../lib/api';

function message(error) {
  return error?.response?.data?.detail || error?.message || 'The source review failed.';
}

function providerLabel(provider) {
  return provider ? `${provider.name} ${provider.evr || provider.version || ''}` : 'Local build';
}

function defaultProvider(change) {
  return change.providers?.find((provider) => provider.compatible === true) || null;
}

export default function SourceUpdateDialog({ projectId, onClose }) {
  const queryClient = useQueryClient();
  const [reviewId, setReviewId] = useState(null);
  const [startError, setStartError] = useState('');
  const [decisions, setDecisions] = useState({});
  const [providers, setProviders] = useState({});
  const [applyNotice, setApplyNotice] = useState('');

  useEffect(() => {
    let active = true;
    const timer = setTimeout(async () => {
      try {
        const response = await projectsAPI.startSourceReview(projectId);
        if (active) setReviewId(response.data.review_id);
      } catch (error) {
        if (active) setStartError(message(error));
      }
    }, 0);
    return () => {
      active = false;
      clearTimeout(timer);
    };
  }, [projectId]);

  const queryKey = ['source-review', projectId, reviewId];
  const reviewQuery = useQuery({
    queryKey,
    queryFn: async () => (await projectsAPI.sourceReview(projectId, reviewId)).data,
    enabled: !!reviewId,
    refetchInterval: (query) => (
      ['pending', 'applying'].includes(query.state.data?.status) ? 2000 : false
    ),
  });
  const state = reviewQuery.data;
  const review = state?.review;
  const apply = useMutation({
    mutationFn: ({ selected, providerChoices }) =>
      projectsAPI.applySourceReview(projectId, reviewId, selected, providerChoices),
    onSuccess: () => {
      setApplyNotice('');
      queryClient.setQueryData(queryKey, (previous) => ({ ...previous, status: 'applying' }));
      queryClient.invalidateQueries({ queryKey });
    },
    onError: (error) => {
      setApplyNotice(message(error));
      if (error.response?.data?.status === 'applying') {
        queryClient.setQueryData(queryKey, (previous) => ({ ...previous, status: 'applying' }));
        queryClient.invalidateQueries({ queryKey });
      }
    },
  });
  const waiting = !startError && !reviewQuery.error && (!reviewId || !state || state.status === 'pending');
  const applying = apply.isPending || state?.status === 'applying';
  const failure = startError || (reviewQuery.error ? message(reviewQuery.error) : '');

  const submit = () => {
    const selected = Object.fromEntries(review.changes.map((change) => [
      change.name, !change.unavailable_reason && decisions[change.name] !== false,
    ]));
    const providerChoices = Object.fromEntries(review.changes
      .filter((change) => selected[change.name] && change.kind !== 'remove')
      .map((change) => [
        change.name,
        providers[change.name] === undefined ? defaultProvider(change) : providers[change.name],
      ]));
    apply.mutate({ selected, providerChoices });
  };

  return (
    <div className="fixed inset-0 z-50 overflow-y-auto" role="dialog" aria-modal="true" aria-labelledby="source-update-title">
      <div className="fixed inset-0 bg-black/75" />
      <div className="flex min-h-full items-center justify-center p-4">
        <div className="relative w-full max-w-4xl rounded-lg border border-gray-700 bg-gray-800 shadow-xl">
          <div className="flex items-center justify-between border-b border-gray-700 p-5">
            <h2 id="source-update-title" className="text-lg font-semibold text-white">Update Source</h2>
            <button type="button" onClick={onClose} aria-label="Close" className="text-gray-400 hover:text-white">
              <X className="h-5 w-5" />
            </button>
          </div>
          <div className="max-h-[70vh] overflow-y-auto p-5 text-sm text-gray-200">
            {(waiting || applying) && (
              <p className="flex items-center gap-2" role="status">
                <LoaderCircle className="h-5 w-5 animate-spin" />
                {applying ? 'Applying changes; please wait…' : 'Preparing source changes; please wait…'}
              </p>
            )}
            {failure && <p className="text-red-400" role="alert">{failure}</p>}
            {state?.status === 'failed' && (
              <div className="space-y-2 text-red-400" role="alert">
                <p>{state.detail}</p>
                {state.result?.applied?.length > 0 && <p>Applied: {state.result.applied.join(', ')}</p>}
                {state.result?.skipped?.length > 0 && <p>Skipped: {state.result.skipped.join(', ')}</p>}
                {state.result?.scheduling_errors?.map((error) => <p key={error}>{error}</p>)}
              </div>
            )}
            {state?.status === 'completed' && (
              <p className="text-green-400" role="status">
                Changes applied. Dependency and spec updates have been queued.
              </p>
            )}
            {state?.status === 'ready' && review && (
              <div className="space-y-4">
                <p>Source: {review.ref} ({review.commit?.slice(0, 12)})</p>
                {review.changes.length === 0 ? <p>No changes found.</p> : review.changes.map((change) => (
                  <div key={change.name} className="rounded border border-gray-700 bg-gray-900/40 p-4">
                    <label className="flex items-center gap-2 font-medium text-white">
                      <input
                        type="checkbox"
                        checked={!change.unavailable_reason && decisions[change.name] !== false}
                        disabled={!!change.unavailable_reason}
                        onChange={(event) => {
                          setDecisions({ ...decisions, [change.name]: event.target.checked });
                          if (!event.target.checked) {
                            setProviders((current) => {
                              const next = { ...current };
                              delete next[change.name];
                              return next;
                            });
                          }
                        }}
                      />
                      {change.name} <span className="font-normal text-gray-400">({change.kind})</span>
                    </label>
                    <div className="mt-2 grid gap-2 sm:grid-cols-2">
                      <p>
                        Current: {change.current_version || 'Not present'}
                        {change.source_transition === 'git-to-pypi'
                          ? ` · Git${change.current_git_commit ? ` (${change.current_git_commit.slice(0, 12)})` : ''}`
                          : change.current_version && ` · ${providerLabel(change.current_distribution)}`}
                      </p>
                      <p>Proposed: {change.kind === 'remove' ? 'Remove direct requirement' : (change.version || 'Unavailable')}</p>
                    </div>
                    {change.source_transition === 'git-to-pypi' && (
                      <p className="mt-2 text-yellow-200">
                        Accept to switch from Git to PyPI and rebuild affected packages. Uncheck to keep the current Git source.
                      </p>
                    )}
                    {change.unavailable_reason && (
                      <p className="mt-2 text-red-400" role="status">
                        Cannot switch: {change.unavailable_reason} The current Git source will be kept.
                      </p>
                    )}
                    {change.requirements?.length > 0 && (
                      <p className="mt-2 break-words text-gray-400">{change.requirements.join(', ')}</p>
                    )}
                    {change.kind !== 'remove' && !change.unavailable_reason && decisions[change.name] !== false && (
                      <label className="mt-3 flex flex-col gap-1 text-gray-300">
                        <span>Build source</span>
                        <select
                          value={
                            providers[change.name] === undefined
                              ? (defaultProvider(change) ? JSON.stringify(defaultProvider(change)) : '')
                              : (providers[change.name] ? JSON.stringify(providers[change.name]) : '')
                          }
                          onChange={(event) => setProviders({
                            ...providers,
                            [change.name]: event.target.value ? JSON.parse(event.target.value) : null,
                          })}
                          className="rounded border border-gray-600 bg-gray-800 px-3 py-2 text-white"
                        >
                          <option value="">Local build</option>
                          {(change.providers || []).map((provider) => (
                            <option key={`${provider.name}-${provider.evr}`} value={JSON.stringify(provider)}>
                              {providerLabel(provider)}
                            </option>
                          ))}
                        </select>
                      </label>
                    )}
                  </div>
                ))}
              </div>
            )}
            {applyNotice && <p className="mt-3 text-yellow-300" role="alert">{applyNotice}</p>}
          </div>
          <div className="flex justify-end gap-3 border-t border-gray-700 p-4">
            <button type="button" onClick={onClose} className="rounded bg-gray-700 px-4 py-2 text-gray-200 hover:bg-gray-600">
              Close
            </button>
            {state?.status === 'ready' && review?.changes.length > 0 && (
              <button
                type="button"
                onClick={submit}
                disabled={applying || review.distribution_review_complete !== true}
                className="rounded bg-blue-600 px-4 py-2 text-white hover:bg-blue-700 disabled:opacity-50"
              >
                Apply Changes
              </button>
            )}
          </div>
        </div>
      </div>
    </div>
  );
}
