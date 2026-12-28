'use client';

import { useEffect, useRef, useState } from 'react';
import { invoke } from '@tauri-apps/api/core';
import { Button } from '@/components/ui/button';

type Status = { running: boolean; ready: boolean; english_ready: boolean; can_install_english: boolean; can_upgrade_trelis: boolean; multilingual: boolean; error: string | null };

export const macBuild = process.env.NEXT_PUBLIC_OATS_MAC === '1';

export function MacSpeechSetup({ onReady }: { onReady?: () => void }) {
  const [status, setStatus] = useState<Status>();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [extra, setExtra] = useState(false);
  const readyCallback = useRef(onReady);
  readyCallback.current = onReady;
  useEffect(() => {
    if (!macBuild) return;
    let active = true;
    let timer: number | undefined;
    let wasRunning = false;
    const check = async () => {
      try {
        const next = await invoke<Status>('mac_setup_status');
        if (!active) return;
        setStatus(next);
        if (next?.running) timer = window.setTimeout(check, 3000);
        else if (wasRunning && next && !next.error) {
          // Setup can finish after the user leaves Settings and returns.
          window.dispatchEvent(new Event('oats-speech-ready'));
          readyCallback.current?.();
        }
        wasRunning = !!next?.running;
      } catch (reason) { if (active) setError(String(reason)); }
    };
    void check();
    return () => { active = false; window.clearTimeout(timer); };
  }, []);

  if (!macBuild) return null;
  const running = status?.running || busy;
  const ready = status?.ready;
  const install = async (mode: 'english' | 'full' | 'languages' | 'upgrade') => {
    setBusy(true);
    setError('');
    try {
      const multilingual = mode === 'languages' || (mode === 'full' && extra)
        || (mode !== 'english' && !!status?.multilingual);
      await invoke('install_mac_speech', { englishOnly: mode === 'english', multilingual });
      window.dispatchEvent(new Event('oats-speech-ready'));
      setStatus(await invoke<Status>('mac_setup_status'));
      readyCallback.current?.();
    } catch (reason) { setError(String(reason)); }
    finally { setBusy(false); }
  };
  return <section className="mb-5 space-y-3 rounded-xl border border-[var(--xx-border)] bg-[var(--xx-paper)] p-4 text-sm">
    <h2 className="font-medium">Speech recognition on this Mac</h2>
    {status?.english_ready && <p className="font-medium">English calls and English dictation are ready. Choose English in Recording options.</p>}
    {status?.can_install_english && <div className="space-y-2">
      <p><strong>English calls and dictation</strong> use the small model included with this app. You can add other languages later.</p>
      <Button type="button" disabled={running} onClick={() => void install('english')}>Set up English calls</Button>
    </div>}
    {status?.can_upgrade_trelis && <div className="space-y-2">
      <p>Update Trelis to use Apple silicon for live transcription and background startup. Your installed languages stay available.</p>
      <Button type="button" disabled={running} onClick={() => void install('upgrade')}>Update Trelis for Apple silicon</Button>
    </div>}
    {!ready && !status?.can_upgrade_trelis ? <div className="space-y-2">
      <p><strong>Full setup</strong> adds multilingual dictation, saved recording versions and live transcription in Hindi, Hinglish and 26 other languages. Allow about 10 GB of free space. Other languages can take longer to transcribe.</p>
      <label className="flex items-start gap-2">
        <input type="checkbox" checked={extra} disabled={running} onChange={event => setExtra(event.target.checked)} />
        Include Tamil and 20 more Indian languages (about 4 GB extra).
      </label>
      <Button type="button" disabled={!status || running} onClick={() => void install('full')}>Download full speech setup</Button>
    </div> : status?.multilingual ? <p>All language packs are installed.</p> :
      <Button type="button" disabled={running} onClick={() => void install('languages')}>Install 21 more languages</Button>}
    <p>On Apple silicon, use full setup and choose Auto in Transcription settings to switch languages during calls. For Tamil, include the 21-language pack. If you select Tamil manually, transcription runs after recording.</p>
    <p>Allow microphone and system audio access when macOS asks. You can change access in System Settings → Privacy &amp; Security.</p>
    <p role="status" className="text-xs text-[var(--xx-muted)]">{running ?
      'Downloading and checking the speech files. Keep Oats open. This can take several minutes.' :
      'Setup needs an internet connection. Once installed, transcription works offline.'}</p>
    {(error || status?.error) && <p role="alert" className="break-words text-xs text-red-700">{error || status?.error}</p>}
  </section>;
}
