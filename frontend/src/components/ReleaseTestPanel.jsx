import { useState } from 'react';
import { ExternalLink } from 'lucide-react';

export default function ReleaseTestPanel({ test }) {
  const [showPassword, setShowPassword] = useState(false);
  if (!test) return null;
  return (
    <section className="bg-gray-800 rounded-lg p-5 border border-gray-700 space-y-3">
      <h2 className="text-lg font-semibold text-white">Release installation test</h2>
      <p className="text-sm text-gray-300">
        Build {test.build} · {test.status.replaceAll('_', ' ')} · {test.status_message}
      </p>
      {test.web_url && (
        <div className="space-y-2 text-sm text-gray-300">
          <a href={test.web_url} target="_blank" rel="noopener noreferrer"
            className="inline-flex items-center gap-2 text-indigo-300 underline">
            <ExternalLink className="h-4 w-4" /> Open test web interface
          </a>
          <p>The test uses a self-signed HTTPS certificate. Accept it for this temporary test only.</p>
          <div className="flex flex-wrap items-center gap-2">
            <span>Username: {test.login_username}</span>
            <label>
              Password:{' '}
              <input aria-label="Temporary test password" readOnly
                type={showPassword ? 'text' : 'password'} value={test.login_password || ''}
                className="bg-gray-900 border border-gray-600 rounded px-2 py-1" />
            </label>
            <button type="button" className="text-indigo-300"
              onClick={() => setShowPassword((old) => !old)}>
              {showPassword ? 'Hide' : 'Show'} password
            </button>
          </div>
          <p className="text-xs text-gray-400">
            This temporary instance is reachable on the network; do not expose it
            to untrusted networks. Stop Test removes the test and its credentials.
          </p>
        </div>
      )}
      <pre aria-label="Release test log"
        className="bg-gray-950 rounded p-3 max-h-96 overflow-auto whitespace-pre-wrap text-xs text-gray-300">
        {test.log || 'Waiting for the test worker…'}
      </pre>
    </section>
  );
}
