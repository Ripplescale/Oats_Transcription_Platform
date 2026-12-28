/** Coordinates durable native jobs; capture and model inference stay outside this class. */
import type { TranscriptSegmentMetadata, TranscriptArchivedSegment } from './transcript-workspace';
import { isTrelisProfile, trelisProfile, isLocalLanguageMode, localActiveProfile, localLanguageMode, localModelName,
  localProfileForLanguage, LOCAL_TRANSCRIPTION_LANGUAGES,
  type ActiveLocalProfile, type LocalLanguageMode, type TrelisProfileId, type TrelisRunProfileId } from './local-transcription-languages';

export { isTrelisProfile, trelisProfile, type TrelisProfileId, type TrelisRunProfileId };
export type WorkflowRole = 'live-draft' | 'final' | 'live-final' | 'fallback';
export type LocalProfileId = ActiveLocalProfile | 'apex-20';
export interface LocalProfile { id: string; model: string; chunk_seconds: number; available: boolean; reason?: string; live_qualified: boolean; recommended_timing?: LocalPreferences['timing']; live_replay_supported?: boolean; language_modes?: string[]; available_language_modes?: string[]; preview_english?: boolean; streaming_language_modes?: string[] }
export interface LocalSegment extends TranscriptSegmentMetadata { provisional?: boolean; id: string; text: string; source_track: string; start_seconds?: number; end_seconds?: number; recognition_original?: { text?: string } }
export interface LocalJob {
  live_auto?: boolean; live_language?: LocalLanguageMode; live_profile?: ActiveLocalProfile; live_auto_error?: string;
  job_id: string; stream_id?: string; live_engine?: string; live_speaker_error?: string; session_dir: string; profile: string; final_profile?: TrelisRunProfileId; state: string; phase?: string; workflow_role?: WorkflowRole; capture_session_id?: string; language_mode?: string; processed_audio_seconds?: number; available_audio_seconds?: number; backlog_seconds?: number; segments?: LocalSegment[]; live_partials?: LocalSegment[]; segments_revision?: number; superseded_segments?: TranscriptArchivedSegment[]; error?: string }
export interface LocalPreferences { streaming?: boolean; profile: LocalProfileId; languageMode: LocalLanguageMode; timing: 'after-recording' | 'during-recording'; trelisChunkProfile?: TrelisProfileId; detectLanguage?: boolean }
export interface SpeakerJob { job_id: string; state: string; error?: string; result?: unknown }
export interface CaptureSession { session_id: string; session_dir: string }
type LanguageDetection =
  | { state: 'background'; status?: BackgroundLanguageResult['state']; suggestedLanguage?: LocalLanguageMode; finished?: boolean }
  | { state: 'detecting' }
  | { state: 'unresolved'; reason: string; suggestedLanguage?: LocalLanguageMode }
  | { state: 'detected' | 'manual'; language: LocalLanguageMode };
type LanguageDetectionResult =
  | { state: 'detected'; language: string }
  | { state: 'unresolved'; reason: string };
type BackgroundLanguageResult = {
  state: 'warming' | 'monitoring' | 'suggested' | 'unavailable' | 'stopped';
  language?: string;
};
const LANGUAGE_DETECTION_REASONS: Readonly<Record<string, string>> = {
  insufficient_speech: 'There was too little clear speech to detect the language.',
  low_confidence: 'Oats could not confidently detect the language.',
  conflicting_languages: 'Oats heard signs of more than one language.',
  assets_missing: 'Set up Auto in Transcription settings to detect the language.',
  assets_invalid: 'The Auto model needs setup again in Transcription settings.',
  runtime_unavailable: 'Automatic language detection could not run.',
  invalid_audio: 'Oats could not read enough audio to detect the language.',
  cancelled: 'Automatic language detection was interrupted.',
  timeout: 'Automatic language detection took too long.',
};
export const CAPTURE_RECOVERY_INSTRUCTIONS = 'Open Home and use Saved audio recovery before transcribing.';
export interface WorkflowRun {
  importedFile?: boolean;
  capture: CaptureSession; meetingId?: string; transcriptMeetingId?: string; preferences: Omit<LocalPreferences, 'profile'> & { profile: string };
  recording: boolean; job?: LocalJob; error?: string; importedCount?: number; importedState?: string; importedRevision?: number;
  primary: boolean; role?: WorkflowRole; speakerJob?: SpeakerJob; needsRecovery?: boolean;
  draftSkipped?: boolean; stopRequested?: boolean; stopAttempted?: boolean; stopError?: string;
  pausedByUser?: boolean; resumeRequested?: boolean; captureEnded?: boolean; stopNotified?: boolean;
  fallbackRequested?: boolean;
  finalProfile?: TrelisRunProfileId;
  languageDetection?: LanguageDetection;
}
export interface WorkflowState { preferences: LocalPreferences; runs: WorkflowRun[]; currentSession?: string; profiles?: LocalProfile[]; profileError?: string }
export const DEFAULT_LOCAL_PREFERENCES: LocalPreferences = {
  profile: 'trelis-10', trelisChunkProfile: 'trelis-10', languageMode: 'hinglish', timing: 'during-recording',
};
export const trelisRunProfile = (profile: unknown): TrelisRunProfileId => profile === 'trelis-auto' ? profile : trelisProfile(profile);
export const preferredTrelisRunProfile = (fixed: unknown, timing: LocalPreferences['timing'], automaticAvailable?: boolean): TrelisRunProfileId =>
  timing === 'during-recording' && automaticAvailable !== false ? 'trelis-auto' : trelisProfile(fixed);
export const profileChunkSeconds = (profile: string): number => Number(profile.split('-')[1]);
export const trelisWindowDescription = (profile: TrelisRunProfileId): string =>
  profile === 'trelis-auto' ? 'two 5-second windows, then 10-second windows' : `${profileChunkSeconds(profile)}-second windows`;
export function profileLabel(profile: unknown): string | null {
  if (profile === 'trelis-auto') return 'Trelis · 5s × 2, then 10s';
  if (typeof profile !== 'string') return null;
  const model = localModelName(profile);
  const seconds = profileChunkSeconds(profile);
  return model && Number.isFinite(seconds) ? `${model} · ${seconds}s` : null;
}
export const localProfileAvailable = (profile: LocalProfile | undefined, language: LocalLanguageMode) =>
  !!profile?.available && (profile.streaming_language_modes?.includes(language) === true || (profile.available_language_modes?.includes(language) ?? true));
