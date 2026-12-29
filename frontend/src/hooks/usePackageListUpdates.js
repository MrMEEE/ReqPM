import { useEffect } from 'react';
import { useQueryClient } from '@tanstack/react-query';
import { updatePackageList } from '../lib/packageListCache';

export function usePackageListUpdates(projectIds) {
  const queryClient = useQueryClient();
  const projectsKey = [...new Set(projectIds)].sort().join(',');

  useEffect(() => {
    if (!projectsKey) return;
    let disposed = false;
    const sockets = new Set();
    const timers = new Set();
    const protocol = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
    const refresh = () => queryClient.invalidateQueries({ queryKey: ['packages'] });
    const connect = (id) => {
      if (disposed) return;
      const ws = new WebSocket(`${protocol}//${window.location.host}/ws/projects/${id}/`);
      sockets.add(ws);
      ws.onopen = refresh;
      ws.onmessage = (event) => {
        let data;
        try {
          data = JSON.parse(event.data);
        } catch (error) {
          console.error('Invalid package list update:', error);
          return;
        }
        if (data.type === 'package_update' && data.package?.id) {
          queryClient.setQueriesData({ queryKey: ['packages'] }, old => updatePackageList(old, data.package));
        } else if (data.type === 'project_update') {
          refresh();
        }
      };
      ws.onerror = (error) => console.error('Package list WebSocket error:', error);
      ws.onclose = () => {
        sockets.delete(ws);
        if (disposed) return;
        const timer = setTimeout(() => {
          timers.delete(timer);
          connect(id);
        }, 3000);
        timers.add(timer);
      };
    };
    projectsKey.split(',').forEach(connect);
    return () => {
      disposed = true;
      timers.forEach(clearTimeout);
      sockets.forEach(ws => ws.close());
    };
  }, [projectsKey, queryClient]);
}
