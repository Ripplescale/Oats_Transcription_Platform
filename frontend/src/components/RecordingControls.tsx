'use client';

import { invoke } from '@tauri-apps/api/core';
import { appDataDir } from '@tauri-apps/api/path';
import { useCallback, useEffect, useState, useRef } from 'react';
import { Play, Pause, Square, Mic, AlertCircle, X } from 'lucide-react';
import { ProcessRequest, SummaryResponse } from '@/types/summary';
import { listen } from '@tauri-apps/api/event';
import { Alert, AlertDescription, AlertTitle } from "@/components/ui/alert"
import { Tooltip, TooltipContent, TooltipProvider, TooltipTrigger } from '@/components/ui/tooltip';
import Analytics from '@/lib/analytics';
import { useRecordingState } from '@/contexts/RecordingStateContext';
import type { TranscriptionErrorPayload } from '@/services/transcriptService';
import { recordingService } from '@/services/recordingService';
import { LOCAL_TRANSCRIPT_ONLY } from '@/lib/local-workflow';
import { prepareForUpdateInstall } from '@/lib/update-safety';
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogTitle } from '@/components/ui/dialog';

interface RecordingControlsProps {
  isRecording: boolean;
  barHeights: string[];
  onRecordingStop: (callApi?: boolean) => void;
  onRecordingStart: () => void;
  onTranscriptReceived: (summary: SummaryResponse) => void;
  onTranscriptionError?: (message: string) => void;
  onStopInitiated?: () => void; // Called immediately when stop button is clicked
  isRecordingDisabled: boolean;
  isParentProcessing: boolean;
  selectedDevices?: {
    micDevice: string | null;
    systemDevice: string | null;
  };
  meetingName?: string;
}

