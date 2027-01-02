// @vitest-environment jsdom
// Bug 2027-01-01 (owner: "jamie cant see view on shelf"): the pages asked
// "may this person open Shelf?" once, at load. Signed out at that moment was a
// permanent "no", because the estate sign-in lands a second later without a
// reload. watchAccess() must ask again whenever WHO is signed in changes.
import { describe, it, expect, beforeEach, vi } from 'vitest';
import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';

const auth = { currentUser: null };
let listeners = [];
let ready = false; // Firebase knows who is signed in; from then on a new listener is told at once
function publish(user) {
  ready = true;
  auth.currentUser = user;
  listeners.slice().forEach((cb) => cb(user));
}

vi.mock('firebase/firestore', () => ({
  getFirestore: () => ({}), doc: () => ({}), collection: () => ({}),
  getDoc: async () => ({ exists: () => false, data: () => undefined }),
  getDocs: async () => ({ forEach: () => {} }),
  setDoc: async () => {}, deleteDoc: async () => {}, updateDoc: async () => {},
  query: () => ({}), where: () => ({}), serverTimestamp: () => ({}),
}));
vi.mock('firebase/auth', () => ({
  getAuth: () => auth,
  onAuthStateChanged: (_a, cb) => {
    listeners.push(cb);
    if (ready) queueMicrotask(() => { if (listeners.includes(cb)) cb(auth.currentUser); });
    return () => { listeners = listeners.filter((l) => l !== cb); };
  },
  signInWithPopup: async () => {}, signInWithRedirect: async () => {},
  signInWithCustomToken: async () => {}, getRedirectResult: async () => null,
  GoogleAuthProvider: class {}, signOut: async () => {},
}));

import { watchAccess, logout, SITE_ME_URL } from '../identity.js';

const person = (uid) => ({ uid, email: uid + '@example.test', displayName: uid, getIdToken: async () => 'token-' + uid });
const ROLES = { jamie: 'contributor', visitor: 'guest', mod: 'moderator' };
const settle = () => new Promise((r) => setTimeout(r, 0)).then(() => new Promise((r) => setTimeout(r, 0)));
let hold = null; // when set, /api/me answers for this uid wait on it

beforeEach(() => {
  localStorage.clear(); sessionStorage.clear(); logout();
  listeners = []; ready = false; auth.currentUser = null; hold = null;
  globalThis.fetch = vi.fn(async (url, init) => {
    const uid = String(init?.headers?.Authorization || '').replace('Bearer token-', '');
    if (String(url).startsWith(SITE_ME_URL)) {
      if (hold && hold.uid === uid) await hold.until;
      const role = ROLES[uid];
      return { ok: true, status: 200, json: async () => ({ role, capabilities: role === 'moderator' ? ['openDrive', 'operateClub'] : [] }) };
    }
    return { ok: true, status: 200, json: async () => ({ status: 'approved', visibility: ['audiobook'] }) };
  });
});

function watch() {
  const seen = { shelf: [], role: [] };
  watchAccess({}, {}, {
    onShelf: (ok) => seen.shelf.push(ok),
    onAccess: (a) => seen.role.push(a ? a.role : null),
  });
  return seen;
}

describe('watchAccess — the answer follows who is signed in', () => {
  it('says no while signed out, then yes once the sign-in lands, with no reload', async () => {
    const seen = watch();
    publish(null); await settle();
    expect(seen.shelf).toEqual([false]);
    publish(person('jamie')); await settle();
    expect(seen.shelf).toEqual([false, true]);
    expect(seen.role).toEqual([null, 'contributor']);
  });

  it('goes back to no after a sign-out', async () => {
    const seen = watch();
    publish(person('jamie')); await settle();
    publish(null); await settle();
    expect(seen.shelf).toEqual([true, false]);
    expect(seen.role.at(-1)).toBe(null);
  });

  it('keeps a guest out', async () => {
    const seen = watch();
    publish(person('visitor')); await settle();
    expect(seen.shelf).toEqual([false]);
  });

  it('asks once per person, not once per event', async () => {
    const seen = watch();
    publish(person('jamie')); publish(person('jamie')); await settle();
    expect(seen.shelf).toEqual([true]);
  });

  it('drops a late answer that belongs to the previous person', async () => {
    let release; hold = { uid: 'mod', until: new Promise((r) => { release = r; }) };
    const seen = watch();
    publish(person('mod')); await settle();
    publish(person('visitor')); await settle();
    release(); await settle();
    expect(seen.role).toEqual(['guest']);
    expect(seen.shelf).toEqual([false]);
  });
});

describe('the pages use the watcher, not a one-time question', () => {
  for (const page of ['index.html', 'ebooks.html']) {
    it(`${page}: template and built page`, () => {
      for (const dir of ['app/web/templates', 'site']) {
        const html = readFileSync(resolve(process.cwd(), dir, page), 'utf8');
        expect(html).toContain('watchAccess(db, app, {');
        expect(html).not.toContain('canEnterShelf(db, app)');
      }
    });
  }
});
