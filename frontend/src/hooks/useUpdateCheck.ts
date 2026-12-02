import { useCallback, useEffect, useState } from 'react';
import { UPDATE_CHECK_INTERVAL_MS, updateService, type UpdateInfo } from '@/services/updateService';

export function useUpdateCheck() {
  const [updateInfo, setUpdateInfo] = useState<UpdateInfo | null>(null);
  const [error, setError] = useState<string | null>(null);
  useEffect(() => updateService.subscribe(setUpdateInfo), []);
  const checkForUpdates = useCallback(async (force = false) => {
    setError(null);
    try { await updateService.checkForUpdates(force); }
    catch (reason) { setError('Could not check for updates. ' + String(reason)); }
  }, []);
  const checkOnOpen = useCallback(async () => {
    setError(null);
    try { await updateService.checkOnOpen(); }
    catch (reason) { setError('Could not check for updates. ' + String(reason)); }
  }, []);
  useEffect(() => {
    void updateService.getStatus().catch(() => {});
    const resumed = () => { void checkOnOpen(); };
    const first = window.setTimeout(resumed, 3_000);
    const periodic = window.setInterval(resumed, UPDATE_CHECK_INTERVAL_MS);
    window.addEventListener('focus', resumed);
    window.addEventListener('online', resumed);
    window.addEventListener('oats-main-window-opened', resumed);
    return () => {
      window.clearTimeout(first); window.clearInterval(periodic);
      window.removeEventListener('focus', resumed); window.removeEventListener('online', resumed);
      window.removeEventListener('oats-main-window-opened', resumed);
    };
  }, [checkOnOpen]);
  return { updateInfo, isChecking: updateInfo?.state === 'checking', error, checkForUpdates };
}
