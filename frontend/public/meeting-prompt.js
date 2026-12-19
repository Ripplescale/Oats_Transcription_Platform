/* A separate, local-only window: never mounts the main app or its providers. */
(() => {
  const record = document.getElementById('record');
  const dismiss = document.getElementById('dismiss');
  const status = document.getElementById('status');
  const title = document.getElementById('title');
  const errorMessage = document.getElementById('error');
  const invoke = (...args) => window.__TAURI__.core.invoke(...args);
  let prompt;

  function showError(message) {
    errorMessage.textContent = message;
    errorMessage.hidden = false;
    errorMessage.closest('main').classList.add('has-error');
  }

  async function respond(shouldRecord) {
    if (!prompt || record.disabled) return;
    record.disabled = dismiss.disabled = true;
    try {
      await invoke('respond_to_meeting', { id: prompt.id, record: shouldRecord });
    } catch (error) {
      showError(String(error));
      // Keep Dismiss available after a recording error.
      record.disabled = dismiss.disabled = false;
    }
  }
  record.addEventListener('click', () => respond(true));
  dismiss.addEventListener('click', () => respond(false));
  document.addEventListener('keydown', e => { if (e.key === 'Escape') void respond(false); });
  invoke('meeting_prompt').then(value => {
    prompt = value;
    if (!prompt) {
      status.textContent = 'Expired';
      showError('This call prompt has expired.');
      return;
    }
    const appName = prompt.app === 'Microsoft Teams' ? 'Teams' : prompt.app;
    title.textContent = `${appName} call`;
    status.textContent = 'Detected';
    record.disabled = dismiss.disabled = false;
  }).catch(() => {
    status.textContent = 'Unavailable';
    showError('Open oats to start recording.');
  });
})();
