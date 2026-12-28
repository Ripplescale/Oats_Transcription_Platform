'use client';

import { useCallback, useEffect, useRef, useState } from 'react';
import { invoke } from '@tauri-apps/api/core';
import { Switch } from '@/components/ui/switch';

const macBuild = process.env.NEXT_PUBLIC_OATS_MAC === '1';
type TrelisStartupState = { enabled: boolean; supported: boolean } & (
  | { platform?: 'windows' }
  | { platform: 'macos'; needsApproval: boolean; ready: boolean; busy: boolean; missingApp: boolean;
      paused?: boolean; waitingForHelper?: boolean; inApp?: 'loading' | 'ready' | null }
);

export function TrelisStartup() {
  const [state, setState] = useState<TrelisStartupState | null>(null);
  const [saving, setSaving] = useState(false);
  const [readingError, setReadingError] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const request = useRef(0);
  const changing = useRef(false);
  const mac = state?.platform === 'macos' ? state : null;
  const requested = !!(state?.enabled || mac?.needsApproval);
  const showProgress = requested || !!mac?.inApp;
  const available = !!state?.supported && !mac?.missingApp;

  const refresh = useCallback(async () => {
    if (changing.current) return;
    const id = ++request.current;
    try {
      const next = await invoke<TrelisStartupState>('get_trelis_startup');
      if (id !== request.current) return;
      setState(next);
      setReadingError(null);
    } catch (reason) {
      if (id === request.current) setReadingError(String(reason));
    }
  }, []);

  useEffect(() => {
    if (!macBuild && !navigator.userAgent.includes('Windows')) return;
    void refresh();
    if (macBuild) window.addEventListener('focus', refresh);
    return () => {
      ++request.current;
      if (macBuild) window.removeEventListener('focus', refresh);
    };
  }, [refresh]);

  useEffect(() => {
    if (!macBuild || !showProgress) return;
    let active = true;
    let timer: number;
    const poll = async () => {
      await refresh();
      if (active) timer = window.setTimeout(poll, 5000);
    };
    timer = window.setTimeout(poll, 5000);
    return () => { active = false; window.clearTimeout(timer); };
  }, [refresh, showProgress]);

  async function change(enabled: boolean) {
    if (changing.current || !state || (enabled && !available)) return;
    // A focus or timer read started before this change must not undo it.
    const id = ++request.current;
    changing.current = true;
    setSaving(true);
    setError(null);
    try {
      const next = await invoke<TrelisStartupState>('set_trelis_startup', { enabled });
      if (id === request.current) {
        setState(next);
        setReadingError(null);
      }
    } catch (reason) {
      if (id === request.current) setError(String(reason));
    } finally {
      changing.current = false;
      if (id === request.current) setSaving(false);
    }
  }

  async function openLoginItems() {
    const id = request.current;
    setError(null);
    try { await invoke('open_trelis_login_items'); }
    catch (reason) { if (id === request.current) setError(String(reason)); }
  }

  if (!state && !error && !readingError) return null;
  return <section className="mb-5 rounded-xl bg-[var(--xx-canvas)] p-4">
    <div className="flex items-center justify-between gap-4">
      <label className="text-sm font-medium" htmlFor="trelis-startup">Keep Trelis ready in the background</label>
      {state && <Switch id="trelis-startup" aria-describedby="trelis-startup-detail"
        checked={requested} disabled={saving || (!available && !requested)}
        onCheckedChange={change} />}
    </div>
    {state && <p id="trelis-startup-detail" className="mt-2 text-xs leading-5 text-[var(--xx-muted)]">
      {macBuild ? mac?.missingApp
        ? 'Install Oats in Applications and reopen it from there to enable background startup.'
        : !mac?.supported
          ? 'Background startup requires Apple silicon and the full multilingual Trelis speech setup.'
          : 'Opening Oats prepares Trelis for the first meeting. Turn this on to start when you sign in to your Mac and stay ready after you quit Oats. It uses memory without opening a window or recording audio.'
      : state.supported
        ? 'Trelis starts at Windows sign-in and reloads after meetings and when you quit Oats. While waiting, it uses GPU memory without opening an Oats window or recording audio. Turn this off to stop background starts.'
        : 'Keeping Trelis ready in the background requires a compatible GPU setup.'}
    </p>}
    {mac?.inApp && !requested && <p role="status" className="mt-2 text-xs">
      {mac.inApp === 'ready' ? 'Trelis is ready for the first meeting while Oats is open.' : 'Preparing Trelis for the first meeting…'}
    </p>}
    {mac && requested && !mac.missingApp && <div className="mt-2 text-xs leading-5">
      {mac.needsApproval ? <>
        <p role="status">Allow Oats to run in the background in System Settings → Login Items.</p>
        <button type="button" className="font-medium text-[var(--xx-accent)] underline" disabled={saving}
          onClick={openLoginItems}>Open Login Items</button>
      </> : available && <p role="status">{mac.busy ? 'Trelis is in use.'
        : mac.ready ? 'Trelis is ready for your next meeting.'
        : mac.paused ? 'Background preparation is paused. You can still start a meeting.'
        : mac.waitingForHelper ? 'Waiting for the Mac background helper. You can still start a meeting.'
        : 'Preparing Trelis…'}</p>}
    </div>}
    {(error || readingError) && <p role="alert" className="mt-2 text-xs text-red-700">{error || readingError}</p>}
  </section>;
}