/** Only the English pack is present. Keep multilingual choices on full installations. */
export function englishCallsOnly(profiles: LocalProfile[] | undefined): boolean {
  const live = profiles?.find(item => item.id === 'nemotron-20');
  return Boolean(live?.available && live.preview_english && live.streaming_language_modes?.length === 1
    && live.streaming_language_modes[0] === 'english' && live.available_language_modes?.length === 0
    && !profiles?.some(other => other.id !== live.id && other.available));
}
export const isTerminalJob = (state: string) => ['complete', 'failed', 'stopped'].includes(state);
export const pathKey = (value: string) => value.replace(/^\\\\\?\\/, '').replace(/\\/g, '/').replace(/\/$/, '').toLowerCase();
/** Global settings describe new recordings. Existing run settings are never migrated. */
export function readPreferences(value: unknown): LocalPreferences {
  const source = value && typeof value === 'object' ? value as Partial<LocalPreferences> : {};
  const languageMode = localLanguageMode(source.languageMode);
  const trelisChunkProfile = trelisProfile(isTrelisProfile(source.profile) ? source.profile : source.trelisChunkProfile);
  return { ...DEFAULT_LOCAL_PREFERENCES, profile: localProfileForLanguage(languageMode, trelisChunkProfile),
    languageMode, trelisChunkProfile, ...(source.detectLanguage === true ? { detectLanguage: true } : {}) };
}
function jobPreferences(job: LocalJob, languageMode: LocalLanguageMode): WorkflowRun['preferences'] {
  const model = localModelName(job.profile);
  const legacyLanguage = (model === 'Apex' || model === 'Trelis') && !isTrelisProfile(localProfileForLanguage(languageMode))
    ? 'hinglish' : languageMode;
  return { profile: job.profile, ...(job.stream_id ? {streaming:true} : {}), languageMode: localLanguageMode(job.language_mode ?? legacyLanguage),
    timing: ['live-draft', 'live-final', 'fallback'].includes(job.workflow_role ?? '') ? 'during-recording' : 'after-recording' };
}
// The native checkpoint and workspace keep the complete recognition audit trail.
// Live rendering uses the text and review flags, never the decoder diagnostics.
function displayJob(job: LocalJob, macBuild: boolean): LocalJob {
  const { superseded_segments: _history, live_partials, ...checkpoint } = job;
  const visible: LocalJob = checkpoint;
  if (job.state === 'running' && live_partials) {
    if (job.profile === 'nemotron-20') visible.live_partials = live_partials;
    // Trelis previews cover only the first window. The first committed
    // checkpoint replaces the entire draft, even if the worker echoed it.
    else if (macBuild && job.profile === 'trelis-auto' && job.workflow_role === 'live-final'
      && !job.stream_id && !job.error && !job.segments?.length) {
      const draft = live_partials.filter(word => word.provisional && word.text?.trim());
      if (draft.length) visible.live_partials = draft;
    }
  }
  if (visible.segments) {
    visible.segments = visible.segments.map(segment => {
      const { recognition: _raw, recognition_original, ...fields } =
        segment as LocalSegment & { recognition?: unknown };
      return recognition_original?.text == null ? fields
        : { ...fields, recognition_original: { text: recognition_original.text } };
    });
  }
  return visible;
}

type Invoke = <T>(command: string, args?: Record<string, unknown>) => Promise<T>;
interface Dependencies { invoke: Invoke; changed: (state: WorkflowState) => void; imported: (meetingId: string) => void; stopped: (meetingId?: string, error?: string) => void }

