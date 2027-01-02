import { useEffect, useRef, useState } from 'react';
import { ChevronDown, Copy, ExternalLink, Play, Trash2 } from 'lucide-react';
import { useToast } from '../contexts/ToastContext';

export default function ReleaseTestButton({ test, disabled, onTest }) {
  const [open, setOpen] = useState(false);
  const [showPassword, setShowPassword] = useState(false);
  const group = useRef(null);
  const toggle = useRef(null);
  const toast = useToast();
  const active = !!test?.active;
  const available = active && test.status === 'ready';

  useEffect(() => {
    if (!open) return undefined;
    const onPointer = (event) => {
      if (!group.current?.contains(event.target)) setOpen(false);
    };
    const onKey = (event) => {
      if (event.key === 'Escape') {
        setOpen(false);
        toggle.current?.focus();
      }
    };
    document.addEventListener('mousedown', onPointer);
    document.addEventListener('keydown', onKey);
    return () => {
      document.removeEventListener('mousedown', onPointer);
      document.removeEventListener('keydown', onKey);
    };
  }, [open]);

  const copy = async (value, label) => {
    try {
      await navigator.clipboard.writeText(value);
      toast.success(`${label} copied`);
    } catch {
      toast.error(`Could not copy ${label.toLowerCase()}`);
    }
  };

  const buttonClass = 'flex items-center gap-2 px-3 py-2 rounded-lg bg-teal-700 text-white hover:bg-teal-600 disabled:opacity-50';
  return (
    <span ref={group} className="relative inline-flex items-stretch">
      <button type="button" onClick={() => onTest(active)} disabled={disabled}
        title={active ? 'Stop and remove the test instance' : "Start a test machine, install the release and run the template's test"}
        className={`${buttonClass} ${active ? 'rounded-r-none!' : ''}`}>
        {active ? <Trash2 className="h-4 w-4" /> : <Play className="h-4 w-4" />}
        {active ? 'Stop Test' : 'Test'}
      </button>
      {active && (
        <button ref={toggle} type="button" aria-label="Test instance details" aria-expanded={open}
          aria-controls="release-test-details" onClick={() => { setOpen(!open); setShowPassword(false); }}
          className={`${buttonClass} rounded-l-none! px-1.5! border-l border-white/30 brightness-90`}>
          <ChevronDown className={`h-3.5 w-3.5 transition-transform ${open ? 'rotate-180' : ''}`} />
        </button>
      )}
      {active && open && (
        <div id="release-test-details"
          className="absolute right-0 top-full z-50 mt-1 w-72 max-w-[90vw] rounded-lg border border-gray-600 bg-gray-800 p-3 text-sm text-gray-100 shadow-xl">
          {test.status === 'failed' || test.status === 'stopping' ? (
            <p className="text-gray-400">Test instance details are not available.</p>
          ) : !available ? (
            <p className="text-gray-400">Test instance details will be available when the test is ready.</p>
          ) : !test.web_url ? (
            <p className="text-gray-400">No test web interface link is available.</p>
          ) : (
            <div className="space-y-3">
              <div>
                <a href={test.web_url} target="_blank" rel="noopener noreferrer"
                  className="inline-flex items-center gap-2 text-indigo-300 underline">
                  <ExternalLink className="h-4 w-4" /> Open test instance
                </a>
                <button type="button" onClick={() => copy(test.web_url, 'Link')}
                  className="mt-1 flex items-center gap-2 text-indigo-300">
                  <Copy className="h-4 w-4" /> Copy link
                </button>
              </div>
              {test.login_password && (
                <div className="space-y-1">
                  <p>Username: {test.login_username}</p>
                  <label className="block">
                    Admin password:
                    <input aria-label="Test admin password" readOnly type={showPassword ? 'text' : 'password'}
                      value={test.login_password} className="mt-1 w-full rounded border border-gray-600 bg-gray-900 px-2 py-1" />
                  </label>
                  <div className="flex gap-4">
                    <button type="button" className="text-indigo-300"
                      onClick={() => setShowPassword(!showPassword)}>{showPassword ? 'Hide' : 'Show'}</button>
                    <button type="button" className="flex items-center gap-1 text-indigo-300"
                      onClick={() => copy(test.login_password, 'Admin password')}><Copy className="h-4 w-4" /> Copy</button>
                  </div>
                </div>
              )}
              <p className="text-xs text-gray-400">
                The HTTPS certificate is self-signed. Use this temporary instance only on trusted networks;
                Stop Test removes it and its credentials.
              </p>
            </div>
          )}
        </div>
      )}
    </span>
  );
}
