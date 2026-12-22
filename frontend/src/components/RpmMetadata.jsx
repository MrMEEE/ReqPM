export default function RpmMetadata({ rpms, error }) {
  return (
    <section className="bg-gray-800 shadow rounded-lg p-6 border border-gray-700">
      <h2 className="text-lg font-semibold text-white mb-4">Built RPM contents</h2>
      {error && <p className="text-red-300 text-sm mb-3">{error}</p>}
      {!rpms?.length && !error && (
        <p className="text-gray-400 text-sm">No RPM metadata recorded. Build the package to collect it.</p>
      )}
      {rpms?.map((rpm) => (
        <details key={rpm.filename} className="border-t border-gray-700 py-3">
          <summary className="cursor-pointer text-gray-200 font-medium break-all">{rpm.name}</summary>
          {[
            ['Files', rpm.files],
            ['Runtime requirements', rpm.requires],
            ['Provides', rpm.provides],
          ].map(([label, items]) => (
            <details key={label} className="mt-3 ml-3">
              <summary className="cursor-pointer text-gray-300 text-sm">{label} ({items.length})</summary>
              <pre className="mt-2 p-3 max-h-72 overflow-auto bg-gray-900 rounded text-xs text-gray-300 whitespace-pre-wrap break-all">
                {items.join('\n') || 'None'}
              </pre>
            </details>
          ))}
        </details>
      ))}
    </section>
  );
}