export class LocalWorkflow {
  state: WorkflowState;
  private locks = new Map<string, Promise<void>>();
  private ticking = false;
  // Serialize transcription launches, including while native start is in flight.
  private startInFlight = false;
  private startingRun?: WorkflowRun;
  private notifiedStopped = new Set<string>();
  private deleting = false;
  private tickCompletion = Promise.resolve();
  private finishTick?: () => void;
  private profilesConfigured = false;
  private profileProbe?: Promise<void>;
  private detecting = new Set<string>();
  private backgroundEnabled = false;
  private readonly macBuild = process.env.NEXT_PUBLIC_OATS_MAC === '1';
  private backgroundReady = false;
  private backgroundConfiguration = Promise.resolve();
  constructor(private dependencies: Dependencies, previous?: Partial<WorkflowState>) {
    this.state = { preferences: readPreferences(previous?.preferences), runs: Array.isArray(previous?.runs) ? previous.runs : [], currentSession: previous?.currentSession };
  }
  private changed() {
    // A stop or interruption may arrive before the worker clears its draft.
    for (const run of this.state.runs) {
      if (run.job?.profile === 'trelis-auto' && run.job.live_partials
        && (!this.macBuild || run.job.state !== 'running' || this.pendingFirstText !== run)) {
        run.job = { ...run.job, live_partials: undefined };
      }
    }
    this.state = { ...this.state, runs: [...this.state.runs] };
    const enableAuto = this.macBuild ? this.supportsLiveAuto() : this.state.preferences.detectLanguage === true;
    const enabled = enableAuto || this.state.runs.some(run =>
      run.languageDetection?.state === 'background' && !run.languageDetection.finished && !run.needsRecovery);
    if (enabled !== this.backgroundEnabled) {
      this.backgroundEnabled = enabled;
      this.backgroundConfiguration = this.backgroundConfiguration.then(async () => {
        if (this.backgroundEnabled !== enabled) return;
        this.backgroundReady = false;
        try {
          if (this.macBuild && enabled && !await this.dependencies.invoke<boolean>('get_local_language_detection_ready')) return;
          await this.dependencies.invoke('configure_background_language_detection', { enabled });
          this.backgroundReady = enabled;
        } catch { /* New calls can still use the single-language detector. */ }
      });
    }
    this.dependencies.changed(this.state);
  }
  setPreferences(preferences: LocalPreferences) { this.state.preferences = readPreferences(preferences); this.changed(); }
  languageDetectorInstalled() {
    // A saved Auto preference can precede installation or repair of AmberNet.
    if (!this.backgroundReady && this.backgroundEnabled) {
      this.backgroundEnabled = false;
      this.changed();
    }
  }
  configureProfiles(profiles: LocalProfile[]) {
    this.state.profiles = profiles.filter(profile => localActiveProfile(profile.id));
    this.state.profileError = undefined;
    this.profilesConfigured = true;
    this.changed();
  }
  prepareProfiles(refresh = false): Promise<void> {
    if (this.profilesConfigured && !refresh) return Promise.resolve();
    this.profileProbe ??= this.dependencies.invoke<LocalProfile[]>('get_local_stt_profiles')
      .then(profiles => this.configureProfiles(profiles))
      .catch(error => {
        // Keep the last reported capabilities if a subsequent setup check fails.
        this.state.profiles ??= [];
        this.state.profileError = String(error);
        this.profilesConfigured = true;
        this.changed();
      })
      .finally(() => { this.profileProbe = undefined; });
    return this.profileProbe;
  }
  nextRecordingPreferences(): LocalPreferences {
    const preferences = this.state.preferences;
    return this.recordingPreferences(preferences.detectLanguage
      ? readPreferences({ ...preferences, profile: preferences.trelisChunkProfile, languageMode: 'hinglish' })
      : preferences);
  }
  supportsLiveAuto(): boolean {
    if (!this.state.preferences.detectLanguage || this.state.profileError) return false;
    const preferences = this.nextRecordingPreferences();
    const profile = this.state.profiles?.find(item => item.id === preferences.profile);
    return localModelName(preferences.profile) === 'Trelis' && profile?.recommended_timing === 'during-recording'
      && localProfileAvailable(profile, 'hinglish');
  }
  private recordingPreferences(preferences: LocalPreferences): LocalPreferences {
    const { profiles, profileError } = this.state;
    const { profile, languageMode } = preferences;
    // Preserve fixed windows for saved versions and for historical jobs.
    const streaming = profiles?.find(item => item.id === 'nemotron-20');
    if (!preferences.detectLanguage && streaming?.available && streaming.streaming_language_modes?.includes(languageMode)
      && streaming.live_replay_supported && streaming.recommended_timing === 'during-recording') {
      return { ...preferences, profile: 'nemotron-20', streaming: true, timing: 'during-recording' };
    }
    const runtime = profiles?.find(item => item.id === profile);
    if (isTrelisProfile(profile)) {
      const timing = runtime?.recommended_timing ?? (profileError !== undefined ? 'after-recording' : 'during-recording');
      const adaptive = profiles?.find(item => item.id === 'trelis-auto');
      const adaptiveAvailable = adaptive?.available_language_modes
        ? localProfileAvailable(adaptive, languageMode) : adaptive?.available;
      return { ...preferences, profile: preferredTrelisRunProfile(profile, timing, adaptiveAvailable), timing };
    }
    const live = profile === 'nemotron-20' && localProfileAvailable(runtime, languageMode)
      && runtime?.recommended_timing === 'during-recording' && runtime.live_replay_supported !== false;
    return { ...preferences, timing: live ? 'during-recording' : 'after-recording' };
  }
  private selectRunLanguage(run: WorkflowRun, language: LocalLanguageMode, source: 'detected' | 'manual'): string | undefined {
    const preferences = this.recordingPreferences(readPreferences({
      languageMode: language, trelisChunkProfile: run.preferences.trelisChunkProfile,
    }));
    const runtime = this.state.profiles?.find(item => item.id === preferences.profile);
    if (!localProfileAvailable(runtime, language)) {
      return `The local model for ${LOCAL_TRANSCRIPTION_LANGUAGES[language]} needs setup.`;
    }
    run.preferences = preferences;
    run.role = localModelName(preferences.profile) === 'Trelis' || preferences.timing === 'during-recording' ? 'live-final' : 'final';
    run.languageDetection = { state: source, language };
  }
  async chooseRecordingLanguage(run: WorkflowRun, language: LocalLanguageMode) {
    await this.prepareProfiles(true);
    await this.serialize(run.capture.session_id, async () => {
      if (this.deleting || !this.state.runs.includes(run) || run.needsRecovery || run.job || run.languageDetection?.state !== 'unresolved') {
        throw new Error('The recording is no longer waiting for a language choice.');
      }
      const reason = this.selectRunLanguage(run, language, 'manual');
      if (reason) throw new Error(reason);
      this.changed();
    });
    await this.tick();
  }
  private detectRecordingLanguage(run: WorkflowRun) {
    const key = pathKey(run.capture.session_dir);
    if (run.needsRecovery || !run.meetingId || this.detecting.has(key)) return;
    const detection = run.languageDetection;
    const background = detection?.state === 'background' && !detection.finished && (run.recording || run.captureEnded);
    if (!background && (detection?.state !== 'detecting' || run.job)) return;
    this.detecting.add(key);
    const check = background ? this.checkBackgroundLanguage(run) : this.resolveRecordingLanguage(run);
    void check.finally(() => this.detecting.delete(key));
  }
  private async checkBackgroundLanguage(run: WorkflowRun) {
    let result: BackgroundLanguageResult;
    try {
      await this.backgroundConfiguration;
      result = await this.dependencies.invoke('get_background_language_detection', { sessionDir: run.capture.session_dir });
    } catch {
      result = { state: 'unavailable' };
    }
    await this.serialize(run.capture.session_id, async () => {
      const existing = run.languageDetection;
      if (this.deleting || !this.state.runs.includes(run) || run.needsRecovery || existing?.state !== 'background' || existing.finished) return;
      const language = result.language;
      const suggestedLanguage = isLocalLanguageMode(language)
        && !isTrelisProfile(localProfileForLanguage(language))
        && localProfileAvailable(this.state.profiles?.find(profile => profile.id === localProfileForLanguage(language)), language)
        ? language : undefined;
      const finished = run.captureEnded === true && (result.state === 'stopped' || result.state === 'unavailable');
      if (existing.status === result.state && existing.suggestedLanguage === suggestedLanguage && !!existing.finished === finished) return;
      run.languageDetection = { state: 'background', status: result.state, suggestedLanguage, finished };
      this.changed();
    });
  }
  private async resolveRecordingLanguage(run: WorkflowRun) {
    await this.prepareProfiles();
    let result: LanguageDetectionResult;
    try {
      result = await this.dependencies.invoke<LanguageDetectionResult>('detect_local_recording_language', { sessionDir: run.capture.session_dir });
    } catch {
      result = { state: 'unresolved', reason: 'runtime_unavailable' };
    }
    await this.serialize(run.capture.session_id, async () => {
      if (!this.state.runs.includes(run) || run.needsRecovery || run.job || run.languageDetection?.state !== 'detecting') return;
      if (result.state === 'detected') {
        const language = result.language === 'en' ? 'english' : result.language === 'hi' ? 'hindi' : result.language;
        if (isLocalLanguageMode(language) && language !== 'hinglish') {
          const reason = this.selectRunLanguage(run, language, 'detected');
          if (reason) run.languageDetection = { state: 'unresolved', reason, suggestedLanguage: language };
        } else {
          run.languageDetection = { state: 'unresolved', reason: 'The detected language is outside the supported automatic choices.' };
        }
      } else if (result.reason === 'capture_needs_recovery') {
        run.needsRecovery = true;
        run.error = CAPTURE_RECOVERY_INSTRUCTIONS;
      } else {
        const reason = Object.prototype.hasOwnProperty.call(LANGUAGE_DETECTION_REASONS, result.reason)
          ? LANGUAGE_DETECTION_REASONS[result.reason] : 'Oats could not determine the recording language.';
        run.languageDetection = { state: 'unresolved', reason };
      }
      this.changed();
    });
    await this.tick();
  }
  async createTranscriptVersion(sessionDir: string, meetingId: string, language: LocalLanguageMode, profile: ActiveLocalProfile, projectId: string | null = null) {
    if (this.deleting || this.startInFlight || this.activeTranscription() || this.state.runs.some(run => run.recording)) {
      throw new Error('Finish the current recording or transcription before creating another version.');
    }
    this.startInFlight = true;
    try {
      const job = await this.dependencies.invoke<LocalJob>('start_local_transcription', { sessionDir, profile, languageMode: language, projectId });
      await this.adopt({ ...job, session_dir: sessionDir, profile, language_mode: language }, meetingId, false);
      return job.job_id;
    } finally {
      this.startInFlight = false;
      this.changed();
    }
  }
  private async serialize(key: string, operation: () => Promise<void>) {
    const prior = this.locks.get(key) ?? Promise.resolve();
    const pending = prior.catch(() => {}).then(operation);
    this.locks.set(key, pending);
    try { await pending; } finally { if (this.locks.get(key) === pending) this.locks.delete(key); }
  }
  private sameCapture(run: WorkflowRun, capture: CaptureSession) {
    return run.capture.session_id === capture.session_id || (!!run.role && pathKey(run.capture.session_dir) === pathKey(capture.session_dir));
  }
  private legacy(capture: CaptureSession) {
    if (this.state.runs.some(run => run.role && this.sameCapture(run, capture))) return undefined;
    return this.state.runs.find(run => !run.role && run.capture.session_id === capture.session_id);
  }
  private hasLegacyPair(capture: CaptureSession) {
    return this.state.runs.some(run => run.role === 'live-draft' && this.sameCapture(run, capture));
  }
  private primaryRun(capture: CaptureSession, recording: boolean) {
    let run = this.state.runs.find(item => item.primary && (item.role === 'live-final' || item.role === 'final') && this.sameCapture(item, capture));
    if (!run) {
      const fallback = this.state.runs.find(item => item.role === 'fallback' && this.sameCapture(item, capture));
      // Old fallback jobs predate selectable chunk lengths and used Trelis20.
      const preferences = fallback ? {
        ...fallback.preferences, profile: trelisRunProfile(fallback.finalProfile ?? fallback.job?.final_profile ?? 'trelis-20'),
      } : this.nextRecordingPreferences();
      const role = localModelName(preferences.profile) === 'Trelis' || preferences.timing === 'during-recording' ? 'live-final' : 'final';
      const preferredAvailable = localProfileAvailable(
        this.state.profiles?.find(profile => profile.id === preferences.profile), preferences.languageMode);
      // macOS falls back to one-shot detection when Trelis is saved-only or
      // the detector is missing. Windows also offers background suggestions.
      const useBackground = this.macBuild ? recording && this.supportsLiveAuto() && this.backgroundReady : preferredAvailable;
      run = { capture, role, primary: true, recording, captureEnded: !recording, preferences,
        ...(preferences.detectLanguage ? { languageDetection: { state: useBackground ? 'background' : 'detecting' } } : {}),
        meetingId: fallback?.meetingId, pausedByUser: !!fallback, fallbackRequested: !!fallback };
      this.state.runs.push(run);
    }
    return run;
  }
  private pair(capture: CaptureSession, recording: boolean): [WorkflowRun, WorkflowRun] {
    const existing = this.state.runs.filter(run => run.role && this.sameCapture(run, capture));
    const draft = existing.find(run => run.role === 'live-draft')!;
    const languageMode = draft.preferences.languageMode;
    const finalProfile = trelisProfile(existing.find(run => isTrelisProfile(run.preferences.profile))?.preferences.profile
      ?? draft.finalProfile ?? draft.job?.final_profile ?? this.state.preferences.trelisChunkProfile);
    const ended = existing.some(run => run.captureEnded) || !recording;
    let final = existing.find(run => run.role === 'final');
    if (!final) {
      final = { capture, role: 'final', primary: true, recording: !ended,
        preferences: { profile: finalProfile, timing: 'after-recording', languageMode }, captureEnded: ended };
      this.state.runs.push(final);
    }
    const meetingId = final.meetingId ?? draft.meetingId;
    if (meetingId) { draft.meetingId = meetingId; final.meetingId = meetingId; }
    return [draft, final];
  }
  private async ensurePairMeeting(draft: WorkflowRun, final: WorkflowRun) {
    await this.ensureMeeting(draft);
    if (draft.meetingId) {
      final.meetingId = draft.meetingId;
      if (final.error?.startsWith('Audio is saved, but its meeting could not be linked.')) final.error = final.stopError;
      this.changed();
    }
  }
  async importRecording(path: string, language: LocalLanguageMode, projectId: string | null) {
    await this.prepareProfiles(true);
    const { profiles, preferences, profileError } = this.state;
    const profile = localProfileForLanguage(language, trelisProfile(preferences.trelisChunkProfile ?? preferences.profile));
    if (profileError || !localProfileAvailable(profiles?.find(item => item.id === profile), language)) {
      throw new Error(profileError || `Set up the local model for ${LOCAL_TRANSCRIPTION_LANGUAGES[language]} first.`);
    }
    const result = await this.dependencies.invoke<{ capture: CaptureSession; meeting_id: string; title: string }>(
      'import_recording_file', { path },
    );
    const run: WorkflowRun = {
      capture: result.capture, meetingId: result.meeting_id, recording: false, captureEnded: true, importedFile: true,
      primary: true, role: 'final', preferences: { profile, timing: 'after-recording', languageMode: language },
    };
    this.state.runs.push(run);
    this.changed();
    // Once the file is saved, a missing folder must not prompt a second import.
    let folderWarning: string | undefined;
    if (projectId) {
      try {
        await this.dependencies.invoke('move_meeting_to_project', { meetingId: result.meeting_id, expectedProjectId: null, projectId });
      } catch { folderWarning = 'The folder was unavailable. Your note is saved in Unfiled.'; }
    }
    await this.tick();
    return { id: result.meeting_id, title: result.title, folderWarning, error: run.error };
  }

