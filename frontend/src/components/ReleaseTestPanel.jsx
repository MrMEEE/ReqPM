export default function ReleaseTestPanel({ test }) {
  if (!test) return null;
  return (
    <section className="bg-gray-800 rounded-lg p-5 border border-gray-700 space-y-3">
      <h2 className="text-lg font-semibold text-white">Release installation test</h2>
      <p className="text-sm text-gray-300">
        Build {test.build} · {test.status.replaceAll('_', ' ')} · {test.status_message}
      </p>
      <pre aria-label="Release test log"
        className="bg-gray-950 rounded p-3 max-h-96 overflow-auto whitespace-pre-wrap text-xs text-gray-300">
        {test.log || 'Waiting for the test worker…'}
      </pre>
    </section>
  );
}
