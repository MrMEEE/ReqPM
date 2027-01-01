import { useQuery } from '@tanstack/react-query';
import { buildersAPI } from '../lib/api';

export default function BuildButton({ children, onBuild, disabled, className, title }) {
  const { data: builders, isError } = useQuery({
    queryKey: ['connected-builders'],
    queryFn: async () => (await buildersAPI.connected()).data,
    refetchInterval: 15000,
    retry: false,
  });

  return (
    <span className="inline-flex items-center gap-1" onClick={(event) => event.stopPropagation()}>
      <button type="button" onClick={() => onBuild('auto')} disabled={disabled} className={className} title={title}>
        {children}
      </button>
      {builders?.length > 0 && (
        <select
          aria-label="Choose build destination"
          value=""
          disabled={disabled}
          onChange={(event) => {
            if (event.target.value) onBuild(event.target.value);
          }}
          className="w-7 py-1 bg-gray-700 text-gray-100 rounded disabled:opacity-50"
        >
          <option value="">Build destination</option>
          <option value="reqpm">ReqPM</option>
          {builders.map((builder) => (
            <option key={builder.id} value={`builder:${builder.id}`}>{builder.name}</option>
          ))}
        </select>
      )}
      {isError && <span className="text-xs text-red-400">Builders unavailable</span>}
    </span>
  );
}
