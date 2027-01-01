import { useEffect, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import { useQuery } from '@tanstack/react-query';
import { ChevronDown, Cpu, Server } from 'lucide-react';
import { buildersAPI } from '../lib/api';

// Fixed to the viewport, so tables and scroll areas cannot clip the menu; it opens towards the free space.
function menuPosition(button, entries) {
  const rect = button.getBoundingClientRect();
  const height = 40 + 34 * entries;
  return {
    minWidth: Math.max(rect.width, 160),
    ...(rect.left + rect.width / 2 < window.innerWidth / 2
      ? { left: rect.left } : { right: window.innerWidth - rect.right }),
    ...(rect.bottom + height > window.innerHeight && rect.top > height
      ? { bottom: window.innerHeight - rect.top + 4 } : { top: rect.bottom + 4 }),
  };
}

// A build button; with builders connected it gains a second part that opens the list of build destinations.
export default function BuildButton({ children, onBuild, disabled, className, title }) {
  const { data: builders, isError } = useQuery({
    queryKey: ['connected-builders'],
    queryFn: async () => (await buildersAPI.connected()).data,
    refetchInterval: 15000,
    retry: false,
  });
  const [menu, setMenu] = useState(null);
  const group = useRef(null);
  const toggle = useRef(null);
  const split = builders?.length > 0;
  const open = menu !== null;
  const entries = (builders?.length || 0) + 1;

  useEffect(() => {
    if (!open) return undefined;
    const close = () => setMenu(null);
    const onKey = (event) => event.key === 'Escape' && close();
    const onPointer = (event) => {
      if (!toggle.current?.contains(event.target) && !event.target.closest?.('[data-build-menu]')) close();
    };
    // Pages scroll on their own (live logs), so the menu follows its button rather than closing.
    const follow = () => setMenu((shown) => {
      const moved = shown && group.current ? menuPosition(group.current, entries) : shown;
      return JSON.stringify(moved) === JSON.stringify(shown) ? shown : moved;
    });
    document.addEventListener('mousedown', onPointer);
    document.addEventListener('keydown', onKey);
    window.addEventListener('resize', follow);
    window.addEventListener('scroll', follow, true);
    return () => {
      document.removeEventListener('mousedown', onPointer);
      document.removeEventListener('keydown', onKey);
      window.removeEventListener('resize', follow);
      window.removeEventListener('scroll', follow, true);
    };
  }, [open, entries]);

  const destinations = split
    ? [{ value: 'reqpm', name: 'ReqPM', icon: <Server className="h-4 w-4 text-indigo-300" /> },
      ...builders.map((builder) => ({
        value: `builder:${builder.id}`, name: builder.name, icon: <Cpu className="h-4 w-4 text-indigo-300" />,
      }))]
    : [];

  return (
    <span className="inline-flex items-center gap-1" onClick={(event) => event.stopPropagation()}>
      <span ref={group} className="inline-flex items-stretch">
        <button
          type="button"
          onClick={() => onBuild('auto')}
          disabled={disabled}
          title={title}
          className={`${className} ${split ? 'rounded-r-none!' : ''}`}
        >
          {children}
        </button>
        {split && (
          <button
            ref={toggle}
            type="button"
            onClick={() => setMenu(open ? null : menuPosition(group.current, entries))}
            disabled={disabled}
            title="Choose where to build"
            aria-label="Choose build destination"
            aria-haspopup="menu"
            aria-expanded={open}
            className={`${className} rounded-l-none! px-1.5! border-l border-white/30 brightness-90`}
          >
            <ChevronDown className={`h-3.5 w-3.5 transition-transform ${open ? 'rotate-180' : ''}`} />
          </button>
        )}
      </span>
      {open && split && createPortal(
        <div
          data-build-menu
          role="menu"
          style={menu}
          onClick={(event) => event.stopPropagation()}
          className="fixed z-50 py-1 rounded-lg border border-gray-600 bg-gray-800 text-sm text-gray-100 shadow-xl"
        >
          <div className="px-3 py-1 text-xs text-gray-400">Build on</div>
          {destinations.map(({ value, name, icon }) => (
            <button
              key={value}
              type="button"
              role="menuitem"
              onClick={() => {
                setMenu(null);
                onBuild(value);
              }}
              className="flex w-full items-center gap-2 px-3 py-1.5 text-left whitespace-nowrap hover:bg-gray-700"
            >
              {icon} {name}
            </button>
          ))}
        </div>,
        document.body,
      )}
      {isError && <span className="text-xs text-red-400">Builders unavailable</span>}
    </span>
  );
}
