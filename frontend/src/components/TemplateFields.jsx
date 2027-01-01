import { useQuery } from '@tanstack/react-query';
import { releasesAPI } from '../lib/api';
import { apiErrorMessage } from '../lib/apiError';

const PYTHON = { key: 'python', label: 'Generic Python application', parameters: [] };

/** Template and parameter fields offered by a release resources repository. */
export default function TemplateFields({
  source, value, parameters, onChange, disabled = false, inputClass,
}) {
  const repo = source.spec_repo_url?.trim() || '';
  const ref = source.spec_repo_ref?.trim() || '';
  const { data, isFetching, error } = useQuery({
    queryKey: ['release-templates', repo, ref, source.spec_repo_credential, source.release],
    queryFn: async () => (await releasesAPI.templates({ ...source, spec_repo_url: repo, spec_repo_ref: ref })).data,
    enabled: !!repo,
    retry: false,
    staleTime: 30000,
  });
  const templates = repo ? data?.templates || [] : [PYTHON];
  const selected = templates.find((t) => t.key === value) || (templates.length === 1 ? templates[0] : null);

  let hint = selected?.description;
  if (isFetching) hint = 'Loading templates from the release resources…';
  else if (error) hint = apiErrorMessage(error);
  else if (repo && data && templates.length === 0) {
    hint = 'No reqpm.yaml in the release resources; only the spec is used.';
  }

  return (
    <>
      <label className="block text-sm text-gray-300">
        <span className="block font-medium mb-1">Template</span>
        <select className={inputClass} value={selected?.key || ''} disabled={disabled || templates.length < 2}
          onChange={(e) => onChange({ spec_template: e.target.value, template_parameters: {} })}>
          {!selected && <option value="">{templates.length ? 'Select a template…' : 'None'}</option>}
          {templates.map((t) => (
            <option key={t.key} value={t.key}>{t.label}</option>
          ))}
        </select>
        {hint && <span className={`block text-xs mt-1 ${error ? 'text-red-400' : 'text-gray-500'}`}>{hint}</span>}
        {selected?.requires_network && (
          <span className="block text-xs mt-1 text-yellow-400">This template needs network access during the build.</span>
        )}
      </label>
      {selected?.parameters.map((parameter) => (
        <label key={parameter.name} className="block text-sm text-gray-300">
          <span className="block font-medium mb-1">{parameter.label}</span>
          <input className={inputClass} value={parameters?.[parameter.name] || ''} disabled={disabled}
            placeholder={parameter.default}
            onChange={(e) => onChange({
              spec_template: selected.key,
              template_parameters: { ...parameters, [parameter.name]: e.target.value },
            })} />
          {parameter.help && <span className="block text-xs mt-1 text-gray-500">{parameter.help}</span>}
        </label>
      ))}
    </>
  );
}
