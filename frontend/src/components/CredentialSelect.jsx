import { useQuery } from '@tanstack/react-query';
import { Link } from 'react-router-dom';
import { credentialsAPI } from '../lib/api';

export default function CredentialSelect({ value, onChange, disabled, label = 'Credential', className = '' }) {
  const { data: credentials = [] } = useQuery({
    queryKey: ['credentials'],
    queryFn: async () => (await credentialsAPI.list()).data,
  });
  const foreign = value && !credentials.some((item) => item.id === Number(value));

  return (
    <label className="block">
      <span className="block text-sm font-medium text-gray-300 mb-1">{label}</span>
      <select
        className={className || 'w-full px-3 py-2 bg-gray-900 border border-gray-600 rounded-lg text-gray-200'}
        value={value || ''}
        disabled={disabled}
        onChange={(event) => onChange(event.target.value ? Number(event.target.value) : null)}
      >
        <option value="">None (public repository)</option>
        {foreign && <option value={value}>Another user&apos;s credential</option>}
        {credentials.map((item) => (
          <option key={item.id} value={item.id}>
            {item.name} ({item.type === 'ssh' ? 'SSH key' : `API token for ${item.host}`})
          </option>
        ))}
      </select>
      <Link to="/credentials" className="text-xs text-indigo-300 hover:text-indigo-200">
        Manage credentials
      </Link>
    </label>
  );
}
