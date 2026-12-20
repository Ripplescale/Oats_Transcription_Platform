'use client';

import { useEffect, useState } from 'react';
import { invoke } from '@tauri-apps/api/core';
import { Switch } from '@/components/ui/switch';

type TrelisStartupState = { enabled: boolean; supported: boolean };

export function TrelisStartup() {
  const [state, setState] = useState<TrelisStartupState | null>(null);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    if (!navigator.userAgent.includes('Windows')) return;
    let active = true;
    invoke<TrelisStartupState>('get_trelis_startup').then(
      value => { if (active) setState(value); },
      reason => { if (active) setError(String(reason)); },
    );
    return () => { active = false; };
  }, []);

  async function change(enabled: boolean) {
    if (saving || !state || (enabled && !state.supported)) return;
    setSaving(true);
    setError(null);
    try {
      setState(await invoke<TrelisStartupState>('set_trelis_startup', { enabled }));
    } catch (reason) {
      setError(String(reason));
    } finally {
      setSaving(false);
    }
  }

  if (!state && !error) return null;
  return <section className="mb-5 rounded-xl bg-[var(--xx-canvas)] p-4">
    <div className="flex items-center justify-between gap-4">
      <label className="text-sm font-medium" htmlFor="trelis-startup">Keep Trelis ready in the background</label>
      {state && <Switch id="trelis-startup" aria-describedby="trelis-startup-detail"
        checked={state.enabled} disabled={saving || (!state.supported && !state.enabled)}
        onCheckedChange={change} />}
    </div>
    {state && <p id="trelis-startup-detail" className="mt-2 text-xs leading-5 text-[var(--xx-muted)]">
      {state.supported
        ? 'Trelis starts at Windows sign-in and reloads after meetings and when you quit Oats. While waiting, it uses GPU memory without opening an Oats window or recording audio. Turn this off to stop background starts.'
        : 'Keeping Trelis ready in the background requires a compatible GPU setup.'}
    </p>}
    {error && <p role="alert" className="mt-2 text-xs text-red-700">{error}</p>}
  </section>;
}
