export function UpdateNotification({ version, onReview, onDismiss }: {
  version: string;
  onReview: () => void;
  onDismiss: () => void;
}) {
  return <aside aria-label="App update" className="fixed bottom-4 left-1/2 z-40 flex w-max max-w-[calc(100%-2rem)] -translate-x-1/2 flex-wrap items-center gap-3 rounded-xl border border-[var(--xx-border)] bg-[var(--xx-paper)] px-4 py-3 text-sm text-[var(--xx-ink)] shadow-lg">
    <span role="status">oats {version} is available</span>
    <button type="button" className="xx-button-primary text-sm" onClick={onReview}>View update</button>
    <button type="button" className="xx-button-secondary text-sm" onClick={onDismiss}>Later</button>
  </aside>;
}
