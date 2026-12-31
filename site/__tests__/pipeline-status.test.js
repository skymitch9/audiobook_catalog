// @vitest-environment jsdom
// Feature: live pipeline status card + admin manual-run trigger
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest';

const addDocMock = vi.fn();
vi.mock('https://www.gstatic.com/firebasejs/10.8.0/firebase-firestore.js', () => ({
  collection: (_db, name) => ({ __name: name }),
  doc: (coll, id) => ({ __coll: coll, __id: id }),
  addDoc: (...args) => addDocMock(...args),
  onSnapshot: vi.fn(),
  query: vi.fn(),
  orderBy: vi.fn(),
  limit: vi.fn(),
  getDocs: vi.fn(),
}));

const {
  renderStatus, requestRun, getToken, setToken, noteStatus, whyNotNow, waitForStart,
} = await import('../pipeline-status.js');

const baseSteps = [
  { key: 'audit', label: 'Purchase audit', state: 'done', detail: 'current' },
  { key: 'upload', label: 'Upload to Drive', state: 'active', detail: '' },
  { key: 'publish', label: 'Commit & deploy', state: 'pending', detail: '' },
];

const el = () => document.createElement('div');

describe('renderStatus', () => {
  it('shows a placeholder when no run has ever been recorded', () => {
    const d = el();
    renderStatus(d, null);
    expect(d.textContent).toContain('no runs recorded yet');
  });

  it('renders the running state with an upload progress bar', () => {
    const d = el();
    renderStatus(d, {
      state: 'running', startedAt: new Date().toISOString(), updatedAt: new Date().toISOString(),
      stepKey: 'upload', steps: baseSteps,
      progress: { file: 'Book.m4b', pct: 42, index: 2, total: 3, sizeMb: 700 },
      summary: {},
    });
    expect(d.textContent).toContain('RUNNING');
    expect(d.textContent).toContain('Book.m4b');
    expect(d.querySelector('.pl-progress__bar span').style.width).toBe('42%');
  });

  it('flags a run whose heartbeat went stale instead of showing it as live', () => {
    const d = el();
    const old = new Date(Date.now() - 40 * 60 * 1000).toISOString();
    renderStatus(d, { state: 'running', startedAt: old, updatedAt: old, steps: baseSteps, summary: {} });
    expect(d.textContent).toContain('NO HEARTBEAT');
    expect(d.textContent).not.toContain('RUNNING');
  });

  it('reports an idle run as a real success, not an empty card', () => {
    const d = el();
    renderStatus(d, {
      state: 'success', finishedAt: new Date().toISOString(), updatedAt: new Date().toISOString(),
      steps: baseSteps, summary: { idle: true, books: 1067 },
    });
    expect(d.textContent).toContain('SUCCESS');
    expect(d.textContent).toContain('nothing new to upload');
    expect(d.textContent).toContain('1067 books total');
  });

  it('surfaces the error text on a failed run', () => {
    const d = el();
    renderStatus(d, {
      state: 'failed', updatedAt: new Date().toISOString(), steps: baseSteps,
      error: 'Google Drive auth failed', summary: {},
    });
    expect(d.textContent).toContain('FAILED');
    expect(d.textContent).toContain('Google Drive auth failed');
  });

  it('escapes book titles rather than injecting markup', () => {
    const d = el();
    renderStatus(d, {
      state: 'success', updatedAt: new Date().toISOString(), steps: baseSteps,
      summary: { newBooks: ['<img src=x onerror=alert(1)>'] },
    });
    expect(d.querySelector('img')).toBeNull();
    expect(d.textContent).toContain('<img src=x onerror=alert(1)>');
  });
});

