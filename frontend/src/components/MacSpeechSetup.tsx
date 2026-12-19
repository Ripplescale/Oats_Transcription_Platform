'use client';

import { useEffect, useState } from 'react';
import { invoke } from '@tauri-apps/api/core';
import { Button } from '@/components/ui/button';

type Status = { running: boolean; ready: boolean; multilingual: boolean; error: string | null };

export const macBuild = process.env.NEXT_PUBLIC_OATS_MAC === '1';

export function MacSpeechSetup({ onReady }: { onReady?: () => void }) {
  const [status, setStatus] = useState<Status>();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [extra, setExtra] = useState(false);
  useEffect(() => {
    if (!macBuild) return;
    let active = true;
    let timer: number | undefined;
    const check = async () => {
      try {
        const next = await invoke<Status>('mac_setup_status');
        if (!active) return;
        setStatus(next);
        if (next?.running) timer = window.setTimeout(check, 3000);
      } catch (reason) { if (active) setError(String(reason)); }
    };
    void check();
    return () => { active = false; window.clearTimeout(timer); };
  }, []);

  if (!macBuild) return null;
  const running = status?.running || busy;
  const ready = status?.ready;
  const install = async () => {
    setBusy(true);
    setError('');
    try {
      await invoke('install_mac_speech', { multilingual: ready || extra });
      setStatus(await invoke<Status>('mac_setup_status'));
      onReady?.();
    } catch (reason) { setError(String(reason)); }
    finally { setBusy(false); }
  };
  return <section className="space-y-3 rounded-xl border border-[var(--xx-border)] bg-[var(--xx-paper)] p-4 text-sm">
    <h2 className="font-medium">Speech recognition on this Mac</h2>
    <p>{ready ? 'Live transcription is ready.' : 'Install live transcription for English, Hindi, Hinglish and 26 more languages. Allow about 10 GB of free space.'} Choose English for faster live calls. Hindi, Hinglish and other languages use a larger model and can take longer. Your audio stays on this Mac.</p>
    <p>Allow microphone and system audio access when macOS asks. To change access later, open System Settings → Privacy &amp; Security.</p>
    {!ready && <label className="flex items-start gap-2">
      <input type="checkbox" checked={extra} disabled={running} onChange={event => setExtra(event.target.checked)} />
      Include IndicConformer for 21 more languages after recording (about 4 GB extra).
    </label>}
    {ready && status?.multilingual ? <p>All language packs are installed.</p> :
      <Button disabled={!status || running} onClick={() => void install()}>{running ? 'Installing…' : ready ? 'Install 21 more languages' : 'Download and set up speech'}</Button>}
    <p role="status" className="text-xs text-[var(--xx-muted)]">{running ?
      'Downloading and checking the speech files. Keep Oats open. This can take several minutes.' :
      'Setup needs an internet connection. Once installed, transcription works offline.'}</p>
    {(error || status?.error) && <p role="alert" className="break-words text-xs text-red-700">{error || status?.error}</p>}
  </section>;
}
