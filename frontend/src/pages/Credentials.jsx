import { useState } from 'react';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { Copy, KeyRound, Trash2 } from 'lucide-react';
import { credentialsAPI } from '../lib/api';
import ConfirmDialog from '../components/ConfirmDialog';
import { useToast } from '../contexts/ToastContext';
import { apiErrorMessage } from '../lib/apiError';

const EMPTY = { name: '', type: 'ssh', secret: '', host: 'github.com', username: '', importKey: false };

const inputClass =
  'w-full px-3 py-2 bg-gray-900 border border-gray-600 rounded-lg text-gray-200 placeholder-gray-500';

export default function Credentials() {
  const [form, setForm] = useState(EMPTY);
  const [toDelete, setToDelete] = useState(null);
  const toast = useToast();
  const queryClient = useQueryClient();
  const refresh = () => queryClient.invalidateQueries({ queryKey: ['credentials'] });

  const { data: credentials = [], isLoading, error } = useQuery({
    queryKey: ['credentials'],
    queryFn: async () => (await credentialsAPI.list()).data,
  });

  const createMutation = useMutation({
    mutationFn: ({ name, type, secret, host, username, importKey }) => credentialsAPI.create(
      type === 'ssh'
        ? { name, type, secret: importKey ? secret : '' }
        : { name, type, secret, host, username },
    ),
    onSuccess: () => {
      toast.success('Credential saved');
      setForm(EMPTY);
      refresh();
    },
    onError: (err) => toast.error(apiErrorMessage(err)),
  });

  const deleteMutation = useMutation({
    mutationFn: (id) => credentialsAPI.delete(id),
    onSuccess: refresh,
    onError: (err) => toast.error(apiErrorMessage(err)),
  });

  const set = (key) => (event) => setForm((old) => ({
    ...old,
    [key]: event.target.type === 'checkbox' ? event.target.checked : event.target.value,
  }));

  const copy = async (text) => {
    try {
      await navigator.clipboard.writeText(text);
      toast.success('Public key copied');
    } catch {
      toast.error('Could not copy; select the key and copy it manually');
    }
  };

  return (
    <div className="space-y-6">
      <div>
        <h1 className="text-2xl font-bold text-white flex items-center gap-3">
          <KeyRound className="h-7 w-7" /> Credentials
        </h1>
        <p className="text-sm text-gray-400 mt-1">
          SSH keys and API tokens for private Git repositories. Only you can see and select yours.
          Secrets are stored encrypted and cannot be read back.
        </p>
      </div>

      <form
        onSubmit={(event) => { event.preventDefault(); createMutation.mutate(form); }}
        className="bg-gray-800 rounded-lg p-6 border border-gray-700 space-y-4"
      >
        <h2 className="text-lg font-semibold text-white">New credential</h2>
        <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
          <label className="block text-sm text-gray-300">
            Name
            <input className={inputClass} value={form.name} onChange={set('name')} required maxLength={100} />
          </label>
          <label className="block text-sm text-gray-300">
            Type
            <select className={inputClass} value={form.type}
              onChange={(event) => setForm((old) => ({ ...old, type: event.target.value, secret: '' }))}>
              <option value="ssh">SSH key (git@host:org/repo.git)</option>
              <option value="token">API token (https://host/org/repo.git)</option>
            </select>
          </label>
        </div>

        {form.type === 'ssh' ? (
          <>
            <label className="flex items-center gap-2 text-sm text-gray-300">
              <input type="checkbox" checked={form.importKey} onChange={set('importKey')} />
              Paste an existing private key instead of generating one
            </label>
            {form.importKey && (
              <label className="block text-sm text-gray-300">
                Private key (without passphrase)
                <textarea className={`${inputClass} font-mono text-xs`} rows={6} required
                  value={form.secret} onChange={set('secret')} spellCheck={false}
                  placeholder="-----BEGIN OPENSSH PRIVATE KEY-----" />
              </label>
            )}
          </>
        ) : (
          <div className="grid grid-cols-1 md:grid-cols-3 gap-4">
            <label className="block text-sm text-gray-300">
              Token
              <input className={inputClass} type="password" autoComplete="new-password" required
                value={form.secret} onChange={set('secret')} />
            </label>
            <label className="block text-sm text-gray-300">
              Host
              <input className={inputClass} value={form.host} onChange={set('host')} required />
              <span className="text-xs text-gray-500">The token is only ever sent to this host.</span>
            </label>
            <label className="block text-sm text-gray-300">
              Username (optional)
              <input className={inputClass} value={form.username} onChange={set('username')}
                autoComplete="off" placeholder="x-access-token" />
            </label>
          </div>
        )}

        <button type="submit" disabled={createMutation.isPending}
          className="px-4 py-2 rounded-lg bg-indigo-600 text-white hover:bg-indigo-500 disabled:opacity-50">
          {form.type === 'ssh' && !form.importKey ? 'Generate SSH key' : 'Save credential'}
        </button>
      </form>

      {isLoading && <p className="text-gray-400">Loading…</p>}
      {error && <p className="text-red-300">{apiErrorMessage(error)}</p>}
      {!isLoading && !error && credentials.length === 0 && <p className="text-gray-500">No credentials yet.</p>}

      {credentials.map((item) => (
        <div key={item.id} className="bg-gray-800 rounded-lg p-5 border border-gray-700 space-y-2">
          <div className="flex items-start justify-between gap-4">
            <div>
              <h3 className="text-white font-semibold">{item.name}</h3>
              <p className="text-sm text-gray-400">
                {item.type === 'ssh' ? 'SSH key' : `API token for ${item.host}`}
                {item.used_by.length > 0 && ` · used by ${item.used_by.join(', ')}`}
              </p>
            </div>
            <button type="button" onClick={() => setToDelete(item)} title="Delete"
              className="p-2 text-gray-400 hover:text-red-400">
              <Trash2 className="h-4 w-4" />
            </button>
          </div>
          {item.public_key && (
            <div>
              <p className="text-xs text-gray-500">
                Public key. Add it to the repository (GitHub: Settings → Deploy keys) or to your account.
              </p>
              <div className="flex gap-2">
                <code className="flex-1 bg-gray-900 rounded p-2 text-xs text-gray-300 break-all">{item.public_key}</code>
                <button type="button" onClick={() => copy(item.public_key)} title="Copy public key"
                  className="p-2 text-gray-400 hover:text-white">
                  <Copy className="h-4 w-4" />
                </button>
              </div>
            </div>
          )}
        </div>
      ))}

      <ConfirmDialog
        isOpen={!!toDelete}
        onClose={() => setToDelete(null)}
        onConfirm={() => { deleteMutation.mutate(toDelete.id); setToDelete(null); }}
        title="Delete credential"
        message={toDelete?.used_by.length
          ? `"${toDelete.name}" is used by ${toDelete.used_by.join(', ')}. Delete it anyway?`
          : `Delete "${toDelete?.name}"?`}
        confirmText="Delete"
      />
    </div>
  );
}
