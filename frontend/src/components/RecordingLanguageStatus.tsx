'use client';

import { useState } from 'react';
import { Button } from '@/components/ui/button';
import { useLocalWorkflow } from '@/contexts/LocalWorkflowContext';
import { isLocalLanguageMode, LOCAL_TRANSCRIPTION_LANGUAGES, localModelName, localProfileForLanguage, type LocalLanguageMode } from '@/lib/local-transcription-languages';
import { isTerminalJob, type WorkflowRun } from '@/lib/local-transcription-workflow';

export function RecordingLanguageStatus({ run, projectId = null }: { run: WorkflowRun; projectId?: string | null }) {
  const { state, workflow } = useLocalWorkflow();
  const [choice, setChoice] = useState<LocalLanguageMode>();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const detection = run.languageDetection;
  if (!detection || run.needsRecovery) return null;
  if (detection.state === 'background') {
    if (run.job?.live_auto) {
      const job = run.job;
      const language = job.live_language ?? 'hinglish';
      const name = localModelName(job.live_profile ?? job.profile);
      if (!run.recording && isTerminalJob(job.state) && !job.live_auto_error) return null;
      return <div role="status">
        <p>Auto · {LOCAL_TRANSCRIPTION_LANGUAGES[language]} · {name}</p>
        {job.phase === 'switching_language' ? <p>Updating the draft from the start of the language change…</p>
          : detection.status === 'unavailable' ? <p>Language checks unavailable. Continuing with {name}.</p> : null}
        {job.live_auto_error && <p className="text-amber-800">{job.live_auto_error}</p>}
      </div>;
    }
    const suggestion = detection.suggestedLanguage;
    const alreadyStarted = suggestion && state.runs.some(other => !other.primary
      && other.capture.session_id === run.capture.session_id && other.preferences.languageMode === suggestion);
    const currentModel = localModelName(run.preferences.profile);
    if (!suggestion) return run.recording ? <p role="status">
      Hinglish · {currentModel}. {detection.status === 'unavailable' ? 'Language checks unavailable.' : 'Checking language in the background.'}
    </p> : null;
    const languageName = LOCAL_TRANSCRIPTION_LANGUAGES[suggestion];
    const anotherVersion = async () => {
      if (!run.meetingId) return;
      setBusy(true);
      setError('');
      try {
        await workflow.createTranscriptVersion(run.capture.session_dir, run.meetingId, suggestion, localProfileForLanguage(suggestion), projectId);
      } catch (reason) {
        setError(reason instanceof Error ? reason.message : String(reason));
      } finally {
        setBusy(false);
      }
    };
    return <div className="space-y-2">
      <p role="status">{languageName} may be spoken. The current transcript uses Hinglish.</p>
      {run.captureEnded && (alreadyStarted ? <p>See transcript versions for {languageName}.</p> :
        <Button size="sm" variant="outline"
          disabled={busy || !run.meetingId || !run.job || !isTerminalJob(run.job.state)}
          onClick={() => void anotherVersion()}>
          {busy ? 'Starting transcription…' : `Create ${languageName} version`}
        </Button>)}
      {error && <p role="alert" className="text-amber-800">{error}</p>}
    </div>;
  }
  if (detection.state === 'detecting') return <p role="status">Detecting the recording language…</p>;
  if (detection.state !== 'unresolved') return <p role="status">
    {LOCAL_TRANSCRIPTION_LANGUAGES[detection.language]} {detection.state === 'detected' ? 'detected' : 'selected'} · {localModelName(run.preferences.profile)}
  </p>;

  const language = choice ?? detection.suggestedLanguage;
  const transcribe = async () => {
    if (!language) return;
    setBusy(true);
    setError('');
    try { await workflow.chooseRecordingLanguage(run, language); }
    catch (reason) { setError(reason instanceof Error ? reason.message : String(reason)); }
    finally { setBusy(false); }
  };
  return <div className="space-y-2">
    <p role="status">{detection.reason} {run.recording ? 'Audio is still being saved.' : 'Your audio is saved.'}</p>
    <div className="flex flex-wrap items-end gap-2">
      <label className="space-y-1">
        <span className="block">Choose the language for this recording</span>
        <select disabled={busy} value={language ?? ''} onChange={event => {
          const value = event.currentTarget.value;
          if (isLocalLanguageMode(value)) setChoice(value);
        }} className="min-h-8 rounded-lg border border-[var(--xx-border)] bg-[var(--xx-paper)] px-2 text-[var(--xx-ink)]">
          <option value="" disabled>Choose language</option>
          {Object.entries(LOCAL_TRANSCRIPTION_LANGUAGES).map(([code, name]) => <option key={code} value={code}>{name}</option>)}
        </select>
      </label>
      <Button size="sm" variant="outline" disabled={!language || busy} onClick={() => void transcribe()}>
        {busy ? 'Starting transcription…' : 'Transcribe recording'}
      </Button>
    </div>
    {error && <p role="alert" className="text-amber-800">{error}</p>}
  </div>;
}