export const RecordingControls: React.FC<RecordingControlsProps> = ({
  isRecording,
  barHeights,
  onRecordingStop,
  onRecordingStart,
  onTranscriptReceived,
  onTranscriptionError,
  onStopInitiated,
  isRecordingDisabled,
  isParentProcessing,
  selectedDevices,
  meetingName,
}) => {
  // Use global recording state context for pause state (syncs with tray operations)
  const recordingState = useRecordingState();
  const isPaused = recordingState.isPaused;
  const isStartingRecording = recordingState.isStartingRecording;

  const [showPlayback, setShowPlayback] = useState(false);
  const [recordingPath, setRecordingPath] = useState<string | null>(null);
  const [transcript, setTranscript] = useState<string>('');
  const [isProcessing, setIsProcessing] = useState(false);
  const [isStarting, setIsStarting] = useState(false);
  const [isStopping, setIsStopping] = useState(false);
  const stopPending = useRef(false);
  const [restartOpen, setRestartOpen] = useState(false);
  const [restarting, setRestarting] = useState(false);
  const restartPending = useRef(false);
  const [isPausing, setIsPausing] = useState(false);
  const [isResuming, setIsResuming] = useState(false);
  const MIN_RECORDING_DURATION = 2000; // 2 seconds minimum recording time
  const [transcriptionErrors, setTranscriptionErrors] = useState(0);
  const [isValidatingModel, setIsValidatingModel] = useState(false);
  const [speechDetected, setSpeechDetected] = useState(false);
  const [deviceError, setDeviceError] = useState<{ title: string, message: string } | null>(null);

  const currentTime = 0;
  const duration = 0;
  const isPlaying = false;
  const progress = 0;

  const formatTime = (time: number) => {
    const minutes = Math.floor(time / 60);
    const seconds = Math.floor(time % 60);
    return `${minutes}:${seconds.toString().padStart(2, '0')}`;
  };

  useEffect(() => {
    const checkTauri = async () => {
      try {
        const result = await invoke('is_recording');
        console.log('Tauri is initialized and ready, is_recording result:', result);
      } catch (error) {
        console.error('Tauri initialization error:', error);
        alert('Failed to initialize recording. Please check the console for details.');
      }
    };
    checkTauri();
  }, []);

  const handleStartRecording = useCallback(async () => {
    if (isStarting || isValidatingModel || isStartingRecording) return;
    console.log('Starting recording...');
    console.log('Selected devices:', selectedDevices);
    console.log('Meeting name:', meetingName);
    console.log('Current isRecording state:', isRecording);

    setShowPlayback(false);
    setTranscript(''); // Clear any previous transcript
    setSpeechDetected(false); // Reset speech detection on new recording

    try {
      // Call the validation callback which will:
      // 1. Check if model is ready
      // 2. Show appropriate toast/modal
      // 3. Call backend if valid
      // 4. Update UI state
      await onRecordingStart();
    } catch (error) {
      console.error('Failed to start recording:', error);
      console.error('Error details:', {
        message: error instanceof Error ? error.message : String(error),
        name: error instanceof Error ? error.name : 'Unknown',
        stack: error instanceof Error ? error.stack : undefined
      });

      // Parse error message to provide user-friendly feedback
      const errorMsg = (error instanceof Error ? error.message : String(error)).toLowerCase();
      const macBuild = process.env.NEXT_PUBLIC_OATS_MAC === '1';

      // Check for device-related errors
      if (errorMsg.includes('microphone') || errorMsg.includes('mic') || errorMsg.includes('input')) {
        setDeviceError({
          title: 'Microphone Not Available',
          message: macBuild
            ? 'Check your microphone connection and allow Oats in System Settings → Privacy & Security → Microphone.'
            : 'Check that your microphone is connected, the app has permission to use it and no other app is using it exclusively.'
        });
      } else if (errorMsg.includes('system audio') || errorMsg.includes('speaker') || errorMsg.includes('output')) {
        setDeviceError({
          title: 'System Audio Not Available',
          message: macBuild
            ? 'Check the current audio output and allow Oats to record system audio in System Settings → Privacy & Security → Screen & System Audio Recording.'
            : 'Check that your speakers or headphones are connected and the correct audio output is selected.'
        });
      } else if (errorMsg.includes('permission')) {
        setDeviceError({
          title: 'Permission Required',
          message: macBuild
            ? 'Open System Settings → Privacy & Security. Give Oats microphone and system audio access, then try again.'
            : 'Allow microphone access in your system settings, then try again.'
        });
      } else {
        setDeviceError({
          title: 'Recording Failed',
          message: 'Unable to start recording. Please check your audio device settings and try again.'
        });
      }
    }
  }, [onRecordingStart, isStarting, isValidatingModel, selectedDevices, meetingName, isRecording]);

  const stopRecordingAction = useCallback(async () => {
    console.log('Executing stop recording...');
    let stopped = false;
    try {
      setIsProcessing(true);
      const dataDir = LOCAL_TRANSCRIPT_ONLY ? '' : await appDataDir();
      const timestamp = new Date().toISOString().replace(/[:.]/g, '-');
      const savePath = `${dataDir}/recording-${timestamp}.wav`;
      console.log('Saving recording to:', savePath);
      console.log('About to call stop_recording command');
      const result = await recordingService.stopRecording(savePath);
      if (result !== 'finishing') {
        stopped = true;
        setRecordingPath(savePath);
        setIsProcessing(false);
        Analytics.trackTranscriptionSuccess();
      }
    } catch (error) {
      console.error('Failed to stop recording:', error);
      const message = error instanceof Error ? error.message : String(error);
      if (!message.includes('No recording in progress')) {
        setDeviceError({ title: 'Recording needs attention', message });
      }
    }
    try {
      await onRecordingStop(stopped);
    } catch (syncError) {
      setDeviceError({ title: 'Could not check recording state', message: String(syncError) });
    } finally {
      setIsProcessing(false);
      setIsStopping(false);
      stopPending.current = false;
    }
  }, [onRecordingStop]);

  const handleStopRecording = useCallback(async () => {
    console.log('handleStopRecording called - isRecording:', isRecording, 'isStarting:', isStarting, 'isStopping:', isStopping, 'isStartingRecording:', isStartingRecording);
    if ((!isRecording && !recordingState.nativeStopping) || isStarting || stopPending.current || isStartingRecording) {
      console.log('Early return from handleStopRecording due to state check');
      return;
    }

    console.log('Stopping recording...');

    // Notify parent immediately (for UI state updates)
    onStopInitiated?.();
    stopPending.current = true;
    setDeviceError(null);
    setIsStopping(true);

    // Immediately trigger the stop action
    await stopRecordingAction();
  }, [isRecording, isStarting, isStopping, isStartingRecording, recordingState.nativeStopping, stopRecordingAction, onStopInitiated]);

  const handlePauseRecording = useCallback(async () => {
    if (!isRecording || isPaused || isPausing) return;

    console.log('Pausing recording...');
    setIsPausing(true);

    try {
      await invoke('pause_recording');
      // isPaused state now managed by RecordingStateContext via events
      console.log('Recording paused successfully');
    } catch (error) {
      console.error('Failed to pause recording:', error);
      alert('Failed to pause recording. Please check the console for details.');
    } finally {
      setIsPausing(false);
    }
  }, [isRecording, isPaused, isPausing]);

  const restartAfterFailure = async () => {
    if (restartPending.current || !recordingState.canRestartAfterCaptureFailure) return;
    restartPending.current = true; setRestarting(true);
    try {
      await prepareForUpdateInstall();
      await invoke('restart_after_capture_failure');
    } catch (reason) {
      setDeviceError({ title: 'Could not restart safely', message: String(reason) });
      setRestartOpen(false);
      restartPending.current = false; setRestarting(false);
    }
    // A successful native restart request owns the exit. Keep the dialog
    // modal so new edits cannot arrive after the final note flush.
  };

  const handleResumeRecording = useCallback(async () => {
    if (!isRecording || !isPaused || isResuming) return;

    console.log('Resuming recording...');
    setIsResuming(true);

    try {
      await invoke('resume_recording');
      // isPaused state now managed by RecordingStateContext via events
      console.log('Recording resumed successfully');
    } catch (error) {
      console.error('Failed to resume recording:', error);
      alert('Failed to resume recording. Please check the console for details.');
    } finally {
      setIsResuming(false);
    }
  }, [isRecording, isPaused, isResuming]);

  useEffect(() => {
    return () => {
      // Cleanup on unmount if needed
    };
  }, []);

  useEffect(() => {
    console.log('Setting up recording event listeners');
    let unsubscribes: (() => void)[] = [];

    const setupListeners = async () => {
      try {
        // Transcript error listener - handles both regular and actionable errors
        const transcriptErrorUnsubscribe = await listen('transcript-error', (event) => {
          console.log('transcript-error event received:', event);
          console.error('Transcription error received:', event.payload);
          const errorMessage = event.payload as string;

          Analytics.trackTranscriptionError(errorMessage);
          console.log('Tracked transcription error:', errorMessage);

          setTranscriptionErrors(prev => {
            const newCount = prev + 1;
            console.log('Transcription error count incremented:', newCount);
            return newCount;
          });
          setIsProcessing(false);
          console.log('Calling onRecordingStop(false) due to transcript error');
          onRecordingStop(false);
          if (onTranscriptionError) {
            onTranscriptionError(errorMessage);
          }
        });

        // Transcription error listener - handles structured error objects with actionable flag
        const transcriptionErrorUnsubscribe = await listen<TranscriptionErrorPayload>('transcription-error', (event) => {
          console.log('transcription-error event received:', event);
          console.error('Transcription error received:', event.payload);

          const errorMessage = event.payload.userMessage || event.payload.error;

          Analytics.trackTranscriptionError(errorMessage);
          console.log('Tracked transcription error:', errorMessage);

          setTranscriptionErrors(prev => {
            const newCount = prev + 1;
            console.log('Transcription error count incremented:', newCount);
            return newCount;
          });
          setIsProcessing(false);

          if (event.payload.phase === 'active') {
            console.log('Calling onRecordingStop(false) due to active transcription error');
            onRecordingStop(false);
          }

          // For actionable errors (like model loading failures), the main page will handle showing the model selector
          // For regular errors, they are handled by useModalState global listener which shows a toast
        });

        // Pause/Resume events are now handled by RecordingStateContext
        // No need for duplicate listeners here

        // Speech detected listener - for UX feedback when VAD detects speech
        const speechDetectedUnsubscribe = await listen('speech-detected', (event) => {
          console.log('speech-detected event received:', event);
          setSpeechDetected(true);
        });

        unsubscribes = [
          transcriptErrorUnsubscribe,
          transcriptionErrorUnsubscribe,
          speechDetectedUnsubscribe
        ];
        console.log('Recording event listeners set up successfully');
      } catch (error) {
        console.error('Failed to set up recording event listeners:', error);
      }
    };

    setupListeners();

    return () => {
      console.log('Cleaning up recording event listeners');
      unsubscribes.forEach(unsubscribe => {
        if (unsubscribe && typeof unsubscribe === 'function') {
          unsubscribe();
        }
      });
    };
  }, [onRecordingStop, onTranscriptionError]);

  return (
    <div className="flex flex-col gap-2">
      <div className="xx-recording-controls flex items-center gap-3" aria-label="Recording controls">
        {isProcessing && !isParentProcessing ? <span className="text-sm text-[var(--xx-muted)]" role="status">Saving your recording…</span> : !isRecording && !recordingState.nativeStopping ?
          <button onClick={() => { Analytics.trackButtonClick('start_recording', 'recording_controls'); void handleStartRecording(); }} disabled={isStarting || isProcessing || isRecordingDisabled || isValidatingModel || isStartingRecording} className="xx-button-primary !min-h-[42px] !px-5" aria-label="Start recording">
            <Mic size={17} />{isValidatingModel || isStartingRecording ? 'Getting ready…' : 'Start recording'}
          </button> : <>
            <span className="flex items-center gap-2 mr-1 text-xs tabular-nums text-[var(--xx-muted)]" aria-live="off"><span className={`h-2 w-2 rounded-full ${isPaused ? 'bg-amber-600' : 'bg-rose-600'}`} />{formatTime(recordingState.recordingDuration ?? 0)}</span>
            <button onClick={() => isPaused ? void handleResumeRecording() : void handlePauseRecording()} disabled={isPausing || isResuming || isStopping || recordingState.nativeStopping} className="xx-button-secondary" aria-label={isPaused ? 'Resume recording' : 'Pause recording'}>{isPaused ? <Play size={15} /> : <Pause size={15} />}{isPausing ? 'Pausing…' : isResuming ? 'Resuming…' : isPaused ? 'Resume' : 'Pause'}</button>
            <button onClick={() => { Analytics.trackButtonClick('stop_recording', 'recording_controls'); void handleStopRecording(); }} disabled={isStopping || isPausing || isResuming || isStartingRecording} className="xx-button-primary" aria-label="Stop recording"><Square size={13} fill="currentColor" />{isStopping ? 'Saving…' : recordingState.nativeStopping ? 'Check finish' : 'Finish recording'}</button>
          </>}
      </div>
      {isValidatingModel && <p role="status" className="text-xs text-[var(--xx-muted)]">Checking recording readiness…</p>}
      {recordingState.recordingError
        ? <p role="alert" className="text-xs text-amber-800">{recordingState.recordingError}</p>
        : recordingState.nativeStopping && <p role="status" className="text-xs text-[var(--xx-muted)]">Finishing audio. A new recording will be available when this finishes.</p>}
      {recordingState.canRestartAfterCaptureFailure && <button className="xx-button-secondary self-start" onClick={() => setRestartOpen(true)}>Restart oats to recover</button>}
      <Dialog open={restartOpen} onOpenChange={open => { if (!restarting) setRestartOpen(open); }}><DialogContent className="max-w-sm"><DialogTitle>Restart to release the audio device?</DialogTitle><DialogDescription>Your notes will be saved first. Completed audio chunks stay available in Saved audio recovery. Audio that has not yet been written may be lost.</DialogDescription><DialogFooter><button className="xx-button-secondary" disabled={restarting} onClick={() => setRestartOpen(false)}>Keep waiting</button><button className="xx-button-primary" disabled={restarting} onClick={() => void restartAfterFailure()}>{restarting ? 'Saving and restarting…' : 'Save notes and restart'}</button></DialogFooter></DialogContent></Dialog>
      {deviceError && <Alert variant="destructive" className="mt-2 max-w-lg border-red-200 bg-red-50"><AlertCircle className="h-4 w-4" /><button onClick={() => setDeviceError(null)} className="absolute right-3 top-3" aria-label="Dismiss device error"><X size={14} /></button><AlertTitle>{deviceError.title}</AlertTitle><AlertDescription className="whitespace-pre-line text-xs">{deviceError.message}</AlertDescription></Alert>}
    </div>
  );
};
