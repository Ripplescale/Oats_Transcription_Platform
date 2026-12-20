'use client';
import { useEffect, useState } from 'react';
import { invoke } from '@tauri-apps/api/core';
import { englishCallsOnly, type LocalProfile } from '@/lib/local-transcription-workflow';
import { localActiveProfile, localModelName } from '@/lib/local-transcription-languages';
import { useOnboarding } from '@/contexts/OnboardingContext';
import { Button } from '@/components/ui/button';
import { MacSpeechSetup } from '@/components/MacSpeechSetup';
import { Brand } from '@/components/Brand';

export function LocalSetup({ onComplete }: { onComplete: () => void }) {
  const { databaseExists, completeOnboarding } = useOnboarding();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [profiles, setProfiles] = useState<LocalProfile[]>([]);
  const check = () => invoke<LocalProfile[]>('get_local_stt_profiles')
    .then(result => {
      setProfiles(result.filter(profile => profile.id !== 'trelis-auto' && localActiveProfile(profile.id)));
      setError(null);
    })
    .catch(reason => setError(String(reason)));
  useEffect(() => { void check(); }, []);
  const englishOnly = englishCallsOnly(profiles);
  const finish = async () => {
    setBusy(true);
    try { await completeOnboarding(); onComplete(); }
    catch (reason) { setError(String(reason)); setBusy(false); }
  };
  return <div data-oats-setup className="h-dvh overflow-y-auto">
    <main className="mx-auto my-4 max-w-xl p-6 space-y-6 xx-paper sm:my-10 sm:p-9">
      <Brand tagline />
      <h1 className="xx-heading text-3xl">A home for your conversations.</h1>
      <p className="text-gray-600 leading-7">Record your microphone and computer audio. {englishOnly ? 'English transcription is ready and works offline.' : 'Choose English for fast live calls. You can change the recording language in Recording options.'}</p>
      <MacSpeechSetup onReady={() => void check()} />
      <ul className="list-disc pl-5 space-y-3 text-sm text-gray-700"><li>Audio recording works independently of transcription workers.</li><li>Transcripts keep the recognized text in its original script.</li><li>Summary models are not downloaded. You choose when to copy or attach a transcript in Claude.</li></ul>
      <div className="rounded-xl border border-[var(--xx-border)] bg-[var(--xx-canvas)] p-4 space-y-3">
        <h2 className="xx-eyebrow">Models on this device</h2>
        {profiles.filter(profile => !englishOnly || profile.available).map(profile => {
          const languagesReady = profile.available_language_modes?.length;
          if (profile.id === 'nemotron-20' && profile.preview_english
            && profile.streaming_language_modes?.includes('english') && !languagesReady) {
            return <p key={profile.id} className="text-sm">English calls · Ready</p>;
          }
          const languageCount = profile.language_modes?.length;
          let status = profile.available ? 'Ready' : 'Setup needed';
          if (profile.available && languagesReady !== undefined && languageCount && languagesReady < languageCount) {
            status = `${languagesReady} of ${languageCount} languages ready`;
          }
          return <div key={profile.id} className="text-sm">
            {profile.id === 'nemotron-20' && profile.preview_english && profile.streaming_language_modes?.includes('english')
              && <p>English calls · Ready</p>}
            <p>{localModelName(profile.id)} · {profile.chunk_seconds}s · {status}</p>
            {!profile.available && <p className="text-xs text-amber-800 mt-1">{profile.reason}</p>}
          </div>;
        })}
        <button type="button" className="text-xs text-[var(--xx-accent)] underline" onClick={() => void check()}>Check again</button>
        {!englishOnly && <p className="text-xs text-[var(--xx-muted)]">You can open the workspace and record while model setup is incomplete.</p>}
      </div>
      {error && <p role="alert" className="text-sm text-red-700">{error}</p>}
      <Button disabled={!databaseExists || busy} onClick={() => void finish()}>{busy ? 'Opening…' : databaseExists ? 'Open workspace' : 'Preparing local database…'}</Button>
    </main>
  </div>;
}