  async captureStarted(capture: CaptureSession) {
    await this.prepareProfiles();
    if (this.macBuild && this.supportsLiveAuto()) await this.backgroundConfiguration;
    await this.serialize(capture.session_id, async () => {
      const legacy = this.legacy(capture);
      if (legacy) {
        legacy.recording = true; this.state.currentSession = capture.session_id; this.changed();
        await this.ensureMeeting(legacy);
        return;
      }
      if (!this.hasLegacyPair(capture)) {
        const run = this.primaryRun(capture, true);
        this.state.currentSession = capture.session_id;
        for (const item of this.state.runs.filter(item => item.role && this.sameCapture(item, capture))) {
          if (!item.captureEnded) item.recording = true;
        }
        this.changed();
        await this.ensureMeeting(run);
        return;
      }
      const [draft, final] = this.pair(capture, true);
      this.state.currentSession = capture.session_id;
      // A delayed duplicate start event cannot reopen an already ended capture.
      if (!draft.captureEnded && !final.captureEnded) { draft.recording = true; final.recording = true; }
      this.changed();
      await this.ensurePairMeeting(draft, final);
    });
    await this.tick();
  }
  async captureStopped(capture: CaptureSession) {
    await this.prepareProfiles();
    await this.serialize(capture.session_id, async () => {
      const legacy = this.legacy(capture);
      if (legacy) {
        if (legacy.needsRecovery) legacy.error = legacy.stopError;
        legacy.recording = false; legacy.needsRecovery = false; this.state.currentSession = capture.session_id;
        await this.ensureMeeting(legacy);
        this.notifyStopped(legacy, legacy.transcriptMeetingId ?? legacy.meetingId);
        this.changed();
        return;
      }
      if (!this.hasLegacyPair(capture)) {
        const run = this.primaryRun(capture, false);
        for (const item of this.state.runs.filter(item => item.role && this.sameCapture(item, capture))) {
          if (item.needsRecovery) item.error = item.stopError;
          item.recording = false; item.captureEnded = true; item.needsRecovery = false;
        }
        this.state.currentSession = capture.session_id;
        await this.ensureMeeting(run);
        this.notifyStopped(run, run.meetingId);
        this.changed();
        // Live transcription drains the existing job. Saved-audio transcription can now start.
        return;
      }
      const [draft, final] = this.pair(capture, false);
      for (const run of [draft, final]) {
        if (run.needsRecovery) run.error = run.stopError;
        run.recording = false; run.captureEnded = true; run.needsRecovery = false;
      }
      draft.resumeRequested = false;
      if (!draft.job && this.startingRun !== draft) draft.draftSkipped = true;
      this.state.currentSession = capture.session_id;
      this.changed();
      await this.ensurePairMeeting(draft, final);
      this.notifyStopped(final, final.meetingId);
      if (draft.job && !isTerminalJob(draft.job.state)) await this.requestStop(draft);
    });
    await this.tick();
  }
  async captureInterrupted(capture: CaptureSession, error: string) {
    await this.serialize(capture.session_id, async () => {
      if (!this.state.runs.some(run => this.sameCapture(run, capture))) this.primaryRun(capture, false);
      for (const run of this.state.runs.filter(run => this.sameCapture(run, capture))) {
        run.recording = false; run.captureEnded = true; run.needsRecovery = true;
        run.resumeRequested = false;
        run.error = `The recording was interrupted. Recover its saved audio before resuming transcription. ${error}`;
        if (run.job && !isTerminalJob(run.job.state)) await this.requestStop(run);
      }
      if (this.state.currentSession === capture.session_id) this.state.currentSession = undefined;
      this.changed();
    });
  }
  private notifyStopped(run: WorkflowRun, meetingId?: string) {
    const id = run.capture.session_id;
    if (!run.stopNotified && !this.notifiedStopped.has(id)) {
      run.stopNotified = true; this.notifiedStopped.add(id); this.changed();
      this.dependencies.stopped(meetingId, run.error);
    }
  }
  private async ensureMeeting(run: WorkflowRun) {
    if (run.meetingId) return;
    try {
      const result = await this.dependencies.invoke<{ meeting_id: string }>('ensure_capture_meeting', { sessionDir: run.capture.session_dir });
      run.meetingId = result.meeting_id; run.error = run.stopError; this.changed();
    } catch (error) { run.error = `Audio is saved, but its meeting could not be linked. ${String(error)}`; this.changed(); }
  }
  private activeTranscription() {
    return this.state.runs.some(run => run.job && !isTerminalJob(run.job.state));
  }
  private draftSettled(run: WorkflowRun) {
    const draft = this.state.runs.find(item => item.role === 'live-draft' && this.sameCapture(item, run.capture));
    if (!draft) return true; // A durably adopted Final does not invent a missing Draft.
    if (this.startingRun === draft) return false;
    if (!draft.job) return !!draft.draftSkipped;
    return isTerminalJob(draft.job.state) && Array.isArray(draft.job.segments)
      && draft.importedCount === draft.job.segments.length && draft.importedState === draft.job.state
      && draft.importedRevision === draft.job.segments_revision;
  }
  private checkpointSettled(run?: WorkflowRun) {
    if (!run) return true;
    if (this.startingRun === run) return false;
    if (!run.job) return true;
    return isTerminalJob(run.job.state) && Array.isArray(run.job.segments)
      && run.importedCount === run.job.segments.length && run.importedState === run.job.state
      && run.importedRevision === run.job.segments_revision;
  }
  private eligible(run: WorkflowRun) {
    if (run.languageDetection?.state === 'detecting' || run.languageDetection?.state === 'unresolved') return false;
    if (!localActiveProfile(run.preferences.profile)) return false;
    if (run.pausedByUser || run.needsRecovery || run.error || !run.meetingId) return false;
    if (run.role === 'live-final' && run.recording && run.preferences.timing === 'after-recording') return false;
    if (run.role === 'live-draft' && (!run.recording || run.captureEnded || run.draftSkipped)) return false;
    if (run.role === 'final' && (run.recording || !run.captureEnded || !this.draftSettled(run))) return false;
    if (run.role === 'fallback' && !this.checkpointSettled(this.state.runs.find(item => item.role === 'live-final' && this.sameCapture(item, run.capture)))) return false;
    if (run.role === 'live-final' && run.fallbackRequested) return false;
    if (!run.role && run.recording && run.preferences.timing !== 'during-recording') return false;
    return !run.job || (!!run.resumeRequested && ['failed', 'stopped'].includes(run.job.state));
  }
  private async start(run: WorkflowRun) {
    if (run.job || this.startInFlight || this.activeTranscription() || !this.eligible(run)) return;
    this.startInFlight = true; this.startingRun = run;
    try {
      const args: Record<string, unknown> = { sessionDir: run.capture.session_dir, profile: run.preferences.profile, languageMode: run.preferences.languageMode, projectId: null };
      if (run.role) args.workflowRole = run.role;
      // Auto is an explicit per-capture capability. A manually pinned Hinglish
      // recording can use the same adaptive chunk profile without switching.
      if (run.primary && run.role === 'live-final' && run.preferences.timing === 'during-recording'
          && run.languageDetection?.state === 'background' && run.preferences.languageMode === 'hinglish') {
        args.liveAuto = true;
      }
      if (run.finalProfile) args.finalProfile = run.finalProfile;
      const job = await this.dependencies.invoke<LocalJob>('start_local_transcription', args);
      // A duplicated start can attach to an existing fixed-window job.
      if (localActiveProfile(job.profile) || job.profile === 'apex-20') {
        run.preferences = { ...run.preferences, profile: job.profile };
      }
      run.job = { ...displayJob(job, this.macBuild), session_dir: run.capture.session_dir, ...(run.role ? { workflow_role: run.role } : {}) };
      run.error = undefined;
    } catch (error) {
      run.error = `Transcription did not start. Audio remains saved. ${String(error)}`;
      if (run.role === 'live-draft' && !run.recording) run.draftSkipped = true;
    } finally { this.startInFlight = false; this.startingRun = undefined; this.changed(); }
  }
  private async resume(run: WorkflowRun) {
    if (!run.job || this.startInFlight || this.activeTranscription() || !this.eligible(run)) return;
    this.startInFlight = true; run.resumeRequested = false;
    try {
      const next = await this.dependencies.invoke<Partial<LocalJob>>('resume_local_transcription', { jobId: run.job.job_id });
      run.job = { ...run.job, live_partials: undefined, ...next }; run.stopRequested = false; run.stopAttempted = false; run.stopError = undefined;
    } catch (error) { run.error = String(error); }
    finally { this.startInFlight = false; this.changed(); }
  }
  private async requestStop(run: WorkflowRun) {
    if (!run.job || isTerminalJob(run.job.state) || run.stopAttempted) return;
    run.stopAttempted = true;
    if (run.job.profile === 'trelis-auto' && run.job.live_partials) this.changed();
    try {
      await this.dependencies.invoke('stop_local_transcription', { jobId: run.job.job_id });
      run.stopRequested = true; run.stopError = undefined;
    } catch (error) { run.stopError = `Could not pause transcription. Your audio is saved. ${String(error)}`; run.error = run.stopError; }
    this.changed();
  }
  async retry(run: WorkflowRun) {
    if (run.role === 'live-final') {
      const fallback = this.state.runs.find(item => item.role === 'fallback' && this.sameCapture(item, run.capture));
      if (!this.checkpointSettled(fallback)) {
        throw new Error('Pause the historical Apex run and wait for its saved checkpoint before retrying transcription.');
      }
      if (fallback) { fallback.pausedByUser = true; fallback.resumeRequested = false; }
      run.fallbackRequested = false;
    }
    run.pausedByUser = false; run.error = undefined; run.stopError = undefined; run.stopAttempted = false;
    await this.ensureMeeting(run);
    if (run.role === 'live-draft' && !run.recording) {
      // Post-call retry repairs import/handoff, never restarts an obsolete preview.
      run.resumeRequested = false;
      if (!run.job) run.draftSkipped = true;
      else if (!isTerminalJob(run.job.state)) await this.requestStop(run);
      run.importedState = undefined;
    } else if (run.job && ['failed', 'stopped'].includes(run.job.state)) {
      run.resumeRequested = true;
    } else if (run.job && run.stopRequested && !isTerminalJob(run.job.state)) {
      run.resumeRequested = true; // An explicit retry may wait for an acknowledged pause to finish.
    } else if (run.job) run.importedState = undefined;
    this.changed();
    await this.tick();
  }
  async stopWorker(run: WorkflowRun) {
    run.pausedByUser = true; run.resumeRequested = false;
    if (run.stopError) {
      run.stopAttempted = false;
      run.stopError = undefined;
      run.error = undefined;
    }
    await this.requestStop(run);
    this.changed();
    await this.tick();
  }
  async adopt(job: LocalJob, meetingId: string, primary = false) {
    let run = this.state.runs.find(item => item.job?.job_id === job.job_id);
    if (!run && job.workflow_role) run = this.state.runs.find(item => item.role === job.workflow_role && pathKey(item.capture.session_dir) === pathKey(job.session_dir) && !item.job);
    if (!run) {
      run = { capture: { session_id: job.capture_session_id ?? `job-${job.job_id}`, session_dir: job.session_dir }, meetingId,
        recording: false, captureEnded: !!job.workflow_role, primary: ['final', 'live-final'].includes(job.workflow_role ?? '') ? true : job.workflow_role === 'fallback' ? false : primary,
        role: job.workflow_role, preferences: jobPreferences(job, this.state.preferences.languageMode), finalProfile: job.final_profile, job };
      this.state.runs.push(run);
      // A new transcript version still belongs to the same imported audio.
      if (this.state.runs.some(item => item.importedFile && pathKey(item.capture.session_dir) === pathKey(job.session_dir))) {
        run.importedFile = true;
      }
    } else if (!run.job) run.job = job;
    this.changed();
    await this.tick();
  }
  private async restoreNativeJobs(capture: CaptureSession) {
    // Missing browser pointers are not permission to replace a durable legacy
    // job or resume a paused/failed process. Discover identities first.
    const jobs = await this.dependencies.invoke<LocalJob[]>('list_local_transcription_jobs', { sessionDir: capture.session_dir });
    const matching = jobs.filter(job => pathKey(job.session_dir) === pathKey(capture.session_dir));
    if (!matching.length) return;
    const base = await this.dependencies.invoke<{ meeting_id: string }>('ensure_capture_meeting', { sessionDir: capture.session_dir });
    const hasRoles = matching.some(job => !!job.workflow_role);
    let legacyPrimary = false;
    for (const job of matching) {
      if (this.state.runs.some(run => run.job?.job_id === job.job_id)) continue;
      const role = job.workflow_role;
      const primary = role === 'final' || role === 'live-final' || (!hasRoles && !legacyPrimary);
      if (!role && primary) legacyPrimary = true;
      this.state.runs.push({ capture, meetingId: base.meeting_id, role, primary,
        recording: !!role || primary, captureEnded: role ? false : undefined,
        ...(job.live_auto && primary ? { languageDetection: { state: 'background' as const } } : {}),
        preferences: jobPreferences(job, this.state.preferences.languageMode), finalProfile: job.final_profile, job });
    }
    if (matching.some(job => job.workflow_role === 'fallback')) {
      const live = this.state.runs.find(run => run.role === 'live-final' && this.sameCapture(run, capture));
      const fallbackActive = matching.some(job => job.workflow_role === 'fallback' && !isTerminalJob(job.state));
      // A running primary with a terminal fallback means the user already retried
      // Trelis. Native process state wins over the mere existence of an old fallback.
      if (live && (fallbackActive || !live.job || isTerminalJob(live.job.state))) {
        live.pausedByUser = true; live.fallbackRequested = true; live.resumeRequested = false;
      }
    }
    this.changed();
  }
  async refreshAfterReload(active: CaptureSession | null) {
    if (active && !this.state.runs.some(run => this.sameCapture(run, active))) await this.restoreNativeJobs(active);
    for (const run of this.state.runs) {
      if (run.recording && (!active || !this.sameCapture(run, active))) {
        run.needsRecovery = true;
        run.error = 'The recording was interrupted. Recover its saved audio before resuming transcription.';
      }
      run.recording = !!active && this.sameCapture(run, active) && !run.captureEnded;
    }
    if (active) await this.captureStarted(active);
    this.changed();
    await this.tick();
  }
  /** Quiesce imports/launches before the native stop + database transaction. */
  async deleteMeeting(meetingId: string) {
    if (this.deleting) throw new Error('A conversation is already being removed.');
    this.deleting = true;
    try {
      // A poll may already be importing or awaiting a launch. Let that bounded
      // command finish before the native deletion lease takes ownership.
      await this.tickCompletion;
      await Promise.all([...this.locks.values()]);
      const affected = this.state.runs.filter(run => run.meetingId === meetingId || run.transcriptMeetingId === meetingId);
      if (affected.some(run => run.recording)) throw new Error('Finish recording before removing this conversation.');
      const sessions = new Set(affected.map(run => pathKey(run.capture.session_dir)));
      const removed = this.state.runs.filter(run => affected.includes(run) || sessions.has(pathKey(run.capture.session_dir)));
      for (const run of removed) { run.pausedByUser = true; run.resumeRequested = false; }
      this.changed();
      // Native code stops only the matching owned workers, waits for their
      // checkpoint locks, and guards new launches through database deletion.
      await this.dependencies.invoke('api_delete_meeting', { meetingId });
      this.state.runs = this.state.runs.filter(run => !removed.includes(run));
      if (removed.some(run => run.capture.session_id === this.state.currentSession)) this.state.currentSession = undefined;
      this.changed();
    } finally {
      this.deleting = false;
    }
  }
  /** Remove only explicitly selected recovery audio; notes/transcripts survive. */
  async deleteRecoveredAudio(capture: CaptureSession) {
    if (this.deleting) throw new Error('A conversation or recovery recording is already being removed.');
    this.deleting = true;
    try {
      await this.tickCompletion;
      await this.serialize(capture.session_id, async () => {
        const removed = this.state.runs.filter(run => this.sameCapture(run, capture));
        if (removed.some(run => run.recording)) throw new Error('Finish recording before deleting its audio.');
        for (const run of removed) { run.pausedByUser = true; run.resumeRequested = false; }
        this.changed();
        await this.dependencies.invoke('delete_recoverable_capture', { sessionDir: capture.session_dir });
        this.state.runs = this.state.runs.filter(run => !removed.includes(run));
        if (this.state.currentSession === capture.session_id) this.state.currentSession = undefined;
        this.changed();
      });
    } finally { this.deleting = false; }
  }
  get pendingFirstText() {
    return this.state.runs.find(run => run.capture.session_id === this.state.currentSession
      && run.recording && run.primary && !run.captureEnded && !run.pausedByUser && !run.needsRecovery
      && !run.stopRequested && !run.stopAttempted && !run.fallbackRequested
      && run.preferences.timing === 'during-recording' && !!run.job
      && (run.job.state === 'running' || run.job.state === 'waiting_for_audio')
      && localModelName(run.job.profile) === 'Trelis' && !run.job.segments?.some(segment => segment.text.trim()));
  }
  async refreshFirstText(jobId: string) {
    if (this.ticking || this.deleting) return;
    const run = this.pendingFirstText;
    const job = run?.job;
    if (!run || !job || job.job_id !== jobId) return;
    // While the first checkpoint is small, read only this live job. Leave
    // imports, detector checks and retries to the regular workflow tick.
    try {
      const next = await this.dependencies.invoke<LocalJob>('get_local_transcription_status', { jobId });
      if (this.ticking || this.deleting || this.pendingFirstText !== run || run.job !== job || next.job_id !== jobId) return;
      const active = next.state === 'running' || next.state === 'waiting_for_audio';
      const checkpoint = displayJob(next, this.macBuild);
      if (active && checkpoint.segments?.some(segment => segment.text.trim())) {
        run.job = { ...job, live_partials: undefined, ...checkpoint };
      } else {
        if (!this.macBuild || job.profile !== 'trelis-auto') return;
        const draft = next.profile === job.profile ? checkpoint.live_partials : undefined;
        if (JSON.stringify(draft) === JSON.stringify(job.live_partials)) return;
        // No stream ID or revision for this preview. Keep polling for the
        // first real segment and leave the durable job pointers untouched.
        run.job = { ...job, state: draft ? next.state : job.state, live_partials: draft };
      }
      this.changed();
    } catch { /* The regular poll handles checkpoint errors. */ }
  }
  async refreshLiveWords() {
    if (this.ticking || this.deleting) return;
    const run = this.state.runs.find(item => item.capture.session_id === this.state.currentSession
      && item.job?.profile === 'nemotron-20' && !isTerminalJob(item.job.state));
    const job = run?.job;
    if (!run || !job || job.state !== 'running') return;
    if (!job.stream_id) {
      if (run.preferences.streaming) await this.tick();
      return;
    }
    try {
      const next = await this.dependencies.invoke<LocalJob | null>('get_local_live_progress',
        { jobId: job.job_id, streamId: job.stream_id });
      if (!next || run.job !== job || this.ticking || this.deleting || !this.state.runs.includes(run)
        || job.job_id !== next.job_id || next.stream_id !== job.stream_id) return;
      if (next.segments_revision !== job.segments_revision) {
        if ((next.segments_revision ?? 0) > (job.segments_revision ?? 0)) await this.tick();
        return;
      }
      if (next.processed_audio_seconds === job.processed_audio_seconds
        && JSON.stringify(next.live_partials) === JSON.stringify(job.live_partials)) return;
      run.job = { ...job, live_partials: next.live_partials, processed_audio_seconds: next.processed_audio_seconds,
        available_audio_seconds: next.available_audio_seconds, backlog_seconds: next.backlog_seconds };
      this.changed();
    } catch { /* A full checkpoint, including any failure, is polled independently. */ }
  }
  async tick() {
    if (this.ticking || this.deleting) return;
    this.ticking = true;
    this.tickCompletion = new Promise(resolve => { this.finishTick = resolve; });
    try {
      for (const run of this.state.runs) {
        if (!run.meetingId) {
          const paired = run.role && this.state.runs.find(item => item !== run && item.role && this.sameCapture(item, run.capture) && item.meetingId);
          if (paired) run.meetingId = paired.meetingId;
          else await this.ensureMeeting(run);
        }
        this.detectRecordingLanguage(run);
        // An older, fully imported meeting is read through its workspace when
        // opened. Keep its small job pointer, not every prior transcript in RAM.
        const archived = run.job?.state === 'complete' && run.importedState === 'complete'
          && run.importedRevision === run.job.segments_revision && run.importedCount != null
          && !!run.transcriptMeetingId && !run.recording && !run.error && !run.needsRecovery
          && run.capture.session_id !== this.state.currentSession
          && (run.role === 'live-final' || run.role === 'final') && !run.fallbackRequested;
        if (archived && run.job) {
          delete run.job.segments;
          delete run.job.superseded_segments;
        } else if (run.job) {
          try {
            if (!run.job.segments || !isTerminalJob(run.job.state)) {
              const next = run.preferences.streaming && run.job.stream_id
                ? await this.dependencies.invoke<LocalJob>('get_local_live_status', {
                  jobId: run.job.job_id, knownStream: run.job.stream_id,
                  knownRevision: run.job.segments ? run.job.segments_revision ?? null : null,
                })
                : await this.dependencies.invoke<LocalJob>('get_local_transcription_status', { jobId: run.job.job_id });
              const previous = run.job;
              const sameStream = next.state === 'running' && !!next.stream_id && next.stream_id === previous.stream_id
                && next.segments_revision === previous.segments_revision;
              run.job = { ...previous, live_partials: undefined, ...displayJob(next, this.macBuild) };
              if (sameStream && !next.live_partials) {
                run.job.live_partials = previous.live_partials;
                if ((previous.processed_audio_seconds ?? 0) > (next.processed_audio_seconds ?? 0)) {
                  run.job.processed_audio_seconds = previous.processed_audio_seconds;
                  run.job.available_audio_seconds = previous.available_audio_seconds;
                  run.job.backlog_seconds = previous.backlog_seconds;
                }
              }
            }
            if (isTerminalJob(run.job.state)) run.stopError = undefined;
            const count = run.job.segments?.length ?? 0;
            const waitingForCommit = this.macBuild && run.job.profile === 'trelis-auto'
              && !count && !isTerminalJob(run.job.state);
            // A recovered range can replace text without changing the segment count.
            if (!waitingForCommit && run.meetingId && run.job.segments && (count !== (run.importedCount ?? -1) || run.job.state !== run.importedState || run.job.segments_revision !== run.importedRevision)) {
              const result = await this.dependencies.invoke<{ meeting_id: string }>('import_local_transcription', { jobId: run.job.job_id, meetingId: run.meetingId, primary: run.primary });
              run.transcriptMeetingId = result.meeting_id; run.importedCount = count; run.importedState = run.job.state; run.importedRevision = run.job.segments_revision;
              run.error = run.needsRecovery ? 'The recording was interrupted. Recover its saved audio before resuming transcription.' : run.stopError;
              this.dependencies.imported(result.meeting_id);
            }
          } catch (error) { run.error = `Saved audio and completed chunks are retained. ${String(error)}`; }
        }
        if (run.role === 'live-draft' && !run.recording && run.captureEnded) {
          run.resumeRequested = false;
          if (!run.job && this.startingRun !== run) run.draftSkipped = true;
          else if (run.job && !isTerminalJob(run.job.state)) await this.requestStop(run);
        }
        if (run.pausedByUser && run.job && !isTerminalJob(run.job.state)) await this.requestStop(run);
        // Older installations may have saved a job pointer before its result was imported.
        if (run.speakerJob && !isTerminalJob(run.speakerJob.state)) {
          try {
            run.speakerJob = await this.dependencies.invoke<SpeakerJob>('get_speaker_job_status', { jobId: run.speakerJob.job_id });
            if (run.speakerJob.state === 'complete' && run.transcriptMeetingId) this.dependencies.imported(run.transcriptMeetingId);
          } catch { /* Keep the saved pointer so an unread result can be retried on the next tick. */ }
        }
      }
      const priority = (run: WorkflowRun) => run.role === 'fallback' ? 0 : run.role === 'live-final' ? 1 : run.role === 'final' ? 2 : run.role === 'live-draft' ? 4 : 3;
      const queued = this.state.runs.filter(run => this.eligible(run)).sort((a, b) => priority(a) - priority(b))[0];
      if (queued) { if (queued.job) await this.resume(queued); else await this.start(queued); }
      this.changed();
    } finally { this.ticking = false; this.finishTick?.(); this.finishTick = undefined; }
  }
}