describe('requestRun', () => {
  beforeEach(() => {
    addDocMock.mockReset();
    localStorage.clear();
    noteStatus(null);
  });

  it('refuses to queue a run when no token is stored', async () => {
    await expect(requestRun({}, 'admin')).rejects.toThrow(/No trigger token/);
    expect(addDocMock).not.toHaveBeenCalled();
  });

  it('refuses a token too short to be real', async () => {
    setToken('tooshort');
    await expect(requestRun({}, 'admin')).rejects.toThrow(/No trigger token/);
    expect(addDocMock).not.toHaveBeenCalled();
  });

  it('writes a request carrying the token when one is stored', async () => {
    setToken('x'.repeat(32));
    await requestRun({}, '!Sky');
    expect(addDocMock).toHaveBeenCalledTimes(1);
    const [, payload] = addDocMock.mock.calls[0];
    expect(payload.token).toBe('x'.repeat(32));
    expect(payload.requestedBy).toBe('!Sky');
    expect(typeof payload.requestedAt).toBe('string');
  });

  it('caps requestedBy so a long name cannot fail the rules validation', async () => {
    setToken('x'.repeat(32));
    await requestRun({}, 'n'.repeat(500));
    const [, payload] = addDocMock.mock.calls[0];
    expect(payload.requestedBy.length).toBe(80);
  });

  it('round-trips the token through localStorage', () => {
    setToken('  ' + 'a'.repeat(20) + '  ');
    expect(getToken()).toBe('a'.repeat(20));
  });
});

describe('a request is never dropped in silence', () => {
  const ago = (min) => new Date(Date.now() - min * 60000).toISOString();

  beforeEach(() => {
    addDocMock.mockReset();
    localStorage.clear();
    setToken('x'.repeat(32));
    noteStatus(null);
  });
  afterEach(() => vi.useRealTimers());

  it('says so, and sends nothing, while a run is going', async () => {
    noteStatus({ state: 'running', startedAt: ago(5), updatedAt: ago(1) });
    await expect(requestRun({}, 'admin')).rejects.toThrow('Already running.');
    expect(addDocMock).not.toHaveBeenCalled();
  });

  it('says how long is left after a manual run', async () => {
    noteStatus({ state: 'success', trigger: 'manual', startedAt: ago(9), finishedAt: ago(4.5) });
    await expect(requestRun({}, 'admin')).rejects.toThrow('Just ran. Try again in 6 min.');
    expect(addDocMock).not.toHaveBeenCalled();
  });

  it('lets it through when nothing stands in the way', () => {
    expect(whyNotNow(null)).toBeNull();
    expect(whyNotNow({ state: 'success', trigger: 'manual', finishedAt: ago(11) })).toBeNull();
    expect(whyNotNow({ state: 'success', trigger: 'scheduled', finishedAt: ago(1) })).toBeNull();
    // A run that died without finishing is not "going".
    expect(whyNotNow({ state: 'running', updatedAt: ago(40) })).toBeNull();
  });

  it('reports the start, and is not fooled by news of the run before', async () => {
    const old = { state: 'success', trigger: 'scheduled', startedAt: ago(90), finishedAt: ago(80) };
    noteStatus(old);
    const { before } = await requestRun({}, 'admin');
    let answer = null;
    const waited = waitForStart(before).then((m) => { answer = m; });
    noteStatus({ ...old, updatedAt: ago(0) });
    await Promise.resolve();
    expect(answer).toBeNull();
    noteStatus({ state: 'running', startedAt: ago(0), updatedAt: ago(0) });
    await waited;
    expect(answer).toBe('Started.');
  });

  it('reports a refusal at the other end', async () => {
    const waited = waitForStart('earlier');
    noteStatus({ state: 'blocked', startedAt: ago(0), updatedAt: ago(0) });
    await expect(waited).rejects.toThrow('Refused: another run is going.');
  });

  it('says so when nothing ever starts, as with a wrong token', async () => {
    vi.useFakeTimers();
    const { before } = await requestRun({}, 'admin');
    const waited = expect(waitForStart(before)).rejects.toThrow('No start seen in 15 minutes. Check the token.');
    await vi.advanceTimersByTimeAsync(15 * 60 * 1000);
    await waited;
  });
});

describe('skipped steps', () => {
  it('renders steps an idle run never reached as skipped, not pending', () => {
    const d = el();
    renderStatus(d, {
      state: 'success', updatedAt: new Date().toISOString(),
      steps: [
        { key: 'detect', label: 'Detect new books', state: 'done', detail: '0 to upload' },
        { key: 'upload', label: 'Upload to Drive', state: 'skipped', detail: '' },
      ],
      summary: { idle: true },
    });
    const skipped = d.querySelector('.pl-step--skipped');
    expect(skipped).not.toBeNull();
    expect(skipped.textContent).toContain('Upload to Drive');
    expect(d.querySelector('.pl-step--pending')).toBeNull();
  });
});
