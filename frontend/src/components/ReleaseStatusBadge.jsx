import { Loader } from 'lucide-react';

const RELEASE_STATUS = {
  draft: { color: 'bg-gray-700 text-gray-200', label: 'Draft' },
  preparing: { color: 'bg-blue-900/60 text-blue-200', label: 'Preparing' },
  building: { color: 'bg-yellow-900/60 text-yellow-200', label: 'Building' },
  completed: { color: 'bg-green-900/60 text-green-200', label: 'Completed' },
  failed: { color: 'bg-red-900/60 text-red-200', label: 'Failed' },
  cancelled: { color: 'bg-gray-700 text-gray-300', label: 'Cancelled' },
};

export function ReleaseStatusBadge({ status }) {
  const config = RELEASE_STATUS[status] || RELEASE_STATUS.draft;
  return (
    <span className={`inline-flex items-center gap-1 px-2.5 py-0.5 rounded-full text-xs font-medium ${config.color}`}>
      {(status === 'preparing' || status === 'building') && <Loader className="h-3 w-3 animate-spin" />}
      {config.label}
    </span>
  );
}
