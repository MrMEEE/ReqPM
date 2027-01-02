import { useState, useEffect } from 'react';
import { Server, Plus, Trash2 } from 'lucide-react';
import { buildersAPI } from '../lib/api';
import ConfirmDialog from './ConfirmDialog';

export default function BuildMachines() {
  const [builders, setBuilders] = useState([]);
  const [supported, setSupported] = useState(true);
  const [name, setName] = useState('');
  const [created, setCreated] = useState(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState(null);
  const [builderToRemove, setBuilderToRemove] = useState(null);

  const load = async () => {
    try {
      const response = await buildersAPI.list();
      setBuilders(response.data);
    } catch (err) {
      console.error('Failed to load build machines:', err);
    }
  };

  useEffect(() => {
    load();
    buildersAPI.info()
      .then((response) => setSupported(response.data.supported))
      .catch(() => {});
    const interval = setInterval(load, 5000);
    return () => clearInterval(interval);
  }, []);

  const run = async (action) => {
    setError(null);
    setBusy(true);
    try {
      await action();
      await load();
    } catch (err) {
      setError(err.response?.data?.name?.[0] || err.response?.data?.detail || 'The request failed');
    } finally {
      setBusy(false);
    }
  };

  const add = (event) => {
    event.preventDefault();
    run(async () => {
      const response = await buildersAPI.create(name.trim());
      setCreated(response.data);
      setName('');
    });
  };

  const remove = (builder) => {
    run(async () => {
      await buildersAPI.delete(builder.id);
      if (created?.id === builder.id) setCreated(null);
    });
  };

  return (
    <div className="bg-gray-800 rounded-lg shadow-lg p-6 border border-gray-700">
      <div className="flex items-center space-x-2 mb-2">
        <Server className="text-orange-400" size={24} />
        <h2 className="text-xl font-semibold text-white">Build Machines</h2>
      </div>
      <p className="text-sm text-gray-400 mb-4">
        Other machines can take builds in addition to the build pods. They need Python 3 and podman,
        and run builds in the same image as this server.
      </p>

      {!supported && (
        <p className="text-sm text-yellow-300 mb-4">
          Remote builds are not available: they need an OpenShift deployment with BUILDER_REGISTRY set.
        </p>
      )}
      {error && <p className="text-sm text-red-300 mb-4">{error}</p>}

      {builders.length > 0 && (
        <div className="overflow-x-auto mb-4">
          <table className="w-full text-sm text-left">
            <thead className="text-gray-400">
              <tr>
                <th className="py-2 pr-4 font-medium">Name</th>
                <th className="py-2 pr-4 font-medium">Status</th>
                <th className="py-2 pr-4 font-medium">Builds</th>
                <th className="py-2 pr-4 font-medium">Host</th>
                <th className="py-2 pr-4 font-medium">Last seen</th>
                <th className="py-2 font-medium text-right">Actions</th>
              </tr>
            </thead>
            <tbody className="text-gray-200">
              {builders.map((builder) => (
                <tr key={builder.id} className="border-t border-gray-700">
                  <td className="py-2 pr-4">{builder.name}</td>
                  <td className="py-2 pr-4">
                    {!builder.enabled ? <span className="text-yellow-300">Disabled</span>
                      : builder.online ? <span className="text-green-400">Online</span>
                        : <span className="text-gray-500">Offline</span>}
                  </td>
                  <td className="py-2 pr-4">
                    {builder.running.length} / {builder.online ? builder.slots : 0}
                  </td>
                  <td className="py-2 pr-4">{builder.hostname || '—'}</td>
                  <td className="py-2 pr-4">
                    {builder.last_seen_at ? new Date(builder.last_seen_at).toLocaleString() : 'Never'}
                  </td>
                  <td className="py-2 text-right whitespace-nowrap">
                    <button
                      type="button"
                      onClick={() => run(() => buildersAPI.update(builder.id, { enabled: !builder.enabled }))}
                      disabled={busy}
                      className="px-3 py-1 mr-2 bg-gray-700 hover:bg-gray-600 rounded-lg disabled:opacity-50"
                    >
                      {builder.enabled ? 'Disable' : 'Enable'}
                    </button>
                    <button
                      type="button"
                      onClick={() => setBuilderToRemove(builder)}
                      disabled={busy}
                      title="Remove"
                      className="p-1 text-red-400 hover:text-red-300 align-middle disabled:opacity-50"
                    >
                      <Trash2 size={16} />
                    </button>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}

      <form onSubmit={add} className="flex flex-wrap gap-2">
        <input
          type="text"
          value={name}
          onChange={(e) => setName(e.target.value)}
          maxLength={100}
          placeholder="Name of the new machine"
          aria-label="Name of the new machine"
          className="flex-1 min-w-48 px-4 py-2 bg-gray-700 border border-gray-600 rounded-lg text-white placeholder-gray-400 focus:outline-none focus:border-blue-500"
        />
        <button
          type="submit"
          disabled={busy || !name.trim()}
          className="flex items-center space-x-2 px-4 py-2 bg-blue-600 hover:bg-blue-700 text-white rounded-lg disabled:opacity-50"
        >
          <Plus size={16} />
          <span>Add machine</span>
        </button>
      </form>

      {created && (
        <div className="mt-4 p-4 rounded-lg bg-gray-900/60 border border-orange-500/60 text-sm">
          <p className="text-gray-300 mb-2">
            Token for <strong>{created.name}</strong>. Copy it now; it is not shown again.
          </p>
          <code className="block break-all text-orange-200 mb-3">{created.token}</code>
          <p className="text-gray-300 mb-2">On the machine, in a ReqPM checkout:</p>
          <code className="block break-all text-gray-100">
            ./reqpm.sh start-builders -b 2 -s {window.location.origin} -t {created.token}
          </code>
          <p className="text-gray-400 mt-2">
            With a self-signed certificate, add <code>--ca &lt;file&gt;</code>.
          </p>
        </div>
      )}
      <ConfirmDialog
        isOpen={!!builderToRemove}
        onClose={() => setBuilderToRemove(null)}
        onConfirm={() => remove(builderToRemove)}
        title="Remove build machine"
        message={`Remove build machine "${builderToRemove?.name}"? Its token stops working.`}
        confirmText="Remove"
      />
    </div>
  );
}
