'use client';

import { useEffect, useRef, useState } from 'react';
import { invoke } from '@tauri-apps/api/core';
import { getCurrentWebview } from '@tauri-apps/api/webview';
import { FileAudio, Upload } from 'lucide-react';
import { toast } from 'sonner';
import { Dialog, DialogContent, DialogTitle, DialogDescription } from '@/components/ui/dialog';
import { useLocalWorkflow } from '@/contexts/LocalWorkflowContext';
import { LOCAL_TRANSCRIPTION_LANGUAGES, localLanguageMode, localModelName, localProfileForLanguage, trelisProfile, type LocalLanguageMode } from '@/lib/local-transcription-languages';
import { localProfileAvailable } from '@/lib/local-transcription-workflow';

interface Props {
  disabled: boolean;
  projectId: string | null;
  onImported: (note: { id: string; title: string }) => void;
}

export function RecordingImport({ disabled, projectId, onImported }: Props) {
  const { workflow, state: { preferences, profiles, profileError } } = useLocalWorkflow();
  const [path, setPath] = useState('');
  const [language, setLanguage] = useState<LocalLanguageMode>(preferences.languageMode);
  const [checking, setChecking] = useState(false);
  const [dragging, setDragging] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const pending = useRef(false);
  const profile = localProfileForLanguage(language, trelisProfile(preferences.trelisChunkProfile ?? preferences.profile));
  const available = !profileError && localProfileAvailable(profiles?.find(item => item.id === profile), language);

  const select = (file: string) => {
    if (!file || pending.current) return;
    setError('');
    setPath(file);
    setLanguage(preferences.languageMode);
    setChecking(true);
    void workflow.prepareProfiles(true).finally(() => setChecking(false));
  };
  const choose = async () => {
    try {
      const file = await invoke<string | null>('choose_recording_file');
      if (file) select(file);
    } catch (reason) { toast.error(String(reason)); }
  };

  useEffect(() => {
    if (!('__TAURI_INTERNALS__' in window) || disabled || path) { setDragging(false); return; }
    let disposed = false;
    const stop = getCurrentWebview().onDragDropEvent(({ payload }) => {
      if (disposed || pending.current) return;
      if (payload.type === 'leave') { setDragging(false); return; }
      if (document.querySelector('[role="dialog"]')) { setDragging(false); return; }
      if (payload.type === 'enter') setDragging(true);
      if (payload.type === 'drop') {
        setDragging(false);
        if (payload.paths.length !== 1) { toast.error('Drop one recording at a time.'); return; }
        select(payload.paths[0]);
      }
    });
    void stop.catch(() => { if (!disposed) toast.error('Use Import to choose a recording. Drag and drop is unavailable.'); });
    return () => {
      disposed = true;
      void stop.then(unlisten => unlisten()).catch(() => {});
    };
  }, [disabled, path, preferences.languageMode, workflow]);

  const transcribe = async () => {
    if (!path || disabled || pending.current || checking || !available) return;
    pending.current = true;
    setBusy(true);
    setError('');
    try {
      const result = await workflow.importRecording(path, language, projectId);
      if (result.folderWarning) toast.warning(result.folderWarning);
      if (result.error) toast.error(result.error);
      setPath('');
      onImported(result);
    } catch (reason) { setError(String(reason)); }
    finally { pending.current = false; setBusy(false); }
  };

  return <>
    <button className="xx-button-secondary shrink-0 min-h-10" title={disabled ? 'Finish recording before importing audio' : 'Choose a recording or drop it on Home'} aria-label="Import recording" disabled={disabled || busy} onClick={() => void choose()}>
      <Upload size={16} />Import
    </button>
    {dragging && !disabled && !path && <div className="xx-recording-drop" role="status"><FileAudio size={32} />Drop a recording to transcribe</div>}
    <Dialog open={!!path} onOpenChange={open => { if (!open && !pending.current) setPath(''); }}>
      <DialogContent className="max-w-sm grid-cols-[minmax(0,1fr)]" aria-busy={busy}>
        <DialogTitle>Transcribe recording</DialogTitle>
        <DialogDescription>Oats saves a local copy in a new note. Your original file stays unchanged.</DialogDescription>
        <div className="flex min-w-0 items-center gap-2 text-sm"><FileAudio size={18} className="shrink-0" /><span className="truncate">{path.split(/[\\/]/).pop()}</span></div>
        <label className="xx-library-field">Spoken language
          <select value={language} disabled={busy} onChange={event => { setLanguage(localLanguageMode(event.target.value)); setError(''); }}>
            {Object.entries(LOCAL_TRANSCRIPTION_LANGUAGES).map(([code, name]) => <option key={code} value={code}>{name}</option>)}
          </select>
        </label>
        {error ? <p role="alert" className="xx-inline-error">{error}</p>
          : <p role="status" className="text-xs text-[var(--xx-muted)]">{busy ? 'Preparing audio…' : checking ? 'Checking local models…' : disabled ? 'Finish recording before importing a file.' : available ? `Uses ${localModelName(profile)} on this computer.` : profileError || `Set up ${localModelName(profile)} for ${LOCAL_TRANSCRIPTION_LANGUAGES[language]} or choose another language.`}</p>}
        <div className="xx-library-dialog-actions">
          <button className="xx-button-secondary" disabled={busy} onClick={() => setPath('')}>Cancel</button>
          <button className="xx-button-primary" disabled={busy || checking || disabled || !available} onClick={() => void transcribe()}>{busy ? 'Importing…' : 'Transcribe'}</button>
        </div>
      </DialogContent>
    </Dialog>
  </>;
}
